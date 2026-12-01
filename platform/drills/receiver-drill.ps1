<#
.SYNOPSIS
Queue receiver drill (ADR-0014): proves the receiver stores each event once, never lets an older
event overwrite a newer one, ignores a repeat, applies a details change, and keeps a bad message in
the poison queue, where the runbook's move-back procedure works.

Steps, all on one made-up shipment (tracking number DRILL-RX-<time>) in the dev queue:
  1. newer first: a status_changed event (received -> stored); wait until it is stored and the
     shipments row says "stored";
  2. older second: the shipment's received event, one minute older; it must be stored, and the
     shipments row must still say "stored" with the newer event as its last event;
  3. repeat: the status_changed event again, same event_id; the shipments row must not change and
     the shipment must still have exactly 2 events;
  4. details change: a details_changed event (stored -> stored, new destination), one minute newer;
     the shipments row must show the new destination, still "stored", and the shipment 3 events;
  5. bad message: a body that is not an event; wait for it in the poison queue, check its content
     and expiry;
  6. move-back: the runbook's procedure puts it back on the queue; being bad, it must return to the
     poison queue; then it is deleted (the runbook's procedure for junk);
  7. the receiver's log lines for the drill, from Log Analytics (they can take a few minutes to
     arrive; missing lines are reported, not a failure).
The made-up shipment and its 3 events stay in the dev tables. Takes about 10 minutes. Dev only.
See docs/runbooks/receiver.md. Not synced by Argo CD.
#>
param(
    [ValidateSet('dev')][string]$Environment = 'dev',
    # Longest wait for one step (a bad message needs 5 tries, 30 s apart, before the poison queue).
    [int]$TimeoutSeconds = 600
)
$ErrorActionPreference = 'Stop'
$group = 'rg-lark-edge-integration'
$site = "larkspur-$Environment"
$queue = "larkspur-events-$Environment"
$poison = "$queue-poison"

# Names are filtered in PowerShell: on Windows az is a .cmd file, and a JMESPath function such as
# starts_with(...) reaches cmd.exe unquoted (no spaces) and breaks on its parentheses.
$account = @(az storage account list -g $group --query '[].name' -o tsv) | Where-Object { $_ -like 'stlarkint*' }
if (@($account).Count -ne 1) { throw "expected one integration storage account (stlarkint...) in $group, found: $account" }
$app = @(az functionapp list -g $group --query '[].name' -o tsv) | Where-Object { $_ -like 'func-lark-rx-*' }
if (-not $app) { throw "no receiver (func-lark-rx-...) in $group; deploy it first (docs/runbooks/receiver.md)" }
# On the Flex Consumption plan az returns the raw resource, so the state is under properties.
$appInfo = az functionapp show -g $group -n $app -o json | ConvertFrom-Json
$appState = if ($appInfo.properties.state) { $appInfo.properties.state } else { $appInfo.state }
if ($appState -ne 'Running') { throw "$app is not running (state: '$appState')" }

function Wait-Until([scriptblock]$Condition, [int]$Timeout = $TimeoutSeconds, [int]$Every = 5) {
    $t0 = Get-Date
    while (-not (& $Condition)) {
        if (((Get-Date) - $t0).TotalSeconds -gt $Timeout) { return $false }
        Start-Sleep -Seconds $Every
    }
    $true
}
function Get-Seconds([datetime]$Since) { [int]((Get-Date) - $Since).TotalSeconds }

