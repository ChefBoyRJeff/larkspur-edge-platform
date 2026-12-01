# Runbook: Queue receiver (Azure Functions)

How shipment events are read from the Azure queues and stored, how to deploy and check the receiver, what to do with a poison message, and how to remove it. Design: ADR-0014 (and ADR-0009 for the sync that fills the queues). Commands run in PowerShell 7 on the admin PC, signed in with `az login`, from the repository root. They use prod; for dev, replace `prod` with `dev`.

| Part | Name | Notes |
|---|---|---|
| Function app | `func-lark-rx-<suffix>` (Flex Consumption plan `asp-lark-edge-receiver`, East US, Python 3.14) | Functions `receive_dev` and `receive_prod`, one per queue, and `check_poison` (hourly) |
| Queues it reads | `larkspur-events-dev`, `larkspur-events-prod` in `stlarkintcqcbbxgapai5s` | Filled by each site's sync worker |
| Poison queues | `larkspur-events-dev-poison`, `larkspur-events-prod-poison` | A message lands here after 5 failed tries and **expires after 7 days** |
| Poison check | healthchecks.io check `larkspur-receiver-poison` | Pinged at minute 7 of every hour; emails on a poison message, a failed check, or a missed ping |
| Tables | `shipmentevents` (every event, once), `shipments` (latest state) in `stlarkintcqcbbxgapai5s` | Partition = site (`larkspur-dev`, `larkspur-prod`) |
| Host storage | `stlarkrx<suffix>` | The app's code package and its own bookkeeping; shared keys off |
| Logs | Application Insights `appi-lark-edge-receiver`, workspace `log-lark-edge-receiver` | 30 days, 0.1 GB a day cap |
| Resource group | `rg-lark-edge-integration` | Shares the $5 budget `budget-larkspur-edge-integration` |

The app signs in with its managed identity everywhere; there are no keys or connection strings in its settings.

Several commands below read the integration account's key into a variable for the `az storage` commands. It stays in memory, never on a command line you type, and is removed at the end. Start a session with:
```powershell
$acct = @(az storage account list -g rg-lark-edge-integration --query '[].name' -o tsv) | Where-Object { $_ -like 'stlarkint*' }
$key = az storage account keys list -g rg-lark-edge-integration -n $acct --query '[0].value' -o tsv
$auth = @('--account-name', $acct, '--account-key', $key)
```
and end it with `Remove-Variable key, auth`.

On Windows `az` runs through `cmd.exe`, so avoid JMESPath functions such as `starts_with(...)` or `length(@)` in `--query`: an argument without spaces reaches `cmd.exe` unquoted and its parentheses break the command (`-o was unexpected at this time`). Filter or count in PowerShell instead, as below.

## Deploy or change the Azure resources
```powershell
./azure/receiver/deploy.ps1
```
It runs `az bicep lint`, validates against Azure Policy, shows a what-if, asks for `yes`, deploys, and runs a second what-if that should show no changes. Read the what-if before typing `yes`: it should only create or modify resources named in the table above (plus role assignments). It needs no local parameter file; `azure/receiver/main.bicepparam` holds no secrets.

Role assignments can take a few minutes to apply. If the logs show `AuthorizationPermissionMismatch` (403) right after a new deployment, wait a few minutes: a message whose processing failed is retried (five tries, 30 s apart), and anything that still fails is in the poison queue (below). If the 403 keeps coming after failures and failed messages return only every 10 minutes, the custom role "Larkspur receiver queue message updater" (`queues/messages/write`) is missing from the two main queues; redeploy the resources. A new custom role can take a few minutes to replicate: if the deployment fails with `RoleDefinitionDoesNotExist`, run it again.

## Set up the poison check
Once, or to change the check:
1. In healthchecks.io, add a check named `larkspur-receiver-poison`: **Period** 1 hour, **Grace** 1 hour (so one missed run does not email), with the project's email integration.
2. Copy its ping URL and run:
   ```powershell
   ./azure/receiver/deploy.ps1 -SetPingUrl
   ```
   It reads the URL from the clipboard after you press Enter, clears the clipboard, and deploys it as the app setting `POISON_CHECK_PING_URL`. Later deployments without `-SetPingUrl` keep the current URL; the URL is never written to a file or Git.
3. After the next minute 7, the check shows a ping with the text `poison queues: larkspur-events-dev-poison 0, larkspur-events-prod-poison 0`.

