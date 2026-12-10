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
2. **Install lark-hv01** from the Windows Server 2025 evaluation ISO (Microsoft Evaluation Center; the build used was `26100.32230…SERVER_EVAL_x64FRE_en-us.iso`, SHA-256 `7b052573ba7894c9924e3e87ba732ccd354d18cb75a883efa9b900ea125bfd51`). Choose a Desktop Experience edition and install it on the SanDisk SATA SSD (disk 0, C:). The NVMe SSD (disk 1) is kept for the VMs (step 5); until 12-04-2026 it held an older Windows installation, which was erased then.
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
5. **Virtual switch** (the network drops for a few seconds; the address moves to `vEthernet (LAN)`), and **the VM drive** V: "VMs" on the NVMe SSD, so the VM disk files are off the host's system drive (check `Get-Disk` first: disk 1 must be the Toshiba NVMe; this erases it):
   ```powershell
   New-VMSwitch -Name 'LAN' -NetAdapterName (Get-NetAdapter -Physical | Where-Object Status -eq 'Up').Name -AllowManagementOS $true
   Clear-Disk -Number 1 -RemoveData -RemoveOEM -Confirm:$false
   Initialize-Disk -Number 1 -PartitionStyle GPT
   New-Partition -DiskNumber 1 -UseMaximumSize -DriveLetter V | Format-Volume -FileSystem NTFS -NewFileSystemLabel 'VMs' -Confirm:$false
   New-Item -ItemType Directory 'V:\Hyper-V\Virtual Hard Disks' -Force
   Set-VMHost -VirtualMachinePath 'V:\Hyper-V' -VirtualHardDiskPath 'V:\Hyper-V\Virtual Hard Disks'
   ```
6. **Copy the ISO and `windows/lark-hv01/New-DcVm.ps1`** to `C:\ISO` and `C:\Scripts` (SMB rule above), then `C:\Scripts\New-DcVm.ps1 -IsoPath <iso>` (creates the VM under `V:\Hyper-V` with a 60 GB system disk and a 10 GB disk for the AD files, both fixed size), `Start-VM lark-dc01; vmconnect localhost lark-dc01`, press a key to boot from the DVD and install **Standard Evaluation without Desktop Experience** (Server Core).
7. **lark-dc01's network and name** (PowerShell Direct as the local `Administrator`): static 192.168.1.52/24, gateway 192.168.1.254, DNS 192.168.1.202 and 192.168.1.254 for now, Private, ping rule, time zone Eastern, `Rename-Computer lark-dc01`, restart. If `Set-NetConnectionProfile` says the network is "Identifying...", wait and run it again. Then format the AD disk as N: "NTDS" inside the VM: `Get-Disk | Where-Object PartitionStyle -eq 'RAW' | Initialize-Disk -PartitionStyle GPT -PassThru | New-Partition -UseMaximumSize -DriveLetter N | Format-Volume -FileSystem NTFS -NewFileSystemLabel 'NTDS' -Confirm:$false`.
8. **Promote** (needs the DSRM password in `$dsrm`) with the database, logs and SYSVOL on N:; restart afterwards. (The original build put them on C:; the database and logs were moved to N: on 12-04-2026 and SYSVOL stayed on C:, see "Storage". Choosing the paths at promotion is how Microsoft supports placing SYSVOL; this rebuild variant has not been run.) The first start takes 5-10 minutes ("Applying computer settings"):
   ```powershell
   Invoke-Command -VMName lark-dc01 -Credential $dcCred -ArgumentList $dsrm.Password -ScriptBlock { param($safeMode)
     Install-WindowsFeature AD-Domain-Services -IncludeManagementTools
     Test-ADDSForestInstallation -DomainName 'ad.larkspur.home.arpa' -DomainNetbiosName 'LARKSPUR' -InstallDns -SafeModeAdministratorPassword $safeMode
     Install-ADDSForest -DomainName 'ad.larkspur.home.arpa' -DomainNetbiosName 'LARKSPUR' -InstallDns -SafeModeAdministratorPassword $safeMode `
       -DatabasePath 'N:\NTDS' -LogPath 'N:\NTDS' -SysvolPath 'N:\SYSVOL' -NoRebootOnCompletion -Force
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

