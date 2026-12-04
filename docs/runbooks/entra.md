# Runbook: Entra ID (Connect Sync and Larkspur Track sign-in)

How directory accounts reach Microsoft Entra ID, how Larkspur Track signs people in with them, and what to do when either goes wrong. Design: ADR-0013 (and ADR-0012 for the domain itself).

| Part | Where | Notes |
|---|---|---|
| Connect Sync 2.6.92.0 | `lark-sync01` (VM on lark-hv01), 192.168.1.53 | Syncs `OU=Larkspur Users` every 30 minutes with password hash sync |
| Tenant | `<tenant>.onmicrosoft.com`, Entra ID Free | Cloud-only Global Administrator `cloudadmin@…` with MFA (password manager) |
| App registrations | `larkspur-track-dev`, `larkspur-track-prod` | Redirect URI `https://<host>/auth/callback`; groups claim on |
| App settings | SealedSecret `larkspur-track-entra` in each namespace | `platform/config/entra/larkspur-track-entra-<env>.sealedsecret.yaml` |

| AD group (in `OU=Larkspur Users`) | Larkspur Track role |
|---|---|
| Larkspur Track Admins | admin |
| Larkspur Track Supervisors | supervisor |
| Larkspur Track Clerks | clerk |
| Larkspur IT Support, or none | no access ("ask an admin") |

## Working on lark-sync01
- **Remote Desktop** from the admin PC: `mstsc /v:192.168.1.53`, as `LARKSPUR\jeff.admin`.
- **Use Windows PowerShell 5.1** (Start → "Windows PowerShell" → Run as administrator) for the `ADSync` commands; they did not load in PowerShell 7.
- **Treat it like a domain controller** (Tier 0): whoever controls it can change cloud accounts. Don't browse the web or read mail on it.

## Check the sync
On lark-sync01, Windows PowerShell as administrator:
```powershell
Import-Module ADSync
Get-ADSyncScheduler | Select-Object SyncCycleEnabled, StagingModeEnabled, CurrentlyEffectiveSyncCycleInterval, NextSyncCycleStartTimeInUTC
Get-ADSyncRunProfileResult -NumberRequested 6 | Select-Object StartDate, ConnectorName, RunProfileName, Result
```
Expected: cycle enabled `True`, staging `False`, interval 30 minutes, results `success` (times are UTC). `completed-no-objects` is normal for an import with nothing new.

**Run a sync now** instead of waiting up to 30 minutes:
```powershell
Start-ADSyncSyncCycle -PolicyType Delta
```
In the Entra admin center, **Entra ID → Entra Connect → Connect Sync** shows the last sync and whether password hash sync is on.

