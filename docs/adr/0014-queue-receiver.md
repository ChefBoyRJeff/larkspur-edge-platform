# ADR-0014: Queue receiver on Azure Functions Flex Consumption, exactly once per event_id

- **Status:** Accepted
- **Date:** 11-30-2026

## Context
Since the Integration module (ADR-0009), each site's sync worker sends every shipment change to its own Azure Storage Queue (`larkspur-events-dev`, `larkspur-events-prod`), at least once, and the messages never expire. Nothing read them yet. Module 4 of Phase 2 ("Queue receiver") adds the company's side: every event must be **processed once per `event_id`**, the result must not go backwards when events arrive out of order, and the Azure cost must be approved first (approved 11-30-2026: expected $0 a month, worst case under $0.50).

## Decision
- **Azure Functions, Flex Consumption plan** (`asp-lark-edge-receiver`, FC1, East US, 512 MB instances, at most 40), Python 3.14, Python v2 programming model (`receiver/function_app.py`). Two queue-triggered functions, `receive_dev` and `receive_prod`, one per queue. It lives in `rg-lark-edge-integration`, so that group's $5 budget covers it. Bicep: `azure/receiver/main.bicep`; deployment: `azure/receiver/deploy.ps1` (resources, then `-Code`).
- **Exactly once by key, not by luck:** table `shipmentevents` (in the integration storage account) has one row per event, partition = site, row key = `event_id`. Inserting a second row with the same key fails with 409 Conflict, so a repeat is counted as a duplicate and stored once. The event's full JSON is kept in the row.
- **Latest state without going backwards:** table `shipments` has one row per shipment (partition = site, row key = shipment ID) with the status and details as of the newest event applied. An event changes it only if it is newer than the row's last event, by `occurred_at` and then `event_id` as a tie-break. The write is conditional on the row's ETag (optimistic concurrency), so two instances can't overwrite each other; on a conflict the receiver re-reads and compares again, five times, before letting the queue retry the message.
- **Both steps run for every message, repeats included,** so a message whose first try stored the event but failed before updating the shipment is finished by the retry. The shipment step is idempotent (`already-applied` when it has seen the event).
- **Bad messages are kept, not dropped:** a message that is not the sync worker's format (`schema` 1), names the other site, or has an unknown event type fails; after five tries Azure Functions moves it to `<queue>-poison` (created by the Bicep). The body is never logged, only the message ID and the reason. Azure Functions puts a poison message in with the queue's default lifetime of **7 days**, so it must be dealt with within a week.
- **Poison check:** a third function, `check_poison`, runs at minute 7 of every hour. It reads each poison queue's approximate message count (Get Queue Metadata, with the managed identity) and pings a healthchecks.io check: a plain ping when both are empty, `/fail` with the counts otherwise, `/fail` if counting fails. healthchecks.io emails on a failure and also when the hourly ping stops, so the same check notices a stopped receiver. The ping URL is an app setting that `deploy.ps1` carries forward (or reads from the clipboard with `-SetPingUrl`); it is never in Git. Standard library only (`larkspur_receiver/health.py`).
- **No keys anywhere:**
  - The app signs in with its **system-assigned managed identity** to everything: queues, tables, its own storage account and Application Insights.
  - Each role is scoped as tightly as Azure allows:

| Scope | Role |
|---|---|
| The two queues | Storage Queue Data Reader, Storage Queue Data Message Processor, and the custom role "Larkspur receiver queue message updater" (`queues/messages/write` only) |
| The two poison queues | Storage Queue Data Contributor |
| The two tables | Storage Table Data Contributor |
| The host storage account | Storage Blob Data Owner |
| Application Insights | Monitoring Metrics Publisher |

  - The custom role exists because Azure Functions reschedules a failed message with Update Message, which needs `queues/messages/write`; the two built-in roles above don't include it. Without it (first drill, 11-30-2026) the host got 403 `AuthorizationPermissionMismatch` and a failed message came back only after the 10-minute default instead of 30 s. `messages/write` also allows adding messages to those two queues; the only built-in role with it, Storage Queue Data Contributor, can also clear and delete queues.
  - The host storage account (`stlarkrx…`) has shared keys turned off.
  - Application Insights accepts Entra sign-in only.
  - Publishing with user names and passwords (SCM, FTP) is off.
  - The edge's credentials stay send-only.
- **Logs:** a Log Analytics workspace (30 days) with a **0.1 GB daily cap**, and workspace-based Application Insights with sampling off (the volume is tiny). Function logs carry the event ID, type, shipment and outcome; the Azure SDK's own logs are limited to warnings (otherwise it logs every HTTP request).
- **Code:** pure processing rules in `larkspur_receiver/core.py` (no Azure imports), the Table storage adapter in `larkspur_receiver/tables.py`, and the triggers in `function_app.py`. Dependencies (`azure-functions`, `azure-data-tables`, `azure-identity`) are locked with uv. Azure's remote build installs `requirements.txt`, which CI checks matches `uv.lock`. CI job `receiver-checks` runs ruff and the tests.

