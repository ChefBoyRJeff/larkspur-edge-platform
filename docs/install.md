# Install Larkspur Edge from scratch

How to rebuild the whole site from nothing, in build order: the Pis and k3s, the platform, Azure, the secrets, both environments, the Windows servers and the domain, Entra ID, and the monitoring of the Windows servers. Most steps link to the runbook or script that holds the detail. Expect about two hours for the cluster and several more for the Windows servers (the domain alone took about two), most of it waiting.

Use this guide for a new site or after losing two or more nodes. To replace one node, use `docs/runbooks/replace-a-node.md` instead. If the Windows servers survived (a cluster-only rebuild), skip steps 9, 10 and 12; if only the Windows servers were lost, do steps 9, 10 and 12, then 13.

**How far this is proven:** the guide has not been run end to end on blank hardware. Its steps are the procedures used to build the site between 11-2026 and 12-02-2026, each run at the time, and the final check (step 13, `platform/checks/site-check.ps1`) passed all 26 checks on the running site on 12-02-2026.

## What you need
| What | Notes |
|---|---|
| 3 Raspberry Pis for the cluster and 1 for DNS, with SD cards, power, and a LAN with fixed addresses | k3s servers `lark-k3s-01` (Pi 5, 192.168.1.199), `lark-k3s-02` (Pi 5, .200), `lark-k3s-03` (Pi 4, .201); Pi-hole on `lark-dns-01` (Pi 4, .202); 192.168.1.50 free for kube-vip, outside the DHCP range |
| A Windows server for Hyper-V: `lark-hv01` (Dell 3620, 192.168.1.51), with 192.168.1.52 and .53 free for its VMs | Windows Server 2025 evaluation ISO (Microsoft Evaluation Center); `docs/runbooks/active-directory.md` gives the build and SHA-256 used |
| Admin PC: Windows, PowerShell 7, Git, VS Code | Clone this repository to `C:\Development\larkspur-edge-platform` |
| WSL (Ubuntu) with Ansible and the `larkspur_ansible` SSH key | For the node playbooks |
| kubectl, kubeseal 0.41.2 (`%LOCALAPPDATA%\Programs\kubeseal`), Azure CLI with Bicep | kubeseal must match the controller in `platform/apps/sealed-secrets.yaml` |
| Helm | Only to install Argo CD once (step 4) |
| Raspberry Pi Imager | Step 1 |
| A password manager (Bitwarden) | Every password in this guide is created and stored there; none is ever pasted into chat, Git or a ticket |
| GitHub access to `ChefBoyRJeff/larkspur-edge-platform`, an Azure subscription, a Gmail account with an app password | |
| A Microsoft Entra tenant (Entra ID Free) with a cloud-only Global Administrator protected by MFA | For Connect Sync and Larkspur Track sign-in (`docs/runbooks/entra.md`) |
| A healthchecks.io account (free) | For the receiver's poison check (step 6) |

## 1. Flash the cards
Follow `docs/runbooks/replace-a-node.md`, "2. Flash a new card", once for each Pi, with hostnames `lark-k3s-01`, `lark-k3s-02`, `lark-k3s-03` and `lark-dns-01`. If the PC knew earlier cards, forget their host keys (same runbook, step 3).

## 2. Install k3s with Ansible (WSL)
```bash
cd /mnt/c/Development/larkspur-edge-platform/ansible
ansible-playbook playbooks/site.yml -K
```
It configures every Pi, installs the pinned k3s version (`ansible/inventory/group_vars/k3s_cluster.yml`) on the servers one at a time (lark-k3s-01 starts the etcd cluster, the others join it), and installs Pi-hole on lark-dns-01. The k3s nodes reboot once. Running it a second time must report `changed=0`. Then set the Pi-hole web password (`docs/runbooks/dns.md`).

On a new site the last Pi-hole task fails on `lark-dc01.ad.larkspur.home.arpa`: that name is answered by the domain controller, which does not exist until step 9 (the Pi-hole play runs last, so the nodes and k3s are already done). Step 9 runs the Pi-hole play again once the domain exists.

