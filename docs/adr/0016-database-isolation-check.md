# ADR-0016: Database instances can check on each other, and shut down in 30 seconds

- **Status:** Accepted
- **Date:** 12-14-2026

## Context
On 12-14-2026 the dev database failed over at noon, and `LarkspurDatabaseDown` fired from 12:03 to 12:08 PM. A read-only diagnosis (Kubernetes state, both instances' logs, the operator's log, Prometheus) showed the chain:

| Time (EST) | What happened |
|---|---|
| 12:00:02–12:00:04 PM | k3s took its scheduled etcd snapshot on all three servers (default schedule: 00:00 and 12:00 system time, and the nodes run on Eastern time) |
| 12:00–12:01 PM | Kubernetes API p99 latency reached 4.9 s; normally it is well under 1 s |
| Same minute | The liveness probe failed 4 times on both **primaries** (dev and prod); the replicas had no failures |
| 12:00:28 PM | The kubelet stopped the dev primary (`Received termination signal`), which began a smart shutdown |
| 12:00:28–12:03:28 | Smart shutdown waited the full 180 s default (`smartShutdownTimeout`) for clients to disconnect |
| 12:03:30–12:03:35 | The operator promoted the replica |

Why only the primaries: since CloudNativePG 1.27, a primary's liveness probe includes an isolation check. It fails when the primary can reach neither the Kubernetes API nor any other instance's status endpoint on port 8000, and the kubelet then restarts it. The network policies allowed instance-to-instance traffic on 5432 only, so every primary already counted its peer as unreachable: prod's primary logged `Instance connectivity error` every 10 seconds (8,640 times in 24 hours), and the replicas none. A slow API was then enough to fail the check. At midnight the API was just as slow, but each primary failed only 2 probes, one short of the 3 that restart it.

The dev failover of 12-06 happened at the same time of day (12:03 PM), but Prometheus no longer had that day's data, so its cause is not confirmed.

## Decision
- **New NetworkPolicy `allow-larkspur-db-instance-status`:** the database pods may reach each other on TCP 8000, ingress and egress. A primary can now see its peer, so a slow API alone no longer makes it look isolated.
- **`smartShutdownTimeout: 30`** in the Cluster spec (default 180): a stopping primary waits at most 30 s for clients before a fast shutdown, so a failover finishes in well under the alert's 2 minutes.
- **Dev first, then prod.** Dev got the change on 12-14-2026 (PR #141); prod got the same two changes in a separate pull request on 12-20-2026, after dev had run through its snapshots without a failover.

## Alternatives considered
- **Turn the isolation check off:** removes the restarts, and also the protection against a real split brain (a primary cut off from the cluster that keeps taking writes). CloudNativePG recommends keeping it on.
- **Move or spread out the etcd snapshots:** treats the symptom. Anything else that slows the API for 30 s would trigger the same failover.
- **Raise the liveness failure threshold or the isolation check's timeouts:** also slows detection of a primary that really is cut off.
- **`smartShutdownTimeout: 0`:** fastest failover, but every open connection is cut at once. 30 s lets short requests finish.

## Consequences
- Database pods can open connections to each other's status endpoint. That port only serves CloudNativePG's instance manager, which already accepts the operator's connections.
- A connection still open 30 s into a shutdown is closed. The app's next request reconnects through the `larkspur-db-rw` service.
- The etcd snapshots still slow the API twice a day; this change makes the databases tolerate it rather than removing it.

## Measured results (12-14-2026, before the change)
- Evidence from two read-only scripts (`dbdev-diag`, `dbdev-diag2`), each run under Pester first (19 and 14 tests).
- `Instance connectivity error` lines in 24 hours: prod primary 8,640, dev primary 1,646 since it became primary at 12:03:42 PM, prod replica 0.
- Failed liveness probes: 4 per primary at 12:01 PM, 2 per primary at 12:01 AM, none on the replicas.

## Results in dev (12-14 to 12-20-2026)
- `Instance connectivity error` lines on the dev primary stopped when the policy arrived (last one 4:46:42 PM on 12-14) and none appeared afterwards.
- The dev primary stayed `larkspur-db-1` from 12-14 12:03 PM through the snapshots of 12-15 to 12-19 (10 snapshots), with no `LarkspurDatabaseDown` alert.
- Not measured: the probe counts at those snapshots. Prometheus keeps about a day of history, and the cluster was powered off from 12-19 1:37 PM to 12-20 5:52 PM, so the 12-15 data was gone by the time it was checked. Prod, without the change, also did not fail over in that period, so the clearest evidence for the change is the missing error lines, not the absence of a failover.
