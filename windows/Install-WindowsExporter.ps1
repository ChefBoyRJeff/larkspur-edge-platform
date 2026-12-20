<#
.SYNOPSIS
Installs (or reinstalls) the Prometheus windows_exporter on the Windows servers, with a firewall rule
that admits only the k3s nodes. Run on lark-hv01 in PowerShell as administrator; lark-dc01 and
lark-sync01 are reached over PowerShell Direct, so -Credential is needed for them.

For each server: download the MSI once on lark-hv01 and check its SHA-256 against the release; copy it
into the VM and check it again; uninstall any installed windows_exporter; install it silently with
that server's collectors and service filter (no installer firewall exception); create the firewall
rule "Larkspur-windows-exporter-9182" (TCP 9182 inbound, Domain and Private profiles, from 192.168.1.199-201);
then print the service, its command line, /health and a summary of /metrics.

-Uninstall removes the exporter and the firewall rule instead.

Prometheus scrapes the servers through platform/config/monitoring/windows-servers.yaml. To update,
change -Version and -Sha256 (the release's sha256 for windows_exporter-<version>-amd64.msi) and run
it again. See docs/runbooks/active-directory.md (Monitoring) and docs/runbooks/alerts.md.
#>
param(
    [Parameter(Mandatory)][ValidateSet('lark-hv01', 'lark-dc01', 'lark-sync01')][string[]]$Server,
    [pscredential]$Credential,
    [string]$Version = '0.32.2',
    [ValidatePattern('^[0-9a-f]{64}$')][string]$Sha256 = '03978be4ba62fcc3577e8c30e7dedc6f97fdae0dc2d65cd09aba5b1db8b26719',
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
if ($env:COMPUTERNAME -ne 'LARK-HV01') { throw 'Run this on lark-hv01.' }
if (($Server | Where-Object { $_ -ne 'lark-hv01' }) -and -not $Credential) {
    throw 'lark-dc01 and lark-sync01 need -Credential (LARKSPUR\jeff.admin).'
}

# Defaults (cpu, logical_disk, memory, net, os, physical_disk, service, system) plus time on every
# server, plus each role's collector. Only the services the alerts watch are kept: all services
# together were over 3,000 series per server.
$base = 'cpu,logical_disk,memory,net,os,physical_disk,service,system,time'
$settings = @{
    'lark-hv01'   = @{ Collectors = "$base,hyperv"; Services = 'vmms|W32Time|windows_exporter' }
    'lark-dc01'   = @{ Collectors = "$base,ad,dns"; Services = 'NTDS|DNS|Kdc|Netlogon|W32Time|windows_exporter' }
    'lark-sync01' = @{ Collectors = $base; Services = 'ADSync|W32Time|windows_exporter' }
}

# Runs on each server (locally on lark-hv01, over PowerShell Direct in the VMs).
$work = {
    param($msi, $sha, $collectors, $services, $remove)
    $ErrorActionPreference = 'Stop'
    $me = $env:COMPUTERNAME
    $p = "C:\Larkspur\installers\$msi"
    $log = 'C:\Larkspur\installers\windows_exporter-install.log'

    $installed = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*' |
        Where-Object { $_.DisplayName -like 'windows_exporter*' }
    foreach ($i in $installed) {
        $u = Start-Process msiexec.exe -ArgumentList ('/x {0} /qn /norestart' -f $i.PSChildName) -Wait -PassThru
        "$me removed $($i.DisplayName) $($i.DisplayVersion): exit code $($u.ExitCode)"
        if ($u.ExitCode -ne 0) { throw "uninstall failed on $me" }
    }
    if ($remove) {
        Remove-NetFirewallRule -Name 'Larkspur-windows-exporter-9182' -ErrorAction SilentlyContinue
        "$me exporter and firewall rule removed"
        return
    }

    if ((Get-FileHash $p -Algorithm SHA256).Hash.ToLower() -ne $sha) { throw "checksum mismatch on $me" }
    $flag = '--collector.service.include=^(' + $services + ')$'
    $msiArgs = '/i "{0}" /qn /norestart /l*v "{1}" ENABLED_COLLECTORS={2} EXTRA_FLAGS="{3}"' -f $p, $log, $collectors, $flag
    $proc = Start-Process msiexec.exe -ArgumentList $msiArgs -Wait -PassThru
    "$me install exit code: $($proc.ExitCode)"
    if ($proc.ExitCode -ne 0) { throw "install failed on $me; see $log" }
    Start-Sleep -Seconds 5

    # Domain and Private: lark-hv01 starts before its only domain controller (the lark-dc01 VM), so after a cold
    # boot Windows can label its network Private, and a Domain-only rule then stays off (12-20-2026).
    Remove-NetFirewallRule -Name 'Larkspur-windows-exporter-9182' -ErrorAction SilentlyContinue
    New-NetFirewallRule -Name 'Larkspur-windows-exporter-9182' -DisplayName 'Larkspur: windows_exporter from the k3s nodes' `
        -Group 'Larkspur' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 9182 -Profile Domain, Private `
        -RemoteAddress 192.168.1.199, 192.168.1.200, 192.168.1.201 | Out-Null

    $svc = Get-CimInstance Win32_Service -Filter "Name='windows_exporter'"
    "$me service: $($svc.State), start $($svc.StartMode)"
    "$me command: $($svc.PathName)"
    "$me health: $((Invoke-WebRequest http://localhost:9182/health -UseBasicParsing).StatusCode)"
    $m = (Invoke-WebRequest http://localhost:9182/metrics -UseBasicParsing).Content -split "`n" | Where-Object { $_ -and $_ -notmatch '^#' }
    $ok = @($m | Where-Object { $_ -like 'windows_exporter_collector_success*' })
    $failing = @($ok | Where-Object { $_ -notmatch ' 1$' })
    "$me series: $($m.Count); collectors $($ok.Count), failing $($failing.Count) $($failing -join '; ')"
    $running = @($m | Where-Object { $_ -like 'windows_service_state*' -and $_ -like '*state="running"} 1' }) | ForEach-Object { ($_ -split '"')[1] }
    "$me services running: $($running -join ', ')"
}

$msi = "windows_exporter-$Version-amd64.msi"
$local = "C:\Larkspur\installers\$msi"
if (-not $Uninstall) {
    New-Item -ItemType Directory -Force (Split-Path $local) | Out-Null
    if (-not (Test-Path $local)) {
        Invoke-WebRequest "https://github.com/prometheus-community/windows_exporter/releases/download/v$Version/$msi" -OutFile $local -UseBasicParsing
    }
    if ((Get-FileHash $local -Algorithm SHA256).Hash.ToLower() -ne $Sha256) {
        Remove-Item $local
        throw "The download does not match -Sha256; it was deleted."
    }
    "downloaded $msi, checksum matches"
}

foreach ($name in $Server) {
    $s = $settings[$name]
    $workArgs = @($msi, $Sha256, $s.Collectors, $s.Services, [bool]$Uninstall)
    if ($name -eq 'lark-hv01') {
        & $work @workArgs
        continue
    }
    $session = New-PSSession -VMName $name -Credential $Credential
    try {
        if (-not $Uninstall) {
            Invoke-Command -Session $session { New-Item -ItemType Directory -Force C:\Larkspur\installers | Out-Null }
            Copy-Item $local -ToSession $session -Destination "C:\Larkspur\installers\$msi"
        }
        Invoke-Command -Session $session -ScriptBlock $work -ArgumentList $workArgs
    } finally { Remove-PSSession $session }
}