## 3. Give the PC access to the cluster (PowerShell)
The kubeconfig on `lark-k3s-01` is a cluster-admin credential: copy it only to the admin PC.
```powershell
ssh -t larkadmin@lark-k3s-01.local 'sudo install -m 600 -o larkadmin /etc/rancher/k3s/k3s.yaml /home/larkadmin/k3s.yaml'
scp larkadmin@lark-k3s-01.local:k3s.yaml $HOME\.kube\larkspur.yaml
ssh larkadmin@lark-k3s-01.local 'rm /home/larkadmin/k3s.yaml'
(Get-Content $HOME\.kube\larkspur.yaml) -replace '127.0.0.1', '192.168.1.199' -replace ': default$', ': larkspur-labs' | Set-Content $HOME\.kube\larkspur.yaml
$env:KUBECONFIG = "$HOME\.kube\larkspur.yaml"; kubectl get nodes
```
All three nodes must be `Ready`. Make the file your default kubeconfig (or set `KUBECONFIG` in your PowerShell profile). After step 4, when kube-vip runs, change the server to the shared address so the PC keeps working if lark-k3s-01 is down: `(Get-Content $HOME\.kube\larkspur.yaml) -replace '192.168.1.199', '192.168.1.50' | Set-Content $HOME\.kube\larkspur.yaml`.

## 4. Install Argo CD and hand over to Git
Follow `docs/runbooks/bootstrap-argocd.md`. After `kubectl apply -f platform/bootstrap/root-app.yaml`, Argo CD installs everything in `platform/apps/` from `main`.

**Expected at this point:** the SealedSecrets in Git cannot be decrypted, because the new Sealed Secrets controller has a new key. Alertmanager, Grafana, the database backups and the sync workers wait for their secrets (step 7), and the databases wait for step 8.

**If you have the offline key backup** ("Known limits"), restore it now instead of re-sealing everything in step 7 (the commands are from the Sealed Secrets README, for a Helm install):
```powershell
kubectl apply -f <path to the backup file>
kubectl delete pod -n kube-system -l app.kubernetes.io/name=sealed-secrets
```
The controller restarts with the old key next to its new one and decrypts the sealed files in Git. Delete the copy you applied from, then check that the pods that were waiting for their secrets (Alertmanager, Grafana, the database backups, the sync workers) start within a few minutes. Step 7 is then only needed for a secret sealed after the backup was made. Not yet tested on a rebuilt cluster.

## 5. Trust the new root CA and name the sites (PowerShell)
cert-manager creates a new Larkspur Labs Root CA on every new cluster. Trust it for your Windows user only:
```powershell
$b64 = kubectl get secret larkspur-root-ca -n cert-manager -o jsonpath='{.data.ca\.crt}'
[IO.File]::WriteAllBytes("$HOME\larkspur-root-ca.crt", [Convert]::FromBase64String($b64))
Import-Certificate -FilePath "$HOME\larkspur-root-ca.crt" -CertStoreLocation Cert:\CurrentUser\Root
```
Remove the previous cluster's "Larkspur Labs Root CA" in `certmgr.msc` (Trusted Root Certification Authorities), so only the current one is trusted.

Then send the site's names to Pi-hole with the NRPT rule in `docs/runbooks/dns.md`, "Point the admin PC at Pi-hole" (PowerShell as Administrator). No hosts-file entries are needed.

## 6. Azure
If the resource groups `rg-lark-edge-backup` and `rg-lark-edge-integration` still exist, keep them: they hold the backups, and nothing else is needed here. Otherwise **check the cost first** (ADR-0008 and ADR-0009: well under $1 a month together), then deploy each one with its script. Each needs a `main.local.bicepparam` (gitignored) with the budget alert email:
```powershell
./azure/backup/deploy.ps1
./azure/integration/deploy.ps1
```
Each script lints, validates against Azure Policy, shows a what-if and asks before deploying.

**The queue receiver** (Azure Functions, expected $0 a month, ADR-0014) lives in `rg-lark-edge-integration`. If `func-lark-rx-*` is missing there, follow `docs/runbooks/receiver.md`:
1. "Deploy or change the Azure resources": `./azure/receiver/deploy.ps1`.
2. "Deploy the code": `./azure/receiver/deploy.ps1 -Code` (the functions found must include `receive_dev` and `receive_prod`).
3. "Set up the poison check": the healthchecks.io check `larkspur-receiver-poison` (Period 1 hour, Grace 1 hour), then `./azure/receiver/deploy.ps1 -SetPingUrl`. The ping URL is read from the clipboard and never written to a file or Git.

