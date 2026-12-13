# ADR-0015: Cluster DNS forwards to Quad9, not the home gateway

- **Status:** Accepted
- **Date:** 12-13-2026

## Context
From 12-11 to 12-13 the healthchecks.io check "Larkspur alert pipeline" went down and came back 15 times (about 43 minutes in all), and Alertmanager sent `AlertmanagerFailedToSendAlerts` emails. The pods, nodes and Alertmanager were all healthy the whole time (0 restarts since 11-27). A read-only diagnostic on 12-13 (12:46 PM) showed where the problem was:

- **Alertmanager:** 577 failed notifications in 48 hours (513 webhook, 64 email). The most common error was `lookup hc-ping.com on 10.43.0.10:53: server misbehaving`. 10.43.0.10 is CoreDNS.
- **CoreDNS:** forwards everything outside the cluster to `/etc/resolv.conf`, which k3s took from each node. The nodes got that file from the AT&T gateway by DHCP: the gateway's IPv4 address (192.168.1.254), its IPv6 address, and the search domain `attlocal.net`. CoreDNS logged 4,149 errors in 48 hours:
  - read timeouts to 192.168.1.254
  - "network is unreachable" to the gateway's IPv6 address (the pod network is IPv4 only, so that server could never answer)
  - every outside name asked twice, once with `.attlocal.net` added, because pods inherited the gateway's search domain
- **Prometheus:** 4,083 SERVFAIL answers from CoreDNS in 48 hours. Every 15-minute step with failed webhooks (11 of 11) also had a SERVFAIL spike, for example 13 failures and 977 SERVFAILs at 3:01 AM on 12-13.
- **From the admin PC** (same gateway, Windows DNS client) the same name resolved in 4 to 14 ms, so the gateway was slow or dropping some queries, not down.

One stretch was a real internet outage, not DNS: 12-11 from about 2:22 to 2:52 PM, when connections to Gmail and hc-ping.com timed out as well.

## Decision
- **The kubelet on every k3s server uses its own resolver file,** `/etc/rancher/k3s/resolv.conf`, set with k3s's `resolv-conf` option in `/etc/rancher/k3s/config.yaml`. CoreDNS forwards to whatever is in that file, so the cluster no longer depends on the gateway's DNS.
- **The file lists Quad9** (`9.9.9.9` and `149.112.112.112`), the same upstreams Pi-hole uses (ADR-0011), and **no search domain**.
- **Ansible owns it:** the list is `k3s_upstream_dns` in `ansible/inventory/group_vars/k3s_cluster.yml`, the `k3s_server` role writes the file from `templates/resolv.conf.j2`, and a change restarts k3s one server at a time (`serial: 1`), so the cluster stays up.
- **CoreDNS is restarted once** after the change. It reads the resolver file when it starts.
- **The nodes' own DNS is not changed.** Only the cluster's lookups move to Quad9.

## Alternatives considered
- **Point the cluster at Pi-hole (lark-dns-01):** one Raspberry Pi with no failover, so the whole cluster's outside lookups would depend on one more box. The cluster doesn't need the site's names (ADR-0011). Pi-hole itself forwards to Quad9, so going there directly removes a hop and a single point of failure.
- **Change the `forward` line in CoreDNS's Corefile:** k3s manages the CoreDNS manifest and puts it back on restart. The resolver file is the setting k3s provides for this.
- **Change the DNS servers the gateway hands out by DHCP:** that would change DNS for every device in the house, not just the cluster.
- **Turn off IPv6 on the nodes:** fixes only the unreachable IPv6 server, not the timeouts or the search domain.
- **Leave it and widen the healthchecks.io grace time:** hides the symptom. Real alert emails would still fail on the same lookups.

## Consequences
- The cluster's outside lookups depend on Quad9 and the internet connection, not on the gateway. If the internet is down, nothing outside resolves anyway.
- Two upstream servers instead of one.
- Pods only get the new search list (no `attlocal.net`) when they are recreated. Older pods still try the `.attlocal.net` name first, but Quad9 answers it quickly with NXDOMAIN, so it costs a few milliseconds instead of a timeout. Patching and node restarts replace them over time.
- The nodes themselves (apt, image pulls) still use the gateway's DNS.
- A new k3s server gets the file from the same role, so it can't be missed on a rebuild.

## Measured results (12-13-2026)
- **Dry run** (`site.yml --limit k3s_server --check --diff`): on each server, only the new resolver file and the one `resolv-conf` line, `failed=0`. "Install script for k3s present" also showed changed on all three; that task only downloads the k3s install script, and the pinned k3s version check stayed `ok`, so k3s was not reinstalled.
- **Real run:** the same playbook without `--check`. The role restarts k3s on one server at a time and waits for it to be Ready before the next. The verification below shows all three now use the new file.
- **Verification (4:37 PM):**
  - every kubelet's `resolvConf` (read from the node's configz endpoint) is `/etc/rancher/k3s/resolv.conf`
  - CoreDNS restarted on lark-k3s-02 and logged **0 errors** since
  - from an Alertmanager pod, `hc-ping.com` and `smtp.gmail.com` resolved 5 of 5 times each
  - Prometheus showed **0 SERVFAILs** in the 10 minutes after the change
- **The new CoreDNS pod's own counters** (4:39 PM): 17 forwarded queries, all to Quad9 (10 to `9.9.9.9`, 7 to `149.112.112.112`), all answered NOERROR or NXDOMAIN, none to the gateway.
