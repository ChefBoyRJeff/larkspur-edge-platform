# Site DNS (Pi-hole on lark-dns-01)

Pi-hole on `lark-dns-01` (192.168.1.202, Raspberry Pi 4) answers DNS for the site: local names under `larkspur.home.arpa` and everything else through Quad9. It replaces the hosts-file entries on the admin PC (ADR-0011). The cluster does not use it: pods resolve through CoreDNS, which forwards to Quad9 directly (see "Cluster DNS" below), and the blackbox exporter keeps its own `hostAliases`.

| Name | Address |
|---|---|
| track, track-dev, grafana, test, k3s-api `.larkspur.home.arpa` | 192.168.1.50 (kube-vip shared address) |
| lark-sw01, lark-k3s-01..03, lark-dns-01 `.larkspur.home.arpa` | the device's fixed address |
| lark-hv01, lark-dc01, lark-sync01 `.larkspur.home.arpa` | 192.168.1.51, .52, .53 (the Windows servers; they also register themselves in `ad.larkspur.home.arpa`) |

The records and upstreams live in `ansible/roles/pihole/defaults/main.yml`. To add or change one, edit that list and rerun the playbook; Ansible sets them with `pihole-FTL --config`, which applies them without a restart. Do not change them in the web interface: the next run puts the list back.

## Install or update
WSL, from `ansible/`:
```bash
ansible-playbook playbooks/site.yml -K --limit lark-dns-01
```
The first run downloads the official installer and runs it unattended (a few minutes). Every run ends by asking Pi-hole for `track.larkspur.home.arpa`, `lark-dc01.ad.larkspur.home.arpa` and `lark-hv01.larkspur.home.arpa`, and fails unless each answers its expected address.

## Set the web password
The installer sets a random password and the playbook does not print it. Create one in the password manager, then:
```powershell
ssh -t larkadmin@lark-dns-01.local "sudo pihole setpassword"
```
The web interface is `http://192.168.1.202/admin/`.

## Check
PowerShell, from any device on the network:
```powershell
Resolve-DnsName track.larkspur.home.arpa -Server 192.168.1.202 -DnsOnly
Resolve-DnsName microsoft.com -Server 192.168.1.202 -DnsOnly
```

## Point the admin PC at Pi-hole
Send only the site's names to Pi-hole with a Name Resolution Policy Table (NRPT) rule; the PC's normal DNS stays on the gateway (ADR-0011). Pointing the adapter's DNS at Pi-hole first was tried and did not work: Windows still got "name does not exist" from the gateway. PowerShell as Administrator:
```powershell
Add-DnsClientNrptRule -Namespace '.larkspur.home.arpa' -NameServers 192.168.1.202 -Comment 'Larkspur site DNS (Pi-hole on lark-dns-01)'
Clear-DnsClientCache
Resolve-DnsName track.larkspur.home.arpa -DnsOnly
```
When it answers 192.168.1.50, back up `C:\Windows\System32\drivers\etc\hosts` and remove its `larkspur.home.arpa` lines. Check: `Get-DnsClientNrptRule`, then open the sites.

**Undo:** `Get-DnsClientNrptRule | Where-Object Namespace -contains '.larkspur.home.arpa' | Remove-DnsClientNrptRule -Force`, and restore the hosts file from its backup.

## Limits
- One DNS server. If lark-dns-01 is down, the site's names stop resolving on the PC (internet names still work through the gateway); the sites themselves keep running.
- Not monitored by Prometheus yet, and not patched by `patch.yml` (patch it with `sudo apt update && sudo apt full-upgrade` and `sudo pihole -up`).
- **Active Directory domain:** Pi-hole forwards `ad.larkspur.home.arpa` to the domain controller `lark-dc01` (192.168.1.52) with one dnsmasq line (`misc.dnsmasq_lines` in the role defaults); the domain controller forwards everything else back to Pi-hole. Each run checks `lark-dc01.ad.larkspur.home.arpa` as well as `track.larkspur.home.arpa`.

## Cluster DNS (CoreDNS)
Pods ask CoreDNS (10.43.0.10). CoreDNS answers cluster names itself and forwards everything else to the servers in the kubelet's resolver file. That file is `/etc/rancher/k3s/resolv.conf` on every k3s server, written by the `k3s_server` role from `k3s_upstream_dns` in `ansible/inventory/group_vars/k3s_cluster.yml` (Quad9, no search domain). Before 12-13-2026 CoreDNS used the gateway's DNS, which timed out for minutes at a time and broke the dead man's switch (ADR-0015).

**Check** (PowerShell):
```powershell
foreach ($n in 'lark-k3s-01','lark-k3s-02','lark-k3s-03') { "$n " + (kubectl get --raw "/api/v1/nodes/$n/proxy/configz" | ConvertFrom-Json).kubeletconfig.resolvConf }
$p = kubectl -n kube-system get pod -l k8s-app=kube-dns -o jsonpath='{.items[0].metadata.name}'
kubectl get --raw "/api/v1/namespaces/kube-system/pods/${p}:9153/proxy/metrics" | Select-String 'coredns_proxy_request_duration_seconds_count'
```
Every node shows `/etc/rancher/k3s/resolv.conf`, and every `to=` is a Quad9 address. A `to=` with the gateway (192.168.1.254) means CoreDNS was not restarted after the change.

**Change the upstream servers:** edit `k3s_upstream_dns`, then from WSL in `ansible/` run `ansible-playbook playbooks/site.yml -K --limit k3s_server --check --diff` and, if the diff shows only the resolver file, the same without `--check --diff`. k3s restarts one server at a time. Then restart CoreDNS so it reads the new file:
```powershell
kubectl -n kube-system delete pod -l k8s-app=kube-dns
kubectl -n kube-system rollout status deployment/coredns
```
**Symptoms of an upstream problem:** Alertmanager logs `lookup ... on 10.43.0.10:53: server misbehaving` or `i/o timeout`, and CoreDNS logs `[ERROR] plugin/errors` lines naming the upstream server (`kubectl -n kube-system logs -l k8s-app=kube-dns --since=1h`).
