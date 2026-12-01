# Runbook: Active Directory (lark-hv01 and lark-dc01)

How the domain `ad.larkspur.home.arpa` is built, checked and repaired. Design: ADR-0012.

| Machine | Role | Address | Operating system |
|---|---|---|---|
| `lark-hv01` | Hyper-V host (Dell 3620), domain member | 192.168.1.51 | Windows Server 2025 Standard Evaluation, Desktop Experience |
| `lark-dc01` | Domain controller and DNS for `ad.larkspur.home.arpa` (NetBIOS `LARKSPUR`) | 192.168.1.52 | Windows Server 2025 Standard Evaluation, Server Core (VM on lark-hv01) |

Passwords (all in the password manager): lark-hv01 local Administrator, lark-dc01 local Administrator (became `LARKSPUR\Administrator`, break-glass only), lark-dc01 DSRM, `LARKSPUR\jeff.admin` (daily administration).

## Working on the servers
- **From the admin PC:** Remote Desktop to lark-hv01 (`mstsc /v:192.168.1.51`, as `LARKSPUR\jeff.admin`). Copy and paste work in Remote Desktop; the Dell's own console and the VM console do not paste (the VM console's **Clipboard → Type clipboard text** types it instead).
- **Into lark-dc01:** PowerShell Direct from lark-hv01, which needs no network: `Invoke-Command -VMName lark-dc01 -Credential $domCred -ScriptBlock { ... }`.
- **Passwords at a prompt:** the graphical `Get-Credential` box never opened on lark-hv01 (cause not found), so console prompting is turned on there; `Get-Credential` then asks in the window and a right-click pastes. Enter the password on its own line first, then run the block that uses it:
  ```powershell
  # once per machine (already set on lark-hv01); takes effect in new PowerShell windows
  Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\PowerShell\1\ShellIds' -Name ConsolePrompting -Value 'True'
  $domCred = Get-Credential -UserName 'LARKSPUR\Administrator' -Message 'LARKSPUR\Administrator'
  ```
- **Copying files to lark-hv01** (an ISO, a script): its `C$` share, allowed from the admin PC only (firewall rule "Larkspur: SMB from the admin PC", TCP 445 from 192.168.1.171).

## Rebuild from scratch
About two hours. Order matters: the DNS steps assume the earlier ones.