$key = az storage account keys list -g $group -n $account --query '[0].value' -o tsv
$auth = @('--account-name', $account, '--account-key', $key)
try {
    function Send-Text([string]$Text) {
        $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Text))
        az storage message put --queue-name $queue --content $b64 --time-to-live -1 @auth -o none --only-show-errors
        if ($LASTEXITCODE) { throw "could not put a message on $queue" }
    }
    function Get-Peek([string]$Queue) { @(az storage message peek --queue-name $Queue --num-messages 32 @auth -o json --only-show-errors | ConvertFrom-Json) }
    function Get-Rows([string]$Table, [string]$Filter) {
        @(az storage entity query --table-name $Table --filter $Filter @auth --query 'items' -o json --only-show-errors | ConvertFrom-Json)
    }
    function Get-Shipment { Get-Rows shipments "PartitionKey eq '$site' and RowKey eq '$shipId'" | Select-Object -First 1 }
    function Get-Events { Get-Rows shipmentevents "PartitionKey eq '$site' and shipment_id eq '$shipId'" }
    function ConvertFrom-QueueContent([string]$Content) {
        try { [pscustomobject]@{ Text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Content)); Encoding = 'base64' } }
        catch { [pscustomobject]@{ Text = $Content; Encoding = 'plain text' } }
    }

    # 0. Preconditions: both queues for this site are empty, so nothing else is in flight.
    if ((Get-Peek $queue).Count) { throw "$queue has messages; let the receiver finish first" }
    if ((Get-Peek $poison).Count) { throw "$poison has messages; handle them first (docs/runbooks/receiver.md)" }
    $start = Get-Date
    $shipId = [guid]::NewGuid().ToString()
    $tn = "DRILL-RX-$($start.ToUniversalTime().ToString('yyyyMMddHHmm'))"
    $newerId = [guid]::NewGuid().ToString()
    $olderId = [guid]::NewGuid().ToString()
    $editId = [guid]::NewGuid().ToString()
    $now = $start.ToUniversalTime()
    function New-EventJson([string]$EventId, [string]$Type, [datetime]$At, $From, [string]$To, [string]$Destination = 'Drill bay') {
        [ordered]@{
            schema = 1
            site   = $site
            event  = [ordered]@{
                event_id    = $EventId
                event_type  = $Type
                occurred_at = $At.ToString("yyyy-MM-dd'T'HH:mm:ss.ffffff'Z'")
                shipment    = [ordered]@{
                    id = $shipId; tracking_number = $tn; consignee = 'Receiver drill'; destination = $Destination
                    customer = 'Receiver drill'; bin = $null; dock_door = $null; carrier = $null
                }
                from_status = $From
                to_status   = $To
                note        = 'receiver drill'
                detail      = $null
                actor       = 'receiver-drill'
            }
        } | ConvertTo-Json -Compress -Depth 5
    }
    $newer = New-EventJson $newerId 'shipment.status_changed' $now 'received' 'stored'
    $older = New-EventJson $olderId 'shipment.received' $now.AddMinutes(-1) $null 'received'
    $edit = New-EventJson $editId 'shipment.details_changed' $now.AddMinutes(1) 'stored' 'stored' 'Drill bay 2'
    "drill shipment $tn ($shipId) on $queue via $app"
    $results = [ordered]@{}

    # 1. Newer event first.
    $t = Get-Date
    Send-Text $newer
    $ok = Wait-Until { $s = Get-Shipment; $s -and $s.status -eq 'stored' -and $s.last_event_id -eq $newerId }
    $results['newer event stored, shipment stored'] = $ok
    "1. newer event (received -> stored): $(if ($ok) { "stored and applied in $(Get-Seconds $t) s" } else { 'NOT applied in time' })"

    # 2. Older event second: stored, but the shipment keeps the newer state.
    $t = Get-Date
    Send-Text $older
    $ok = Wait-Until { @(Get-Events | Where-Object RowKey -eq $olderId).Count -eq 1 }
    $s = Get-Shipment
    $kept = $s.status -eq 'stored' -and $s.last_event_id -eq $newerId
    $results['older event stored, shipment kept newer state'] = $ok -and $kept
    "2. older event (received, 1 min older): $(if ($ok) { "stored in $(Get-Seconds $t) s" } else { 'NOT stored in time' }); shipment status $($s.status), last event $(if ($s.last_event_id -eq $newerId) { 'the newer one' } else { $s.last_event_id })"

    # 3. Repeat of the newer event: nothing changes.
    $before = $s | ConvertTo-Json -Compress
    Send-Text $newer
    $gone = Wait-Until { -not (Get-Peek $queue).Count } 120 2
    Start-Sleep -Seconds 45   # a failed try would make it visible again after 30 s
    $after = Get-Shipment | ConvertTo-Json -Compress
    $events = @(Get-Events)
    $same = $gone -and -not (Get-Peek $queue).Count -and -not (Get-Peek $poison).Count -and $after -eq $before -and $events.Count -eq 2
    $results['repeat changed nothing'] = $same
    "3. repeat of the newer event: queue empty $gone; shipments row unchanged $($after -eq $before); events for the shipment $($events.Count) (expected 2)"

    # 4. A details change: new destination, same status.
    $t = Get-Date
    Send-Text $edit
    $ok = Wait-Until { $s = Get-Shipment; $s -and $s.last_event_id -eq $editId }
    $s = Get-Shipment
    $events = @(Get-Events)
    $applied = $ok -and $s.destination -eq 'Drill bay 2' -and $s.status -eq 'stored' -and $s.last_event_type -eq 'shipment.details_changed' -and $events.Count -eq 3
    $results['details change applied, status kept'] = $applied
    "4. details change (destination Drill bay -> Drill bay 2): $(if ($ok) { "applied in $(Get-Seconds $t) s" } else { 'NOT applied in time' }); destination $($s.destination), status $($s.status), events for the shipment $($events.Count) (expected 3)"

    # 5. A bad message ends in the poison queue, kept as it was sent.
    $bad = "receiver drill $tn`: not an event"
    $t = Get-Date
    Send-Text $bad
    $ok = Wait-Until { (Get-Peek $poison).Count -ge 1 }
    $p = @(Get-Peek $poison)
    $decoded = if ($p.Count) { ConvertFrom-QueueContent $p[0].content } else { $null }
    $results['bad message in the poison queue, unchanged'] = $ok -and $p.Count -eq 1 -and $decoded.Text -eq $bad
    "5. bad message: $(if ($ok) { "in $poison after $(Get-Seconds $t) s" } else { 'NOT in the poison queue in time' }); content $(if ($decoded.Text -eq $bad) { "matches what was sent ($($decoded.Encoding))" } else { 'differs from what was sent' }); expires $(if ($p.Count) { $p[0].expirationTime } else { '-' })"

    # 6. The runbook's move-back procedure; a bad message returns to the poison queue.
    if ($p.Count -eq 1) {
        $m = @(az storage message get --queue-name $poison --visibility-timeout 300 @auth -o json --only-show-errors | ConvertFrom-Json)[0]
        az storage message put --queue-name $queue --content $m.content --time-to-live -1 @auth -o none --only-show-errors
        if ($LASTEXITCODE) { throw 'move-back: put failed' }
        az storage message delete --queue-name $poison --id $m.id --pop-receipt $m.popReceipt @auth -o none --only-show-errors
        if ($LASTEXITCODE) { throw 'move-back: delete failed' }
        $t = Get-Date
        $ok = Wait-Until { (Get-Peek $poison).Count -ge 1 }
        $p = @(Get-Peek $poison)
        $again = if ($p.Count) { ConvertFrom-QueueContent $p[0].content } else { $null }
        $results['moved back, failed again, back in the poison queue unchanged'] = $ok -and $p.Count -eq 1 -and $again.Text -eq $bad
        "6. moved back to $queue; $(if ($ok) { "back in $poison after $(Get-Seconds $t) s" } else { 'NOT back in time' }); content $(if ($again.Text -eq $bad) { 'still matches' } else { 'changed' })"
        if ($p.Count -eq 1) {
            $m = @(az storage message get --queue-name $poison --visibility-timeout 60 @auth -o json --only-show-errors | ConvertFrom-Json)[0]
            az storage message delete --queue-name $poison --id $m.id --pop-receipt $m.popReceipt @auth -o none --only-show-errors
            '   deleted from the poison queue (junk procedure)'
        }
    }
    else { $results['moved back, failed again, back in the poison queue unchanged'] = $false; '6. skipped (no single poison message)' }
}
finally { Remove-Variable key, auth -ErrorAction SilentlyContinue }