- **Knock-on changes:** the resource group now has two storage accounts, so the scripts that found "the" account (`new-sync-credential.ps1`, `sync-drill.ps1`, the sync runbook) pick the one whose name starts with `stlarkint`, filtering in PowerShell (on Windows `az` runs through `cmd.exe`, which breaks on a JMESPath function's parentheses in an unquoted argument). The uplink drill checks the receiver's `shipmentevents` table instead of draining the queue, which would race the receiver; without a receiver it drains the queue as before.

## Alternatives considered
- **Classic Consumption plan:** its Linux version retires on 09-30-2028; Flex is Microsoft's recommended serverless plan.
- **A worker on the Pis reading the queue:** no Azure compute, but the edge would need a credential that can read and delete, which breaks the send-only design (ADR-0009), and it would stop when the site is offline.
- **Logic Apps (Consumption):** no code, but per-action pricing and logic that can't be unit-tested.
- **Deduplicating in memory or with a "seen" cache:** lost on restart and not shared between instances; the table key is durable and shared.
- **Service Bus duplicate detection:** works only for a time window and needs Standard tier (base charge); the table key is permanent and costs cents.
- **Cosmos DB or Azure SQL for the records:** richer queries, but a base cost or more setup than a few hundred rows a day need; Table storage is enough for "what happened" and "where is it now".
- **One function app per environment:** separate identities, so dev could not touch prod's tables, at the cost of a second app, storage account and deployment. One app with two functions was chosen; both environments' data are in separate partitions and the processing refuses a message whose `site` doesn't match its queue.

## Consequences
- **Cost (East US, 11-30-2026):** Flex Consumption on-demand includes 250,000 executions and 100,000 GB-s free per month per paid subscription (the subscription is pay-as-you-go). A few hundred events a day is about 10,000 executions and 5,000 GB-s (each execution is billed at least 1 s at 0.5 GB), plus about 720 poison checks a month, so expected **$0**. Storage and the capped logs are cents; healthchecks.io's free plan covers the check.
- **Teardown:** deleting the function app, its plan, the host storage account, the workspace, Application Insights (and the smart-detection alert and action group it created), the custom role, the two tables and the two poison queues removes every charge of this module; the queues and the edge are unaffected (messages wait in the queues again).
- **Order:** `shipmentevents` holds every event; `shipments` holds the newest by `occurred_at`. Events from one site's clock are compared with each other only, so clock skew between sites does not matter.
- **Limits:** one identity serves both environments (separation is by queue and partition, not by identity); a poison message needs a person (runbook) within 7 days; the poison check notices within about an hour, not at once; a failed message is retried every 30-60 s (30 s visibility plus up to 30 s between polls), so it reaches the poison queue about 4 minutes after it arrives.

## Measured results (dev, 11-30-2026)
- **Backlog:** both functions found after the code deploy; the 4 dev events waiting in the queue were stored (1 shipment). The 15 earlier dev events had been drained from the queue by the 11-26 uplink drill before the receiver existed (8 from the worker's first start plus the drill's 7, matching ADR-0009). Prod had sent nothing yet (its sample data was never sent).
- **Receiver drill** (`platform/drills/receiver-drill.ps1`, PASS, 579 s): a newer event was stored and applied in 12 s; an older one arriving after it was stored in 11 s and left the shipment unchanged (`older-ignored`); a repeat changed nothing (`duplicate, shipment already-applied`); a bad message reached the poison queue after 251 s (five tries about 50-57 s apart), unchanged and base64-encoded, expiring after 7 days; moved back with the runbook's procedure, it failed again and returned after 227 s, then was deleted.
- **Uplink drill** (`platform/drills/sync-drill.ps1`, PASS): 7 events made during a 50 s outage with a worker restart; the worker caught up 6 s after the link returned, and all 7 were in `shipmentevents` within 10 s (the drill checks every 10 s).
- **Poison check** (12-01-2026): run once through the admin API, it counted both poison queues (0 and 0) in 1.4 s and the healthchecks.io check turned up.
- **Found by the drills and fixed:**
  - Update Message needs `queues/messages/write` (the custom role above): 403s, and retries every 10 minutes, until it was added.
  - On the Flex plan `az functionapp show` puts the app's state under `properties`.
  - The Azure SDK logged every request.
  - The uplink drill's shipments needed a bin once storing required one (warehouse features).