1. **Firmware (F2):** Virtualization and VT for Direct I/O on, TPM 2.0 on and activated, Secure Boot on, UEFI boot.
2. **Install lark-hv01** from the Windows Server 2025 evaluation ISO (Microsoft Evaluation Center; the build used was `26100.32230…SERVER_EVAL_x64FRE_en-us.iso`, SHA-256 `7b052573ba7894c9924e3e87ba732ccd354d18cb75a883efa9b900ea125bfd51`). Choose a Desktop Experience edition, install to the NVMe disk.
3. **sconfig on the console:** network → static 192.168.1.51/24, gateway 192.168.1.254, DNS 192.168.1.202 then 192.168.1.254; Remote Desktop on (Network Level Authentication only); time zone Eastern; computer name `lark-hv01`; restart.
4. **Over Remote Desktop, PowerShell as administrator:** network type Private, ping from the LAN, Hyper-V, and the site-name rule (the gateway's IPv6 DNS answers "does not exist" for site names, as on the admin PC, ADR-0011):
   ```powershell
   $nic = @(Get-NetAdapter -Physical | Where-Object Status -eq 'Up')[0]
   Set-NetConnectionProfile -InterfaceIndex $nic.ifIndex -NetworkCategory Private
   New-NetFirewallRule -DisplayName 'Larkspur: ping from the LAN' -Protocol ICMPv4 -IcmpType 8 -RemoteAddress 192.168.1.0/24 -Action Allow
   Add-DnsClientNrptRule -Namespace '.larkspur.home.arpa' -NameServers 192.168.1.202
   Install-WindowsFeature Hyper-V -IncludeManagementTools
   Restart-Computer
   ```
5. **Virtual switch** (the network drops for a few seconds; the address moves to `vEthernet (LAN)`):
   ```powershell
   New-VMSwitch -Name 'LAN' -NetAdapterName (Get-NetAdapter -Physical | Where-Object Status -eq 'Up').Name -AllowManagementOS $true
   ```
6. **Copy the ISO and `windows/lark-hv01/New-DcVm.ps1`** to `C:\ISO` and `C:\Scripts` (SMB rule above), then `C:\Scripts\New-DcVm.ps1 -IsoPath <iso>`, `Start-VM lark-dc01; vmconnect localhost lark-dc01`, press a key to boot from the DVD and install **Standard Evaluation without Desktop Experience** (Server Core).
7. **lark-dc01's network and name** (PowerShell Direct as the local `Administrator`): static 192.168.1.52/24, gateway 192.168.1.254, DNS 192.168.1.202 and 192.168.1.254 for now, Private, ping rule, time zone Eastern, `Rename-Computer lark-dc01`, restart. If `Set-NetConnectionProfile` says the network is "Identifying...", wait and run it again.
8. **Promote** (needs the DSRM password in `$dsrm`); restart afterwards. The first start takes 5-10 minutes ("Applying computer settings"):
   ```powershell
   Invoke-Command -VMName lark-dc01 -Credential $dcCred -ArgumentList $dsrm.Password -ScriptBlock { param($safeMode)
     Install-WindowsFeature AD-Domain-Services -IncludeManagementTools
     Test-ADDSForestInstallation -DomainName 'ad.larkspur.home.arpa' -DomainNetbiosName 'LARKSPUR' -InstallDns -SafeModeAdministratorPassword $safeMode
     Install-ADDSForest -DomainName 'ad.larkspur.home.arpa' -DomainNetbiosName 'LARKSPUR' -InstallDns -SafeModeAdministratorPassword $safeMode -NoRebootOnCompletion -Force
     shutdown.exe /r /t 5 }
   ```
9. **After promotion** (now as `LARKSPUR\Administrator`): forwarder to Pi-hole, the domain controller's DNS on itself, and **register its own host record**, which is missing if it was promoted while its DNS pointed at Pi-hole:
   ```powershell
   Invoke-Command -VMName lark-dc01 -Credential $domCred -ScriptBlock {
     Set-DnsServerForwarder -IPAddress 192.168.1.202 -UseRootHint $true
     Set-DnsClientServerAddress -InterfaceIndex (Get-NetAdapter | Where-Object Status -eq 'Up').ifIndex -ServerAddresses 192.168.1.52, 127.0.0.1
     Register-DnsClient
     Get-DnsServerResourceRecord -ZoneName 'ad.larkspur.home.arpa' -Name 'lark-dc01' }
   ```
10. **Pi-hole:** `ansible-playbook playbooks/site.yml -K --limit lark-dns-01` (WSL, from `ansible/`). It forwards the domain and fails unless `lark-dc01.ad.larkspur.home.arpa` resolves to 192.168.1.52.
11. **Accounts and join:** create `jeff.admin` in Domain Admins (`New-ADUser` with `-AccountPassword`, then `Add-ADGroupMember 'Domain Admins'`), then on lark-hv01 `Add-Computer -DomainName 'ad.larkspur.home.arpa' -Credential (LARKSPUR\jeff.admin)` and restart.
12. **IPv4 only:** stop the servers taking public IPv6 addresses from the AT&T gateway (see "IPv6" below): on lark-hv01 `Set-NetIPInterface -InterfaceAlias 'vEthernet (LAN)' -AddressFamily IPv6 -RouterDiscovery Disabled -Dhcp Disabled`, and the same on lark-dc01's `Ethernet` adapter through PowerShell Direct; then `ipconfig /registerdns` on each.

## Check
On lark-hv01, signed in as `LARKSPUR\jeff.admin`:
```powershell
whoami; (Get-CimInstance Win32_ComputerSystem).Domain; Test-ComputerSecureChannel
nltest /dsgetdc:ad.larkspur.home.arpa
```
From the admin PC (through NRPT and Pi-hole): `Resolve-DnsName lark-dc01.ad.larkspur.home.arpa` and `Resolve-DnsName _ldap._tcp.dc._msdcs.ad.larkspur.home.arpa -Type SRV`. Expected on 11-28-2026: `larkspur\jeff.admin`, `ad.larkspur.home.arpa`, `True`, `DC: \\lark-dc01.ad.larkspur.home.arpa`; both names resolve to 192.168.1.52.

## Troubleshooting
| Symptom | Cause (confirmed 11-28-2026 unless noted) | Fix |
|---|---|---|
| `Get-Credential` returns nothing, no box appears | The credential box does not open on lark-hv01 (why is not known) | Console prompting (above), password on its own line |
| PowerShell Direct: "The credential is invalid" | Wrong password typed; after promotion only the domain form works (`LARKSPUR\Administrator`, not plain `Administrator`) | Re-enter with the domain form; test with `Invoke-Command ... { whoami }` |
| Lookups from the PC with `Resolve-DnsName -Server 192.168.1.52` say "does not exist" | The PC's NRPT rule sends every `.larkspur.home.arpa` name to Pi-hole, even with `-Server` | Test the domain controller with `nslookup <name> 192.168.1.52`, which ignores NRPT |
| `lark-dc01.ad.larkspur.home.arpa` does not exist, but the domain and SRV records do | The domain controller never registered its host record (it was promoted while its DNS pointed at Pi-hole) | `Register-DnsClient` on lark-dc01 (step 9) |
| A record now exists on lark-dc01 but Pi-hole still says "does not exist" | Pi-hole cached the earlier "not found" answer for the zone's negative-cache time (3600 s; `dig` showed NXDOMAIN with 3155 s left) | Wait up to an hour, or `sudo systemctl restart pihole-FTL` on lark-dns-01 |
| Domain lookups and sign-in fail for several minutes after the domain controller restarts | Active Directory is still starting; DNS logs event 4013 until it is ready | Wait; check `Get-WinEvent -LogName 'DNS Server' -MaxEvents 5` |

## IPv6
The site is IPv4 only (fixed addresses, names in Pi-hole). The AT&T gateway hands out public IPv6 addresses (router advertisements, and DHCPv6), and lark-dc01 and lark-sync01 had published theirs in AD DNS. On 12-01-2026 automatic IPv6 addresses were turned off on all three Windows servers; IPv6 itself stays enabled with link-local addresses only (Microsoft advises against disabling IPv6 on Windows):
```powershell
# lark-hv01 (local); lark-dc01 and lark-sync01 through PowerShell Direct, adapter 'Ethernet'
Set-NetIPInterface -InterfaceAlias 'vEthernet (LAN)' -AddressFamily IPv6 -RouterDiscovery Disabled -Dhcp Disabled
Get-NetIPAddress -InterfaceAlias 'vEthernet (LAN)' -AddressFamily IPv6 | Where-Object { $_.PrefixOrigin -in 'RouterAdvertisement', 'Dhcp' } | Remove-NetIPAddress -Confirm:$false
ipconfig /registerdns   # on lark-dc01 also: nltest /dsregdns
```
Re-registering removed the old `AAAA` records within 30 seconds (none were left to delete by hand). Verified afterwards: each server's name, the domain and the domain controller's SRV record answer IPv4 only; `nltest /dsgetdc` finds lark-dc01 at 192.168.1.52; DNS, Kerberos, LDAP and SMB answer; lark-hv01's secure channel is `True` and it reaches the internet. To undo on one server: the same `Set-NetIPInterface` with `-RouterDiscovery Enabled` (and `-Dhcp Enabled` on lark-hv01).

## Evaluation expiry
lark-hv01's evaluation ends on **05-27-2027**; lark-dc01 was installed the same day. Check with `slmgr /dli` (as administrator). After expiry Windows shuts down every hour, so rebuild before then (steps above) or extend with `slmgr /rearm` (Microsoft Q&A says up to six times; not confirmed in Microsoft's documentation). A reminder is set for 04-26-2027.
