<#
.SYNOPSIS
Windows server alert drill: proves that a Windows server that stops answering Prometheus raises
WindowsServerDown and that the alert resolves when it answers again.

Uses lark-sync01 (a warning, so it does not silence anything critical). Steps:
  1. before: all 3 Windows targets are up and no Windows alert is firing;
  2. you stop the exporter on lark-sync01 (command printed below, run on lark-hv01); the drill
     records when Prometheus sees the target down, when the alert is pending and when it fires;
  3. you start the exporter again; the drill records when the target is up and the alert gone;
  4. summary, including the state of the chart's TargetDown for job windows (pending at most: it
     fires only after 10 minutes, so a short outage sends no TargetDown email).
The alert email (FIRING, then RESOLVED) arrives at the alert address. Takes about 6 minutes.
Run from the admin PC (kubectl). See docs/runbooks/alerts.md#windowsserverdown. Not synced by Argo CD.
#>
param(
    [ValidateSet('lark-sync01')][string]$Server = 'lark-sync01',
    [int]$TimeoutMinutes = 10
)
$ErrorActionPreference = 'Stop'
$prom = '/api/v1/namespaces/monitoring/services/http:kube-prometheus-stack-prometheus:9090/proxy/api/v1'

function Invoke-Query([string]$Query) {
    $r = kubectl get --raw "$prom/query?query=$([uri]::EscapeDataString($Query))" | ConvertFrom-Json
    if ($r.status -ne 'success') { throw "query failed: $Query" }
    , @($r.data.result)
}
function Get-Up { $r = Invoke-Query "up{job=`"windows`", host=`"$Server`"}"; if ($r.Count) { [int]$r[0].value[1] } else { $null } }
function Get-AlertState {
    $r = Invoke-Query "ALERTS{alertname=`"WindowsServerDown`", host=`"$Server`"}"
    if ($r.Count) { $r[0].metric.alertstate } else { 'none' }
}

# 1. Before
$up = Invoke-Query 'up{job="windows"}'
"targets: $(($up | ForEach-Object { "$($_.metric.host)=$($_.value[1])" }) -join ', ')"
if ($up.Count -ne 3 -or @($up | Where-Object { $_.value[1] -ne '1' }).Count) { throw 'Not all 3 Windows targets are up before the drill.' }
$firing = Invoke-Query 'ALERTS{alertname=~"Windows.+", alertstate="firing"}'
if ($firing.Count) { throw "Windows alerts already firing: $(($firing | ForEach-Object { $_.metric.alertname }) -join ', ')" }

function Watch-Until([scriptblock]$Done, [string]$What) {
    # Prints each change of the target's state and the alert's state, every 10 seconds.
    $last = ''
    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    while ((Get-Date) -lt $deadline) {
        $state = "up=$(Get-Up) alert=$(Get-AlertState)"
        if ($state -ne $last) { "  $((Get-Date).ToString('hh:mm:ss tt'))  $state"; $last = $state }
        if (& $Done) { return }
        Start-Sleep -Seconds 10
    }
    throw "$What did not happen within $TimeoutMinutes minutes."
}

# 2. Stop the exporter
""
"On lark-hv01 (PowerShell as administrator, `$domCred set), run:"
"  Invoke-Command -VMName $Server -Credential `$domCred { Stop-Service windows_exporter; (Get-Service windows_exporter).Status }"
Read-Host 'Press Enter here as soon as it says Stopped' | Out-Null
$stopped = Get-Date
"stopped at $($stopped.ToString('hh:mm:ss tt'))"
Watch-Until { (Get-AlertState) -eq 'firing' } 'WindowsServerDown firing'
$fired = Get-Date
"WindowsServerDown firing $([int]($fired - $stopped).TotalSeconds) s after the stop"

# 3. Start it again
""
"On lark-hv01 run:"
"  Invoke-Command -VMName $Server -Credential `$domCred { Start-Service windows_exporter; (Get-Service windows_exporter).Status }"
Read-Host 'Press Enter here as soon as it says Running' | Out-Null
$started = Get-Date
"started at $($started.ToString('hh:mm:ss tt'))"
Watch-Until { (Get-Up) -eq 1 -and (Get-AlertState) -eq 'none' } 'Recovery'
$resolved = Get-Date

# 4. Summary
$targetDown = @(Invoke-Query 'ALERTS{alertname="TargetDown", job="windows"}')
""
"stop -> firing:    $([int]($fired - $stopped).TotalSeconds) s (rule waits 3 minutes after the first failed scrape)"
"start -> resolved: $([int]($resolved - $started).TotalSeconds) s"
"TargetDown for job windows: $(if ($targetDown.Count) { $targetDown[0].metric.alertstate } else { 'none' }) (pending or none expected; it fires only after 10 minutes)"
"RESULT: PASS. Check the alert address for the WindowsServerDown FIRING and RESOLVED emails."