## Give someone access to Larkspur Track
1. In AD, create the user in `OU=Larkspur Users`, for example with Active Directory Users and Computers on lark-hv01 (RSAT). Username: lower case, 3 to 40 letters, digits, dots, dashes or underscores, because the app uses the part before `@`. Put the password in the password manager.
2. Add them to **one** Larkspur Track group. If they're in more than one, the highest role wins.
3. Run a sync (above), or wait up to 30 minutes.
4. They open the site, choose **Sign in with your Larkspur account**, and sign in as `username@<tenant>.onmicrosoft.com`. On their first sign-in, Microsoft asks them to set up MFA (the tenant's default security settings).
5. The app creates their account with the group's role, or links an existing password account with the same username. The audit log shows `user_created` or `user_linked_to_entra`, then `signed_in` with detail `entra`.

**Change a role** by moving the user to another group in AD. It takes effect at their next Entra sign-in. A role set on the app's Users page is replaced at that point.

## Take access away
1. Remove the user from the Larkspur Track groups, or disable the AD account. After the next sync, their Entra sign-in is refused.
2. **Also deactivate them on the app's Users page** if they ever had a password in the app (linked accounts and test users do). Otherwise they can still sign in with that password, and an open session lasts up to 8 hours. Deactivating ends their sessions at once.

## Switch sign-in on for an environment (once per environment)
Dev first, then prod. In the steps below, `<env>` is `dev` or `prod` and `<host>` is `track-dev.larkspur.home.arpa` or `track.larkspur.home.arpa`.

1. **Register the app.** Entra admin center as `cloudadmin` → **Entra ID → App registrations → New registration**:

| Field | Value |
|---|---|
| Name | `larkspur-track-<env>` |
| Supported account types | Single tenant only (accounts in this organizational directory only) |
| Redirect URI, platform | Web |
| Redirect URI, address | `https://<host>/auth/callback` |

   Leave **Authentication → Implicit grant** (access tokens, ID tokens) unticked; the app uses the code flow.

2. **Groups in the token.** **Token configuration → Add groups claim** → tick **Security groups** → for the **ID** token keep **Group ID** → **Add**.
3. **Consent.** **API permissions** → **Grant admin consent for <tenant>** → **Yes**. This stops each user from seeing a consent prompt for the default `User.Read` permission.
4. **Secret.** **Certificates & secrets → Client secrets → New client secret**:
   - Description: `larkspur-track-<env> MM-YYYY`.
   - Expires: **365 days**.
   - Select **Add**, then **leave the page open**: the Value is shown only once.
5. **Seal the settings** on the admin PC (VS Code terminal, cluster kubeconfig). The script asks for these IDs:
   - **Directory (tenant) ID** and **Application (client) ID**, from the registration's Overview page.
   - The **Object ID** of each of the three groups, from **Entra ID → Groups**.

   Then it reads the secret's **Value** from the clipboard. It checks the tenant, client ID and secret with Microsoft before sealing, and clears the clipboard.
   ```powershell
   .\azure\entra\new-sign-in-secret.ps1 -Environment <env>
   ```
6. **Turn it on.** Add the following to `charts/larkspur-track/values-<env>.yaml`:
   ```yaml
   entra:
     enabled: true
   ```
   Commit it with the sealed file in one pull request and merge. Argo CD creates the Secret (platform-config) and rolls the web pods with the new settings and the egress policy `allow-larkspur-track-web-to-entra`.
7. **Test:**
   - Sign in as an admin, a clerk and an IT Support user (who should get the "isn't in a Larkspur Track group" page).
   - Check `/audit`.
   - Set a reminder 30 days before the secret expires.

## Rotate the client secret
Before it expires, or at once if it was exposed:
1. Create a new client secret (step 4 above).
2. Run the script again (step 5), commit the sealed file and merge.
3. After Argo CD syncs, restart the web pods. They read the secret only when they start:
   ```powershell
   kubectl rollout restart deployment/larkspur-track -n larkspur-<env>
   ```
4. Test a sign-in, then delete the old secret in **Certificates & secrets**.

## Troubleshooting
| Symptom | Likely cause | Check or fix |
|---|---|---|
| Microsoft shows **AADSTS50011** (redirect URI mismatch) | The registration's redirect URI differs from `https://<host>/auth/callback` | Fix it under **Authentication**; it must match exactly, including `https` |
| The app says "didn't work" and `/audit` shows `entra: token endpoint: HTTP 401 invalid_client AADSTS7000215` | Wrong or expired client secret | Rotate the secret (above) |
| `/audit` shows `AADSTS700016` | Wrong client ID, or the registration is in another tenant | Re-run the script with the right IDs |
| "Your account isn't in a Larkspur Track group" | Not in one of the three groups, the group ID in the secret is wrong, or the groups claim is off | AD group membership, then a sync; **Token configuration** shows the groups claim; re-seal if a group was re-created (new object ID) |
| "Microsoft can't be reached right now" | Internet down, or the egress policy missing | Use password sign-in meanwhile; `kubectl get networkpolicy -n larkspur-<env>` should list `allow-larkspur-track-web-to-entra` |
| `/audit` shows `state does not match this browser` or `sign-in expired or already used` | The sign-in took over 10 minutes, the browser blocked cookies, or a link was opened in another browser | Start again from the sign-in page |
| `/audit` shows `username is linked to another Entra account` | The AD account was deleted and re-created (new object ID) while the app user stayed linked to the old one | Ask a developer to clear the old `entra_object_id` for that user, or use a new username |
| `/audit` shows a failed sign-in by an unexpected name (for example your own Microsoft account) | Someone picked the wrong account at Microsoft (releases after `sha-c434cc4` always show the account picker; `sha-c434cc4` reused a signed-in account without asking) | Sign in again and choose the right account, or **Use another account**; to clear the browser's Microsoft session, open `https://login.microsoftonline.com/logout.srf` |
| A new AD user isn't in Entra | Not in `OU=Larkspur Users`, or no sync yet | Move them into the OU; `Start-ADSyncSyncCycle -PolicyType Delta` |
| The AD password doesn't work at Microsoft | Password hash sync hasn't run since the change (about 2 minutes) | Wait, then check **Connect Sync** in the admin center |
| `Import-Module ADSync` fails | Running in PowerShell 7 | Use Windows PowerShell 5.1 |

## Rebuild lark-sync01
1. **Create the VM on lark-hv01** with `windows/lark-hv01/New-DcVm.ps1 -Name lark-sync01 -AdDiskGB 0` (under `V:\Hyper-V`, fixed-size disk, no AD disk). Then set 6 GB of memory and an 80 GB disk with `Set-VMMemory` and `Resize-VHD` (the disk stays fixed size; the running VM's disk was converted to fixed size on 12-04-2026, `docs/runbooks/active-directory.md`, Storage).
2. **Install Windows Server 2025** (Desktop Experience). If the recovery partition sits right after C:, move it to the end before extending C: (`reagentc /disable`, delete it, extend C:, create a 1 GB partition with ID `de94bba4-06d1-4d40-a16a-bfd50179d6ac` and attributes `0x8000000000000001`, `reagentc /enable`).
3. **Configure Windows:**
   - Static address 192.168.1.53, DNS 192.168.1.52, then 192.168.1.202.
   - Join `ad.larkspur.home.arpa`.
   - Remote Desktop with Network Level Authentication, from the LAN only.
   - Execution policy RemoteSigned.
   - TLS 1.2 and the .NET strong-crypto registry keys.
   - IPv4 only: `Set-NetIPInterface -InterfaceAlias Ethernet -AddressFamily IPv6 -RouterDiscovery Disabled -Dhcp Disabled`, then `ipconfig /registerdns` (`docs/runbooks/active-directory.md`, IPv6).
4. **Download Connect Sync** from the Entra admin center (**Entra ID → Entra Connect → Get started → Manage**); Microsoft offers the installer only there. Run a custom install with the settings in ADR-0013.

**Entra Cloud Sync was tried first and failed to register** (ADR-0013). Don't install its provisioning agent on lark-sync01 next to Connect Sync.