## Time
lark-dc01 holds the PDC emulator role, so it is the domain's time authority: lark-hv01 and lark-sync01 take their time from it, and Kerberos sign-in fails if clocks drift more than 5 minutes apart. Its Hyper-V time synchronization is off (Microsoft's guidance for a virtual domain controller), so it needs an outside source. Until 12-01-2026 it had none ("Local CMOS Clock", 11.7 s off, Time-Service event 12); since then (Microsoft's documented setup for the PDC emulator):
```powershell
# On lark-dc01 (PowerShell Direct from lark-hv01)
w32tm /config "/manualpeerlist:time.windows.com,0x8 time.nist.gov,0x8" /syncfromflags:manual /reliable:yes /update
Restart-Service w32time; w32tm /resync /rediscover
```
**After a restart** the time service starts before lark-dc01's DNS answers, cannot look up its outside servers (Time-Service event 134, "No such host is known"), and waits 15 minutes, doubling, before retrying; meanwhile, as the reliable source, it serves its own clock to the domain (seen 12-01-2026: 2.7 s and 3.8 s off after two restarts). A scheduled task on lark-dc01, `\Larkspur\Time re-sync after start`, runs `w32tm /resync /rediscover` as SYSTEM 3 minutes after each start:
```powershell
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\w32tm.exe" -Argument '/resync /rediscover'
$trigger = New-ScheduledTaskTrigger -AtStartup; $trigger.Delay = 'PT3M'
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskPath '\Larkspur\' -TaskName 'Time re-sync after start' -Action $action -Trigger $trigger -Principal $principal -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5)) -Force
```
Tested 12-01-2026 with a restart: booted 11:06:37, the task ran at 11:09:42 (result 0) and the time service synced to time.nist.gov the same second (event 35); 4 minutes later lark-dc01 was 0.3 s from time.windows.com. Remove with `Unregister-ScheduledTask -TaskPath '\Larkspur\' -TaskName 'Time re-sync after start' -Confirm:$false`.

Check: `w32tm /query /source` on lark-dc01 shows `time.nist.gov,0x8` or `time.windows.com,0x8`; on the members it shows `lark-dc01.ad.larkspur.home.arpa`; `w32tm /stripchart /computer:time.windows.com /samples:3 /dataonly` shows the offset (measured after the change: lark-dc01 0.8 s, lark-hv01 0.6 s, both closing; lark-sync01 closing from 11.7 s). Undo: `w32tm /config /syncfromflags:domhier /reliable:no /update` and restart the service. Needs outbound UDP 123.

## Windows Update
Microsoft's update API does not install from a remote PowerShell session, so updates are run on each server: Settings → Windows Update on lark-hv01 and lark-sync01, `sconfig` option 6 (all quality updates) in lark-dc01's console (`vmconnect localhost lark-dc01`). Order: lark-sync01 (a restart only pauses the sync), then lark-dc01 (domain sign-ins and AD names stop for a few minutes), then lark-hv01 (its restart shuts down and restarts both VMs, which start 30 s after the host). Afterwards, from lark-hv01, compare each server's build (`CurrentBuild.UBR` under `HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion`) and run `dcdiag /q` on lark-dc01. On 12-01-2026 lark-dc01 was still on the installation media's build (26100.32230, January 2026) and was brought to 26100.33822 (KB5131079) like the other two.

Expected `dcdiag /q` noise on this domain controller (checked 12-01-2026):
| Event | Meaning |
|---|---|
| KDC 7, blank account name, lookup type 0x108 | Known Windows Server 2025 issue; Microsoft says it can be ignored when the account name is blank |
| KDC 19 and 29 (no certificate for smart card / PKINIT logon) | The domain has no certificate authority; something tried certificate sign-in (seen when lark-sync01 restarted); password Kerberos is unaffected |
| WinRM 10149 / 10154 at start-up (`WSMAN/` SPNs) | Remoting uses the `HTTP/` class, which maps to the computer's `HOST/` SPN |
| disk 32 (write cache) | Logged for the virtual disk at each start; see "Storage" |
| Directory Service 1539 (could not disable the disk write cache, `n:`) | Logged at every AD DS start since promotion (10 of 10 by 12-04-2026, naming `c:` before the move); a Hyper-V virtual disk does not let AD switch its cache off. The power-loss protection Microsoft asks of the host's disks is a known limit ("Storage") |
| Directory Service 3050 and 3053 (per-attribute authorization on LDAP add and implicit owner rights on `nTSecurityDescriptor` are enforced) | Expected since 12-10-2026, when the two LDAP protections were switched from warn-only to enforced ("LDAP protections" below). Before that, every AD DS start since 11-28-2026 logged the warn-only versions, 3051 and 3054. 3044, 3045 or 3046 would mean an operation was blocked, which is a real problem |
| DNS-Client 1014 at start-up | lark-dc01 asks its own DNS server before that server has started |
| TPM-WMI 1040 (attestation) | About the VM's virtual TPM; nothing here uses device health attestation; cause not investigated |

A real problem shows as anything else, or as one of these recurring outside a start-up.

## LDAP protections
In 2021 Microsoft added two protections for LDAP add and modify operations (KB5008383, https://go.microsoft.com/fwlink/?linkid=2174032): checking per-attribute permissions when an object is created, and not giving the creator implicit owner rights over the new object's security descriptor. A forest starts with both in audit mode, which only logs what would have been blocked. Characters 28 and 29 of the forest's `dSHeuristics` attribute (on `CN=Directory Service,CN=Windows NT,CN=Services` in the configuration partition) control them: 0 audit, 1 enforce, 2 off. If the string is at least 10 characters long, character 10 must be `1`, and if it is at least 20, character 20 must be `2`.

| When | What |
|---|---|
| 12-10-2026 04:10 PM, before | `dSHeuristics` not set (audit). Since 11-28-2026 the Directory Service log had 14 of each warning (3051, 3054), one per AD DS start, and 0 operations that would have been blocked (3047-3049, 3056) |
| 12-10-2026 04:56 PM, change | Set to `00000000010000000002000000011` (characters 10 = 1, 20 = 2, 28 = 1, 29 = 1) and read back. lark-dc01 logged 3050 and 3053 (enforced) the same second; no restart was needed |
| Right after | The toolkit's AD live tests (create and delete an OU, users and groups, add members) passed 17 of 17; a Connect Sync delta cycle at 05:23 PM read and exported with no errors; 0 blocked operations (3044-3046) |

Check for blocked operations after any change to accounts, groups or Connect Sync, on lark-dc01:
```powershell
Get-WinEvent -FilterHashtable @{ LogName = 'Directory Service'; Id = 3044, 3045, 3046 } -ErrorAction SilentlyContinue
```
Nothing returned means nothing was blocked. Undo (back to audit mode), from the admin PC with the AD module:
```powershell
$cred = Get-Credential LARKSPUR\jeff.admin
$dn = "CN=Directory Service,CN=Windows NT,CN=Services,$((Get-ADRootDSE -Server lark-dc01.ad.larkspur.home.arpa -Credential $cred).configurationNamingContext)"
Set-ADObject -Identity $dn -Clear dSHeuristics -Server lark-dc01.ad.larkspur.home.arpa -Credential $cred
```

## Storage
Microsoft's guidance for a domain controller on Hyper-V (*Virtualizing domain controllers with Hyper-V*): fixed-size virtual disks; the AD database, logs and SYSVOL on their own virtual SCSI disk; the disk files on a drive other than the host's system drive, preferably another physical drive; and host disks protected against power loss (server-class disks, a battery-backed controller, a UPS, or write caching off).

| Where | What (12-04-2026) |
|---|---|
| lark-hv01 C: (SanDisk SATA SSD, 238 GB) | Windows only; 199.9 GB free after the VMs moved off it (98.0 GB before) |
| lark-hv01 V: "VMs" (Toshiba NVMe, 477 GB) | `V:\Hyper-V\lark-dc01` and `V:\Hyper-V\lark-sync01`, configuration and disks; Hyper-V's defaults for new VMs and disks |
| lark-dc01 | `lark-dc01-fixed.vhdx` 60 GB fixed (SCSI 0:0, Windows and SYSVOL); `lark-dc01-ntds.vhdx` 10 GB fixed (SCSI 0:2, N: "NTDS": `N:\NTDS\ntds.dit` and the logs) |
| lark-sync01 | `lark-sync01-fixed.vhdx` 80 GB fixed (SCSI 0:0) |

**Gaps, by decision:** SYSVOL stays on lark-dc01's C:. It is replicated by DFSR, and Microsoft documents moving a DFSR SYSVOL only by demoting and re-promoting the domain controller, which a single-DC domain cannot do; a hand move (registry, junctions, DFSR settings in AD) has no Microsoft procedure. A rebuild puts it on N: at promotion (step 8). The host's SSDs are consumer drives without a UPS, so the power-loss criterion is not met.

**How it was done (12-02 to 12-04-2026)**, each reusable:
- **Fixed-size disk for a running VM:** `Stop-VM`, `Convert-VHD -Path <dynamic> -DestinationPath <fixed> -VHDType Fixed`, `Set-VMHardDiskDrive` (same controller and location) to the new file, `Start-VM`, wait for the heartbeat, delete the old file. lark-dc01 (60 GB, on C:): Convert-VHD 407 s, 425 s offline (see "Planned downtime"). lark-sync01 (80 GB, on V:): Convert-VHD 232 s, 252 s offline; Connect Sync waited for no running cycle first, and its delta sync succeeded afterwards.
- **Moving a VM's files while it runs (storage migration):** `Move-VMStorage -VMName <vm> -DestinationStoragePath V:\Hyper-V\<vm>`; Hyper-V switches over and deletes the source files (only empty folders remained). lark-dc01: 60 GB in 160 s, LDAP answered all 32 checks made every 5 s during the move, no generation-ID events (2170/2181) afterwards, `dcdiag /q` clean, secure channels `True`. lark-sync01: 42 GB in 109 s.
- **AD database and logs onto their own disk:** add a fixed VHDX to the running VM's SCSI controller (`Add-VMHardDiskDrive`), format it N: inside, create `N:\NTDS` with `C:\Windows\NTDS`'s permissions, `Stop-Service NTDS -Force` (Kdc, IsmServ, DNS and DFSR stop with it), `ntdsutil "activate instance ntds" files "move db to N:\NTDS" "move logs to N:\NTDS" integrity quit quit`, start NTDS and the services it stopped. Stopping AD DS instead of restarting into DSRM is supported (Microsoft's offline-defragmentation procedure). Measured: AD DS down 38 s; integrity check successful; ntdsutil moved the files (C:\Windows\NTDS was left empty) and updated the registry; a copy taken while stopped was kept until the checks passed, then deleted. Expected side effect: Netlogon 5775 (seven "dynamic deletion of the DNS record ... failed") at the second AD DS stopped, because DNS stopped with it; the SRV records stayed and were checked. To sign in at the console while AD DS is stopped, use `.\Administrator` with the DSRM password.
- **Afterwards:** the site check passed 26 of 26 (`platform/checks/site-check.ps1`).

## Monitoring
All three servers run the Prometheus windows_exporter (version 0.32.2, service `windows_exporter`, port 9182), scraped by the cluster's Prometheus. Dashboard: Grafana (https://grafana.larkspur.home.arpa) → **Windows servers** (`platform/config/monitoring/windows-dashboard.yaml`). Alerts and what to do: `docs/runbooks/alerts.md#windows-servers`.

| Server | Collectors beyond the defaults | Services reported |
|---|---|---|
| lark-hv01 | `time`, `hyperv` | vmms, W32Time, windows_exporter |
| lark-dc01 | `time`, `ad`, `dns` | NTDS, DNS, Kdc, Netlogon, W32Time, windows_exporter |
| lark-sync01 | `time` | ADSync, W32Time, windows_exporter |

Only the listed services are reported (`--collector.service.include`): all services together were over 3,000 series per server. The firewall rule `Larkspur-windows-exporter-9182` admits TCP 9182 on the Domain profile from 192.168.1.199, .200 and .201 only; the installer's own firewall exception is not used.

**Install, reinstall or update** (on lark-hv01, PowerShell as administrator, with the script copied to the server):
```powershell
$domCred = Get-Credential 'LARKSPUR\jeff.admin'
./Install-WindowsExporter.ps1 -Server lark-hv01, lark-dc01, lark-sync01 -Credential $domCred
```
`windows/Install-WindowsExporter.ps1` checks the MSI's SHA-256 on lark-hv01 and again inside each VM, removes any installed version, installs with the settings above, creates the firewall rule, and prints each server's service, command line and metrics summary. To update, pass the new `-Version` and its `-Sha256` (from the release's `sha256sums.txt`), then change the defaults in the script. The MSI's Authenticode check reports `UnknownError` on these servers (cause not investigated), so the release's SHA-256 is what proves the file.

**Remove:** `./Install-WindowsExporter.ps1 -Server lark-sync01 -Credential $domCred -Uninstall` (also removes the firewall rule).

## Planned downtime of lark-dc01
Used on 12-02-2026 to convert the disk (lark-dc01 off for 425 s). While it is off, new sign-ins on lark-hv01 and lark-sync01 use cached credentials, `ad.larkspur.home.arpa` names do not resolve, and an Entra Connect cycle may log an error. Larkspur Track and both sites are not affected (their sign-in goes to Entra in the cloud).

1. **Silence the alerts** in Alertmanager (port-forward and **New Silence**: `docs/runbooks/alerts.md#silence-an-alert-during-planned-work`), for the expected time plus 15 minutes, with two silences: `alertname=~"Windows.+"` and `host="lark-dc01"`; `alertname="TargetDown"` and `job="windows"`. Without them, `WindowsServerDown` (critical) emails after 3 minutes. Creating silences through `kubectl create --raw` against the Alertmanager API failed (`UnsupportedMediaType`); use the page.
2. **Shut down cleanly** on lark-hv01: `Stop-VM lark-dc01` (never `-TurnOff`, never a checkpoint).
3. Do the work, then `Start-VM lark-dc01` and wait for the heartbeat: `(Get-VMIntegrationService -VMName lark-dc01 -Name Heartbeat).PrimaryStatusDescription` is `OK`.
4. **Check, about 4 minutes after the start** (after the time re-sync task): the services NTDS, DNS, Kdc, Netlogon, W32Time and windows_exporter running; the task `\Larkspur\Time re-sync after start` result 0 and `w32tm /query /source` an internet server; `dcdiag /q` showing only the known noise above; `Resolve-DnsName ad.larkspur.home.arpa -Server 127.0.0.1` answering 192.168.1.52.
5. **Check the members' secure channels:** `Test-ComputerSecureChannel` on lark-hv01, and in lark-sync01 over PowerShell Direct. On 12-02 lark-hv01's had dropped during the downtime and did not come back by itself (`nltest /sc_query:ad.larkspur.home.arpa` showed `ERROR_NO_LOGON_SERVERS` while DNS, DC discovery and time all worked); lark-sync01's had. If it is `False`, rebuild it (it does not change the computer account): `nltest /sc_reset:ad.larkspur.home.arpa`, then `Test-ComputerSecureChannel` must be `True`. Only if that fails, `Test-ComputerSecureChannel -Repair -Credential $domCred` (it resets the computer account password).
6. Expire the silences early in Alertmanager once the Windows servers dashboard shows lark-dc01 up.

## Evaluation expiry
lark-hv01's evaluation ends on **05-27-2027**; lark-dc01 was installed the same day. Check with `slmgr /dli` (as administrator). After expiry Windows shuts down every hour, so rebuild before then (steps above) or extend with `slmgr /rearm` (Microsoft Q&A says up to six times; not confirmed in Microsoft's documentation). A reminder is set for 04-26-2027.