## 7. Seal the secrets for the new cluster
Each script asks for its values and seals them with the new cluster's key. Commit the sealed files in one pull request, then merge it.
| Secret | How |
|---|---|
| Alertmanager email (Gmail app password) | `./platform/alertmanager/seal-config.ps1` (`docs/runbooks/alerts.md`, "Change the alert email settings") |
| Grafana admin password | `docs/runbooks/alerts.md`, "Change the Grafana admin password" |
| Database backup credentials | `./azure/backup/new-backup-credential.ps1 -Environment dev`, then `-Environment prod` |
| Sync credentials | `./azure/integration/new-sync-credential.ps1 -Environment dev`, then `-Environment prod` |
| Entra sign-in settings | A new client secret on each app registration (`docs/runbooks/entra.md`, "Rotate the client secret", step 1), then `./azure/entra/new-sign-in-secret.ps1 -Environment dev`, then `-Environment prod`. With a new tenant, first do "Switch sign-in on for an environment", steps 1-4 |

After Argo CD syncs, restart the sync workers (`kubectl rollout restart deployment/larkspur-track-sync -n larkspur-dev`, and the same for `larkspur-prod`) and the web pods (`kubectl rollout restart deployment/larkspur-track -n larkspur-dev`, and the same for `larkspur-prod`), which read the sign-in settings only when they start. Delete the old client secrets in Entra once sign-in works (step 13).

## 8. Databases: restore from Azure or start empty
A new database cannot archive into an Azure path that already holds WAL, so each environment's Cluster in `platform/config/databases/` needs a decision before it starts:
- **Restore (keep the data, normal case):** set `bootstrap.recovery` from the path the old cluster archived to, and give the new one the next free `serverName`, exactly as in `docs/runbooks/backups.md`, "Restore after losing the database", step 2. Check which paths exist with the "What is in Azure" commands in that runbook (list the container and look at the folder names). On 11-27-2026, dev archived to `larkspur-db-r1` and prod to `larkspur-db`.
- **Start empty:** keep `bootstrap.initdb`, and still set a new `serverName` for the archive.

Merge the change. After the databases are healthy, restart the web and sync pods (they read the new database password only at start), then take a base backup in each environment (`docs/runbooks/backups.md`, "Take a backup now").

## 9. Windows servers and the domain
Follow `docs/runbooks/active-directory.md`, "Rebuild from scratch", steps 1-12: firmware, Windows Server on lark-hv01, Hyper-V and the `LAN` switch, the VM drive V: on the NVMe SSD, lark-dc01 from `windows/lark-hv01/New-DcVm.ps1` (fixed-size disks under `V:\Hyper-V`, with a separate disk N: for the AD files), promotion to the forest `ad.larkspur.home.arpa` with the database, logs and SYSVOL on N:, DNS, the Pi-hole play again (`--limit lark-dns-01`, which must now pass), `LARKSPUR\jeff.admin`, the join, and IPv4 only. Every password goes into Bitwarden as it is created.

Then, in the same runbook:
- **Time:** lark-dc01 takes its time from the internet, plus the scheduled task `\Larkspur\Time re-sync after start` ("Time"). Without it the domain runs on lark-dc01's own clock.
- **Check:** `Test-ComputerSecureChannel` is `True` on lark-hv01, `nltest /dsgetdc` finds lark-dc01, and both names resolve to 192.168.1.52 from the admin PC.
- **Evaluation expiry:** note the date (`slmgr /dli`) and set a reminder a month before it.

## 10. lark-sync01 and Entra Connect
Follow `docs/runbooks/entra.md`, "Rebuild lark-sync01", steps 1-4: the VM, Windows Server with Desktop Experience, address 192.168.1.53, the join, IPv4 only, and Connect Sync with the settings in ADR-0013. Then "Check the sync" must show the cycle enabled, staging off and successful runs, and the AD groups and users in `OU=Larkspur Users` must appear in Entra ID. Users who belong to a Larkspur Track group can then sign in (`docs/runbooks/entra.md`, "Give someone access to Larkspur Track").

## 11. People
If the databases started empty, create the first admin of each environment (`docs/runbooks/user-administration.md`, "Create the first admin of an environment"). Restored databases keep their users.