Without a ping URL the function logs `poison check skipped` and does nothing.

## Event types
The receiver accepts `shipment.received`, `shipment.status_changed` and `shipment.details_changed` (a supervisor corrected the consignee or destination; `from_status` equals `to_status`). It refuses any other type, so the message ends in the poison queue. **When the app gains a new event type, deploy the receiver that accepts it first**, check it with the receiver drill in dev, and only then release the app. The same order applies to a new shipment field (such as `receiving_dock`): a receiver that doesn't know a field ignores it, so the shipments table would miss it until the receiver is updated.

## Deploy the code
After any change under `receiver/`. If dependencies changed, refresh the lock and the exported list first (CI fails when they differ):
```powershell
cd receiver
uv lock
uv export --frozen --no-dev --no-header --format requirements-txt -o requirements.txt
cd ..
```
Then:
```powershell
./azure/receiver/deploy.ps1 -Code
```
It zips `function_app.py`, `host.json`, `requirements.txt` and `larkspur_receiver/`, deploys them with a remote build (Azure installs the packages), and lists the functions found. Expected: `receive_dev` and `receive_prod`. An empty list means the app could not load the code; see the logs below.

## Check it works
Queue length (peeking does not remove messages; empty or nearly empty is normal):
```powershell
@(az storage message peek --queue-name larkspur-events-prod --num-messages 32 @auth -o json --only-show-errors | ConvertFrom-Json).Count
@(az storage message peek --queue-name larkspur-events-prod-poison --num-messages 32 @auth -o json --only-show-errors | ConvertFrom-Json).Count
```
The latest state of every prod shipment, newest first, and the events of one shipment (put its tracking number in `$tn`):
```powershell
az storage entity query --table-name shipments --filter "PartitionKey eq 'larkspur-prod'" --select tracking_number status last_event_at @auth --query 'items' -o json --only-show-errors | ConvertFrom-Json | Sort-Object last_event_at -Descending | Format-Table tracking_number, status, last_event_at
$tn = '<tracking number>'
az storage entity query --table-name shipmentevents --filter "PartitionKey eq 'larkspur-prod' and tracking_number eq '$tn'" --select event_type from_status to_status occurred_at actor @auth --query 'items' -o json --only-show-errors | ConvertFrom-Json | Sort-Object occurred_at | Format-Table event_type, from_status, to_status, occurred_at, actor
```
Table storage has no "order by", so the output is sorted in PowerShell. Table storage returns at most 1,000 rows per request; when there are more, the raw output (without `--query`) has a `nextMarker` to pass back with `--marker`.

## Logs
In the Azure portal: **Application Insights `appi-lark-edge-receiver` → Logs**, then:
```kusto
traces
| where timestamp > ago(1h)
| where message startswith "event " or message startswith "bad message"
| project timestamp, operation_Name, severityLevel, message
| order by timestamp desc
```
- `event <id> <type> for shipment <id>: stored, shipment created` (first event) or `stored, shipment updated` is the normal case.
- `duplicate, …` means the sync sent the event again (expected now and then; ADR-0009). It is stored once.
- `shipment already-applied` or `shipment older-ignored` means the shipment row already reflected that event or a newer one.
- `bad message <message id> on <site> (try <n>): <reason>` means the message is not a valid event; after the fifth try it moves to the poison queue. The body is never logged.

Failures that are not bad messages (for example permissions or a table outage) show in `exceptions` and the function's **Invocations** tab, and are retried the same way.

## Poison messages
A message in `<queue>-poison` failed five times. Nothing is lost, but nothing reads it either, so a person decides.

1. **Look at it** (decode the base64 content to see the JSON):
   ```powershell
   $poison = az storage message peek --queue-name larkspur-events-prod-poison --num-messages 32 @auth -o json --only-show-errors | ConvertFrom-Json
   foreach ($m in $poison) {
       $body = $m.content
       try { $body = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($body)) } catch { }
       "$($m.id) inserted $($m.insertionTime), expires $($m.expirationTime)"
       $body
   }
   ```
   Note `expires` (7 days after it arrived): deal with the message before then, or it is gone.