# 7. The receiver's log lines for the drill (Log Analytics; may lag a few minutes).
$workspace = az monitor log-analytics workspace show -g $group -n log-lark-edge-receiver --query customerId -o tsv
$kql = "AppTraces | where TimeGenerated > ago(30m) | where Message has '$shipId' or Message startswith 'bad message' | order by TimeGenerated asc | project TimeGenerated, Message"
'7. receiver log lines (Log Analytics):'
$lines = @(az monitor log-analytics query -w $workspace --analytics-query $kql -o json --only-show-errors | ConvertFrom-Json)
if ($LASTEXITCODE) { '   could not query Log Analytics (see the error above); use the portal query in docs/runbooks/receiver.md' }
elseif (-not $lines.Count) { '   none yet (ingestion can take a few minutes); use the portal query in docs/runbooks/receiver.md' }
else { $lines | ForEach-Object { "   $($_.TimeGenerated)  $($_.Message)" } }

$results.GetEnumerator() | ForEach-Object { "   $(if ($_.Value) { 'ok  ' } else { 'FAIL' }) $($_.Key)" }
if (@($results.Values | Where-Object { -not $_ }).Count -eq 0) { "RESULT: PASS. receiver drill on $queue took $(Get-Seconds $start) s." }
else { 'RESULT: FAIL (see the lines above).' }