## 12. Monitor the Windows servers
On lark-hv01, PowerShell as administrator, with `$domCred = Get-Credential 'LARKSPUR\jeff.admin'`, copy `windows/Install-WindowsExporter.ps1` there and run it for all three servers (`docs/runbooks/active-directory.md`, "Monitoring"):
```powershell
./Install-WindowsExporter.ps1 -Server lark-hv01, lark-dc01, lark-sync01 -Credential $domCred
```
It checks the MSI's SHA-256, installs windows_exporter 0.32.2 with each server's collectors and services, and admits port 9182 from the k3s nodes only. Prometheus already scrapes the three addresses (`platform/config/monitoring/windows-servers.yaml`); within a few minutes the Grafana dashboard **Windows servers** shows all three and any `WindowsServerDown` alert resolves. To prove the alert path, run `platform/drills/windows-exporter-drill.ps1` (about 6 minutes; a FIRING and a RESOLVED email).

## 13. Check the result
Run the site check from the admin PC (PowerShell 7, cluster kubeconfig, `az login`). It only reads; it changes nothing:
```powershell
./platform/checks/site-check.ps1
```
It prints a PASS, WARN or FAIL line per check and ends with `RESULT: PASS` when nothing failed (exit code 1 otherwise). Use `-SkipAzure` when not signed in to Azure. On 12-02-2026 it passed all 26 checks on the running site.

| Area | What it checks |
|---|---|
| nodes | 3 nodes, all `Ready` |
| argocd | Every application `Synced` and `Healthy` |
| certs | Every certificate `Ready` |
| sites | track, track-dev and Grafana answer HTTP 200 over HTTPS the PC trusts (so the root CA from step 5 is trusted) |
| dns | Pi-hole answers track (.50), lark-hv01 (.51) and lark-dc01 through the domain (.52) |
| databases | Both environments have all instances ready and a completed backup less than 26 hours old |
| alerts | Nothing firing apart from Watchdog (a critical alert fails, a warning warns) |
| windows | All 3 servers answer Prometheus, their watched services run, and lark-dc01 takes its time from the internet |
| azure | The receiver is running, both poison queues are empty, the main queues are not backed up |

The script cannot check these; do them by hand once:

| Check | Expected |
|---|---|
| The release | Larkspur Track shows the release in the footer of both sites |
| Alert email | The test alert in `docs/runbooks/alerts.md`, "Change the alert email settings", step 5, arrives as a FIRING email |
| Backups | `./platform/drills/restore-drill.ps1 -Environment dev` prints `RESULT: PASS` |
| Sync | The sync worker logs `sync worker started`; `LarkspurSyncBacklog` is not firing |
| Sign-in | `docs/runbooks/entra.md`, "Switch sign-in on for an environment", step 7, in each environment |
| Poison check | healthchecks.io shows a ping from `larkspur-receiver-poison` after the next minute 7 |
| Domain controller | `dcdiag /q` on lark-dc01 shows only the expected events (`docs/runbooks/active-directory.md`, "Windows Update") |

## Known limits
- **The Sealed Secrets key is backed up by hand, offline.** On 12-10-2026 the cluster's one key (created 11-24-2026) was exported with `kubectl get secret -n kube-system -l sealedsecrets.bitnami.com/sealed-secrets-key -o yaml` to a file that is kept offline and never committed: it can decrypt every sealed file, so it's as sensitive as all the secrets together. The controller makes a new key every 30 days and keeps the old ones, so a secret sealed after the next new key is not covered until the export is run again. The restore (step 4) has not been tested on a rebuilt cluster.
- Each database has a copy on two nodes, and etcd needs two of the three servers. Losing two nodes stops the API, and can lose both copies of a database; then the databases come back only from Azure (step 8).
- All nodes run from SD cards; see ADR-0010 for what that costs during a node loss.
- Each new cluster has a new root CA, so every PC must trust it again (step 5).
- lark-hv01 is a single Windows host: losing it stops the domain and Connect Sync until steps 9-10 are done again. Accounts already in Entra ID keep signing in to Larkspur Track (password hash sync), but changes made in AD (new users, group changes, offboarding) stop reaching Entra; password sign-in stays available (ADR-0013).