2. **Find why** in the logs: the `bad message … : <reason>` lines around its insertion time.
3. **Decide:**
   - **The receiver was wrong** (a bug, or a new field it should accept): fix it, deploy the code, then **move the message back** so it is processed again. The content goes back exactly as it is:
     ```powershell
     $q = 'larkspur-events-prod'
     $m = (az storage message get --queue-name "$q-poison" --visibility-timeout 300 @auth -o json --only-show-errors | ConvertFrom-Json)[0]
     az storage message put --queue-name $q --content $m.content --time-to-live -1 @auth -o none --only-show-errors
     az storage message delete --queue-name "$q-poison" --id $m.id --pop-receipt $m.popReceipt @auth -o none --only-show-errors
     ```
     Repeat for each message. If it fails again it returns to the poison queue.
   - **The message is junk** (not from the sync worker): delete it. Get it as above, then run only the `az storage message delete` line.

The poison check emails (through healthchecks.io) within about an hour of a message landing here; the ping's text shows the counts. After the queue is empty again, the next hourly ping marks the check up.

## Receiver drill
Run in **dev only**, after deploying new receiver code and every few months:
```powershell
./platform/drills/receiver-drill.ps1
```
It sends events for one made-up shipment (`DRILL-RX-<time>`) to the dev queue and checks that:
- a newer event is applied;
- an older event that arrives later is stored but doesn't change the shipment;
- a repeat of an event changes nothing.

It then sends a bad message, waits for it in the poison queue, moves it back with the procedure above, waits for it to return, and deletes it. It finishes with the receiver's log lines and `RESULT: PASS` or `FAIL`. It takes about 10 minutes (a bad message needs five tries, about a minute apart, before the poison queue); the made-up shipment and its 2 events stay in the dev tables. While it runs, the poison check may see the drill's bad message and email; the next hourly ping after the drill marks it up again. Both dev queues must be empty when it starts. The uplink drill (`docs/runbooks/sync.md`) covers the other half: events made while the site is offline reach this receiver.

## Cost
Expected **$0 a month** (ADR-0014): Flex Consumption's free monthly grant (250,000 executions, 100,000 GB-s) covers a few hundred events a day by a wide margin; storage and the capped logs are cents. Check actual cost in **Cost Management → Cost analysis**, scoped to `rg-lark-edge-integration`. The budget emails at $2.50 and $5.

## Stop or remove the receiver
**Pause** (messages wait in the queues, nothing is lost):
```powershell
$app = az deployment group show -g rg-lark-edge-integration -n lark-edge-receiver --query properties.outputs.functionAppName.value -o tsv
az functionapp stop -g rg-lark-edge-integration -n $app
```
`az functionapp start` resumes; the backlog is processed.

**Remove** every resource of this module (the queues, the sync and its budget stay):
```powershell
$g = 'rg-lark-edge-integration'
$out = (az deployment group show -g $g -n lark-edge-receiver --query properties.outputs -o json | ConvertFrom-Json)
$app = $out.functionAppName.value
$principal = az functionapp identity show -g $g -n $app --query principalId -o tsv
az role assignment list --assignee $principal --all --query '[].id' -o tsv | ForEach-Object { az role assignment delete --ids $_ }
az functionapp delete -g $g -n $app
az functionapp plan delete -g $g -n asp-lark-edge-receiver --yes
az storage account delete -g $g -n $out.hostStorageName.value --yes
az resource delete -g $g -n appi-lark-edge-receiver --resource-type Microsoft.Insights/components
az monitor log-analytics workspace delete -g $g -n log-lark-edge-receiver --force --yes
az role definition delete --name "Larkspur receiver queue message updater - $g" --scope (az group show -n $g --query id -o tsv)
az resource delete -g $g -n 'Failure Anomalies - appi-lark-edge-receiver' --resource-type microsoft.alertsManagement/smartDetectorAlertRules
az resource delete -g $g -n 'Application Insights Smart Detection' --resource-type microsoft.insights/actionGroups
```
Application Insights created the last two (a smart-detection alert and its action group) by itself; both are free. Then delete the `larkspur-receiver-poison` check in healthchecks.io, or it emails once its pings stop.

The two tables (the stored records) and the two poison queues stay in the integration account and cost cents. To remove them too, check the poison queues are empty, then:
```powershell
foreach ($t in 'shipmentevents', 'shipments') { az storage table delete --name $t @auth --only-show-errors }
foreach ($q in 'larkspur-events-dev-poison', 'larkspur-events-prod-poison') { az storage queue delete --name $q @auth --only-show-errors }
```
Afterwards the sync drill drains the queue again instead of checking the table (`docs/runbooks/sync.md`).
