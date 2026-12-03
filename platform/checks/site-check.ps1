<#
.SYNOPSIS
Read-only check of the whole site, from the admin PC: the cluster, Argo CD, certificates, the sites,
DNS, the databases and their backups, alerts, the Windows servers (through Prometheus) and Azure
(the receiver and its queues). It changes nothing.

Each line is PASS, WARN or FAIL; the last line is RESULT: PASS when nothing failed. The exit code is
1 when something failed. Used at the end of docs/install.md and after any large change.

Needs kubectl (cluster kubeconfig) and, unless -SkipAzure, the Azure CLI signed in (az login).
The Windows servers' own checks (secure channel, dcdiag) run on lark-hv01:
docs/runbooks/active-directory.md, Check. Entra sign-in needs a person: docs/runbooks/entra.md.
#>
param(
    [switch]$SkipAzure,
    # A backup older than this fails (they run every night).
    [int]$BackupMaxAgeHours = 26
)
$ErrorActionPreference = 'Stop'
$prom = '/api/v1/namespaces/monitoring/services/http:kube-prometheus-stack-prometheus:9090/proxy/api/v1'
$script:results = [Collections.ArrayList]::new()

function Add-Result([string]$Status, [string]$Area, [string]$Text) {
    [void]$script:results.Add([pscustomobject]@{ Status = $Status; Area = $Area; Text = $Text })
    '{0,-4}  {1,-10} {2}' -f $Status, $Area, $Text
}
function Test-Area([string]$Area, [scriptblock]$Body) {
    # A check that throws is a FAIL for its area; the other areas still run.
    try { & $Body } catch { Add-Result 'FAIL' $Area "check failed: $($_.Exception.Message)" }
}
# Native commands: stderr is captured, not thrown (Windows PowerShell 5.1 turns it into an error
# under ErrorActionPreference Stop); the exit code decides.
function Invoke-Native([string]$Exe, [string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    $out = & $Exe @Arguments 2>&1 | ForEach-Object { "$_" } | Out-String
    [pscustomobject]@{ Code = $LASTEXITCODE; Text = $out }
}
function Get-Json([string[]]$KubectlArgs) {
    $r = Invoke-Native 'kubectl' $KubectlArgs
    if ($r.Code) { throw "kubectl $($KubectlArgs -join ' '): $($r.Text.Trim())" }
    $r.Text | ConvertFrom-Json
}
# Prometheus query; returns the rows one by one (wrap in @() to count them).
function Get-Prom([string]$Query) {
    $r = Get-Json @('get', '--raw', "$prom/query?query=$([uri]::EscapeDataString($Query))")
    if ($r.status -ne 'success') { throw "query failed: $Query" }
    $r.data.result
}

"Larkspur site check $(Get-Date -Format 'MM-dd-yyyy hh:mm tt')"

Test-Area 'nodes' {
    $nodes = @((Get-Json @('get', 'nodes', '-o', 'json')).items)
    foreach ($n in $nodes) {
        $ready = ($n.status.conditions | Where-Object type -eq 'Ready').status
        Add-Result $(if ($ready -eq 'True') { 'PASS' } else { 'FAIL' }) 'nodes' "$($n.metadata.name) Ready=$ready $($n.status.nodeInfo.kubeletVersion)"
    }
    if ($nodes.Count -ne 3) { Add-Result 'FAIL' 'nodes' "expected 3 nodes, found $($nodes.Count)" }
}

Test-Area 'argocd' {
    $apps = @((Get-Json @('get', 'applications', '-n', 'argocd', '-o', 'json')).items)
    $bad = @($apps | Where-Object { $_.status.sync.status -ne 'Synced' -or $_.status.health.status -ne 'Healthy' })
    if ($bad.Count) {
        foreach ($a in $bad) { Add-Result 'FAIL' 'argocd' "$($a.metadata.name): $($a.status.sync.status), $($a.status.health.status)" }
    } else { Add-Result 'PASS' 'argocd' "all $($apps.Count) applications Synced and Healthy" }
}

Test-Area 'certs' {
    $certs = @((Get-Json @('get', 'certificates', '-A', '-o', 'json')).items)
    $bad = @($certs | Where-Object { ($_.status.conditions | Where-Object type -eq 'Ready').status -ne 'True' })
    if ($bad.Count) {
        foreach ($c in $bad) { Add-Result 'FAIL' 'certs' "$($c.metadata.namespace)/$($c.metadata.name) not Ready" }
    } else { Add-Result 'PASS' 'certs' "all $($certs.Count) certificates Ready" }
}

Test-Area 'sites' {
    $sites = [ordered]@{
        'track (prod)' = 'https://track.larkspur.home.arpa/readyz'
        'track-dev'    = 'https://track-dev.larkspur.home.arpa/readyz'
        'grafana'      = 'https://grafana.larkspur.home.arpa/api/health'
    }
    foreach ($s in $sites.GetEnumerator()) {
        # A certificate the PC does not trust fails here too, so PASS also proves the root CA.
        try {
            $code = [int](Invoke-WebRequest -Uri $s.Value -TimeoutSec 10 -UseBasicParsing).StatusCode
            Add-Result $(if ($code -eq 200) { 'PASS' } else { 'FAIL' }) 'sites' "$($s.Key): HTTP $code over trusted HTTPS"
        } catch { Add-Result 'FAIL' 'sites' "$($s.Key): $($_.Exception.Message)" }
    }
}

Test-Area 'dns' {
    # nslookup asks Pi-hole directly (the admin PC's NRPT rule would override Resolve-DnsName -Server).
    $names = [ordered]@{
        'track.larkspur.home.arpa'        = '192.168.1.50'
        'lark-hv01.larkspur.home.arpa'    = '192.168.1.51'
        'lark-dc01.ad.larkspur.home.arpa' = '192.168.1.52'
    }
    foreach ($n in $names.GetEnumerator()) {
        $out = (Invoke-Native 'nslookup' @($n.Key, '192.168.1.202')).Text
        $answer = ($out -split 'Name:')[1]
        $ok = $answer -and $answer -match [regex]::Escape($n.Value)
        Add-Result $(if ($ok) { 'PASS' } else { 'FAIL' }) 'dns' "$($n.Key) -> $(if ($ok) { $n.Value } else { 'not ' + $n.Value }) (Pi-hole)"
    }
}

Test-Area 'databases' {
    foreach ($ns in 'larkspur-dev', 'larkspur-prod') {
        $c = Get-Json @('get', 'cluster', 'larkspur-db', '-n', $ns, '-o', 'json')
        $ok = $c.status.readyInstances -eq $c.spec.instances
        Add-Result $(if ($ok) { 'PASS' } else { 'FAIL' }) 'databases' "$ns $($c.status.readyInstances)/$($c.spec.instances) instances ready, primary $($c.status.currentPrimary)"
        # Backups go through the Barman Cloud plugin, so the Backup objects are the record (docs/runbooks/backups.md).
        $done = @((Get-Json @('get', 'backups', '-n', $ns, '-o', 'json')).items | Where-Object { $_.status.phase -eq 'completed' -and $_.status.stoppedAt })
        if (-not $done.Count) { Add-Result 'FAIL' 'databases' "$ns no completed backup"; continue }
        $last = ($done | ForEach-Object { ([datetime]$_.status.stoppedAt).ToUniversalTime() } | Sort-Object | Select-Object -Last 1)
        $age = ((Get-Date).ToUniversalTime() - $last).TotalHours
        Add-Result $(if ($age -le $BackupMaxAgeHours) { 'PASS' } else { 'FAIL' }) 'databases' "$ns last completed backup $([math]::Round($age, 1)) h ago (limit $BackupMaxAgeHours h)"
    }
}

Test-Area 'alerts' {
    $firing = @(Get-Prom 'ALERTS{alertstate="firing", alertname!~"Watchdog|InfoInhibitor"}')
    if (-not $firing.Count) { Add-Result 'PASS' 'alerts' 'no alerts firing (Watchdog aside)' }
    foreach ($a in $firing) {
        $where = (@($a.metric.namespace, $a.metric.host, $a.metric.target) | Where-Object { $_ }) -join ' '
        Add-Result $(if ($a.metric.severity -eq 'critical') { 'FAIL' } else { 'WARN' }) 'alerts' "$($a.metric.alertname) ($($a.metric.severity)) $where"
    }
}

Test-Area 'windows' {
    $up = @(Get-Prom 'up{job="windows"}')
    foreach ($u in $up) { Add-Result $(if ($u.value[1] -eq '1') { 'PASS' } else { 'FAIL' }) 'windows' "$($u.metric.host) answering Prometheus: $($u.value[1])" }
    if ($up.Count -ne 3) { Add-Result 'FAIL' 'windows' "expected 3 Windows targets, found $($up.Count)" }
    $down = @(Get-Prom 'windows_service_state{job="windows", state="running"} == 0')
    $running = @(Get-Prom 'windows_service_state{job="windows", state="running"} == 1')
    if ($down.Count) {
        foreach ($d in $down) { Add-Result 'FAIL' 'windows' "$($d.metric.host) $($d.metric.service) not running" }
    } else { Add-Result 'PASS' 'windows' "$($running.Count) watched services running" }
    $ntp = @(Get-Prom 'windows_time_clock_sync_source{job="windows", host="lark-dc01", type="NTP"} == 1')
    Add-Result $(if ($ntp.Count) { 'PASS' } else { 'WARN' }) 'windows' "lark-dc01 takes time from the internet (NTP): $([bool]$ntp.Count)"
}

if ($SkipAzure) {
    Add-Result 'WARN' 'azure' 'skipped (-SkipAzure)'
} else {
    Test-Area 'azure' {
        $acc = Invoke-Native 'az' @('account', 'show', '--query', 'name', '-o', 'tsv')
        if ($acc.Code) { throw 'not signed in: run az login' }
        $rg = 'rg-lark-edge-integration'
        # Same lookups as platform/drills/receiver-drill.ps1 (names filtered in PowerShell, state under properties).
        $apps = @(@(az functionapp list -g $rg --query '[].name' -o tsv) | Where-Object { $_ -like 'func-lark-rx-*' })
        if (-not $apps.Count) { Add-Result 'FAIL' 'azure' "no receiver (func-lark-rx-*) in $rg" }
        foreach ($app in $apps) {
            $info = az functionapp show -g $rg -n $app -o json | ConvertFrom-Json
            $state = if ($info.properties.state) { $info.properties.state } else { $info.state }
            Add-Result $(if ($state -eq 'Running') { 'PASS' } else { 'FAIL' }) 'azure' "receiver $app is $state"
        }
        $acct = @(az storage account list -g $rg --query '[].name' -o tsv) | Where-Object { $_ -like 'stlarkint*' }
        if (@($acct).Count -ne 1) { throw "expected one stlarkint* storage account, found: $acct" }
        $key = az storage account keys list -g $rg -n $acct --query '[0].value' -o tsv
        $auth = @('--account-name', $acct, '--account-key', $key)
        try {
            foreach ($q in 'larkspur-events-dev', 'larkspur-events-prod', 'larkspur-events-dev-poison', 'larkspur-events-prod-poison') {
                $n = @(az storage message peek --queue-name $q --num-messages 32 @auth -o json --only-show-errors | ConvertFrom-Json).Count
                $status = if ($q -like '*-poison') { if ($n) { 'FAIL' } else { 'PASS' } } elseif ($n -ge 32) { 'WARN' } else { 'PASS' }
                Add-Result $status 'azure' "$q $n visible message(s)"
            }
        } finally { Remove-Variable key, auth -ErrorAction SilentlyContinue }
    }
}

$failed = @($script:results | Where-Object Status -eq 'FAIL').Count
$warned = @($script:results | Where-Object Status -eq 'WARN').Count
""
"RESULT: $(if ($failed) { 'FAIL' } else { 'PASS' }) ($($script:results.Count) checks, $failed failed, $warned warnings)"
if ($failed) { exit 1 }
