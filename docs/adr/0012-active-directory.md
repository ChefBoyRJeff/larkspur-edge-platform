# ADR-0012: Active Directory on a Hyper-V host (lark-hv01)

- **Status:** Accepted
- **Date:** 11-28-2026

## Context
Phase 2 adds the corporate-IT side of the site: a Windows server, an Active Directory domain for sign-in and management, and later Entra Connect and single sign-on (Module 3). The hardware is a Dell Precision 3620 (Xeon E3-1240 v6, 32 GB ECC, a 256 GB SATA SSD and a 512 GB NVMe SSD). Nothing may cost money without approval, and free options come first.

## Decision
- **Host:** `lark-hv01`, Windows Server 2025 **evaluation** (Desktop Experience) with the Hyper-V role, at 192.168.1.51 (outside the gateway's DHCP range, .64-.253). One external virtual switch, `LAN`, on the onboard Intel I219-LM port, so VMs sit on the site network like the Pis.
- **Domain controller:** VM `lark-dc01`, Windows Server 2025 evaluation (Server Core), 192.168.1.52. Generation 2, 2 vCPU, 4 GB fixed memory, 60 GB disk (dynamically expanding at first, converted to fixed size on 12-02-2026 as Microsoft recommends for domain controllers) and, since 12-04-2026, a separate 10 GB fixed disk holding the AD database and logs (SYSVOL stays on the system disk; see the runbook's "Storage"), Secure Boot and a virtual TPM, automatic checkpoints off (rolling a domain controller back can damage the directory), host time sync off (the domain controller is the domain's time source). Created by `windows/lark-hv01/New-DcVm.ps1`.
- **Domain:** forest and domain `ad.larkspur.home.arpa`, NetBIOS name `LARKSPUR`, DNS installed on the domain controller. A subdomain of the site's existing name: `home.arpa` is reserved for home networks (RFC 8375), so it can never clash with a public domain.
- **DNS both ways:** Pi-hole forwards `ad.larkspur.home.arpa` to lark-dc01 (one dnsmasq line in the Ansible role, #103); lark-dc01 forwards every other name to Pi-hole, with root hints as a fallback. The domain controller's own DNS client points at itself (192.168.1.52, then 127.0.0.1).
- **Accounts:** daily administration as `LARKSPUR\jeff.admin` (Domain Admins). The built-in `Administrator` is kept as a break-glass account; the Directory Services Restore Mode (DSRM) password is separate. All three live in the password manager.
- **lark-hv01 is joined to the domain.** Domain Admins are local administrators on it.
- **Storage (12-04-2026):** Windows on the SATA SSD (C:); every VM file on the NVMe SSD (V: "VMs"), so VM disks are off the host's system drive. VMs were moved there with storage migration while running.

## Alternatives considered
- **Windows 10/11 Pro as the host:** includes Hyper-V at no cost, but the Dell had no OS and no Pro licence.
- **A paid Windows Server licence:** no expiry, but a cost; not needed to learn and run the module.
- **The domain controller directly on the Dell (no Hyper-V):** simpler, but the Dell could then host nothing else, and a domain controller is easier to rebuild as a VM.
- **Datacenter edition:** chosen in setup, but the host installed as **Standard Evaluation** (both DISM and the registry report `ServerStandardEval`); the cause was not found. Standard's licence covers two VMs on the host, which fits this module (lark-dc01 plus one more). Reinstalling for Datacenter was not worth an hour.
- **Joining the admin PC instead of lark-hv01:** the PC is a personal machine; joining it would put it under the Larkspur domain's policies. lark-hv01 proves the same thing.

## Consequences
- **Measured (11-28-2026):** promotion pre-check and forest creation succeeded; LDAP (389) and Kerberos (88) answer from the PC; through Pi-hole and the PC's NRPT rule, `ad.larkspur.home.arpa` and `lark-dc01.ad.larkspur.home.arpa` resolve to 192.168.1.52 and the domain controller's SRV record is found, while `track.larkspur.home.arpa` still resolves to 192.168.1.50. lark-hv01 joined the domain; signed in as `LARKSPUR\jeff.admin`, `Test-ComputerSecureChannel` is `True` and the locator finds lark-dc01.
- **The evaluations expire.** lark-hv01's ends on 05-27-2027 (reminder set for 04-26-2027); lark-dc01 was installed the same day. After expiry Windows shuts down every hour. Rebuilding is the plan (the steps are in `docs/runbooks/active-directory.md`); extending with `slmgr /rearm` is possible according to Microsoft Q&A but not confirmed in Microsoft's documentation.
- **One domain controller, on the host it serves.** If lark-hv01 is down, the domain is down; while lark-hv01 starts, domain sign-ins on it use cached credentials until lark-dc01 is up (it starts 30 s after the host). A second domain controller elsewhere would remove this.
- **IPv6:** the AT&T gateway gave lark-dc01 (and lark-sync01, and lark-hv01) a public IPv6 address by SLAAC, and the domain controller registered it in DNS (`AAAA`), so the domain depended on the ISP's prefix and the servers were reachable over public IPv6 behind only the gateway's firewall. **Resolved 12-01-2026:** automatic IPv6 addresses are off on all three servers (router discovery and DHCPv6 off; IPv6 stays enabled, link-local only); AD DNS now answers IPv4 only and the locator, Kerberos, LDAP and the secure channel were checked afterwards (`docs/runbooks/active-directory.md`, IPv6).
- **Two lessons from the build** are in the runbook: a domain controller promoted while its DNS pointed at Pi-hole never registered its own host record (fixed with `Register-DnsClient`), and a name looked up before its record existed stays "not found" through Pi-hole for up to an hour (the zone's negative-cache time, 3600 s) unless Pi-hole is restarted.
