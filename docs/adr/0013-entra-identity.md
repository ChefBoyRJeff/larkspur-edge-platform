# ADR-0013: Entra ID: Connect Sync from Active Directory, and OIDC sign-in for Larkspur Track

- **Status:** Accepted
- **Date:** 11-29-2026

## Context
Module 3 of Phase 2 ("Identity") has two goals: people get one directory account in Active Directory (ADR-0012), and Larkspur Track lets them sign in with it, taking their role from their AD groups. Constraints:
- The tenant is on **Entra ID Free**. Nothing may cost money without approval, and free options come first.
- The site must keep working when the internet is down (ADR-0006), so password sign-in can't go away.
- Windows Server Standard's licence on lark-hv01 covers two VMs; lark-dc01 uses the first.

## Decision
### Sync: Microsoft Entra Connect Sync on lark-sync01
- **Server:** VM `lark-sync01` on lark-hv01 (the second and last licensed VM), 192.168.1.53. Windows Server 2025 evaluation with Desktop Experience, joined to the domain. It has 6 GB of fixed memory and an 80 GB disk, Microsoft's minimum for Connect Sync (6 GB, 70 GB). The recovery partition was moved behind C: so C: could grow. It is treated as Tier 0, like a domain controller.
- **Connect Sync 2.6.92.0, custom install:**

| Setting | Value |
|---|---|
| Authentication | Password hash sync; no seamless single sign-on, no federation |
| AD connector account | Created by the wizard using the break-glass Enterprise Admin |
| Source anchor | `ms-DS-ConsistencyGuid` (managed by Entra) |
| Scope | OU filtering: **`OU=Larkspur Users` only** |
| Staging mode | Off |
| Authentication to Entra | Application-based, the default for new installs; Microsoft requires 2.6.84.0 or later with it by 04-07-2027 |

- **Sign-in names:** `ad.larkspur.home.arpa` can't be verified in Entra (`home.arpa` isn't a public domain), so the wizard continued without matching UPN suffixes. Users sign in to Microsoft as `name@<tenant>.onmicrosoft.com`.
- **In scope:** 12 users and 4 groups (Larkspur Track Admins, Supervisors, Clerks; Larkspur IT Support).
- **Out of scope on purpose:** `jeff.admin` (Domain Admins) and the `MSOL_` connector account stay out of the cloud. Cloud administration uses a cloud-only Global Administrator with MFA.

### Sign-in: OpenID Connect in the app
- **Flow:** the authorization code flow with PKCE (S256) and a client secret, against the tenant's v2.0 endpoints. The request asks Microsoft to always show the account picker (`prompt=select_account`), so a shared PC that is still signed in to Microsoft never signs the next person in as the last one.
- **Pending sign-ins:** `begin_sign_in` stores a pending sign-in in `entra_sign_ins`: the state's SHA-256, the nonce and the PKCE verifier. The browser gets the state in the redirect URL and in an HttpOnly, SameSite=Lax cookie.
- **Callback checks:** the callback takes the pending sign-in once only, within 10 minutes, and only if the browser's state cookie matches. A code started in another browser is refused (sign-in CSRF).
- **ID token checks:** signature against Microsoft's published keys (PyJWT with `cryptography`); issuer; tenant (`tid`); audience; `exp` and `iat` (60 s leeway); nonce. The call to Microsoft uses the standard library.
- **Roles from groups:** the app registration sends **security group object IDs** in the ID token (`groupMembershipClaims: SecurityGroup`, which works on Free).

| AD group | App role |
|---|---|
| Larkspur Track Admins | admin |
| Larkspur Track Supervisors | supervisor |
| Larkspur Track Clerks | clerk |
| None of these (for example Larkspur IT Support) | refused, with "ask an admin" |

  - The three group IDs are configured per environment; the highest matching role wins.
  - The role is applied at every Entra sign-in, so an AD group change takes effect at the user's next sign-in (sessions last at most 8 hours).
  - A token that lists over 200 groups (the "overage" claim) is refused.
- **Accounts:**
  - Users are matched by their Entra object ID (`users.entra_object_id`).
  - On the first sign-in, an existing password user with the same username (the part of `preferred_username` before `@`) is **linked**. Only AD administrators can create that name in the directory.
  - A username already linked to a different Entra account is refused.
  - New users are created with a random password nobody knows. An admin can set one later as an offline fallback.
  - Creation, linking and role changes are recorded in the audit log with the user as the actor. The Users page shows how each user signs in.
- **Password sign-in stays.** If Microsoft can't be reached, the page says so and points to password sign-in; existing sessions are unaffected.
- **Two app registrations,** `larkspur-track-dev` and `larkspur-track-prod`, each with one redirect URI (`https://<host>/auth/callback`) and its own secret.
- **Settings:** tenant ID, client ID, client secret and group IDs are in one SealedSecret per environment (`larkspur-track-entra`, made by `azure/entra/new-sign-in-secret.ps1`), so no IDs are in plain Git.
- **Chart (0.8.0):** `entra.enabled` passes them to the web pods and adds an egress policy to public addresses on 443 for the web pods.

## Alternatives considered
- **Entra Cloud Sync (tried first, then abandoned):** a lighter agent with its configuration kept in the cloud. Provisioning agent 1.1.2509.0 installed, but registration always failed with "There was no endpoint listening at https://<tenant>.registration.msappproxy.net/register/RegisterConnector".
  - **Ruled out on our side:** DNS (every resolver), TCP and TLS to that host, the .NET strong-crypto and TLS 1.2 keys (set, restarted), TLS 1.3 (disabled as a test, then restored), the clock (3 s off), Pi-hole and Quad9 filtering, the agent version, and connectivity to the domain controller (53, 88, 135, 389, 445 and 3268 all open; global catalog found).
  - **Matches a backend fault:** `proxy.cloudwebappproxy.net` timed out on 443 and `syncfabric.bootstrap.his.msappproxy.net` had no address record. A Microsoft Q&A report from 11-21-2026 (Server 2025, single domain controller, agent 1.1.2507.0) has the same error, and another admin there says the backend is broken. Another administrator's public write-up shows the same error.
  - **Conclusion:** most likely a Microsoft-side problem, **not confirmed**, because service health showed Entra as healthy. Connect Sync does not use that registration service and worked the first time. The agent and its gMSA were removed.
- **App roles assigned to groups,** or the "groups assigned to the application" claim: cleaner (no group IDs in the app), but group assignment to apps needs Entra ID P1, a cost.
- **Group names (`sAMAccountName`) in the token:** readable, but object IDs never change and are Microsoft's recommendation for authorization.
- **MSAL or Authlib:** more of the flow handled for us, but more dependencies. The app needs one token request and one signature check, which PyJWT covers.
- **SAML:** possible, but OIDC is simpler for a server-rendered app and needs no XML signature handling.
- **One app registration for both environments:** fewer objects, but a shared secret; separate ones match the per-environment credentials used for backups and sync.
- **Syncing `jeff.admin`** so the owner could sign in to the app through Entra: it would put a Domain Admin account in the cloud. The owner keeps his existing app admin account.

## Consequences
- **Measured (11-29-2026):** Connect Sync's first cycle at 03:00 PM EST succeeded (AD full import, full sync and export; Entra full sync and export). Password hash sync is enabled. The 12 users are in Entra and neither `jeff.admin` nor `MSOL_` is. A synced user (avery.ashby) signed in to My Apps with the AD password and reached the MFA registration prompt. The sign-in code has 36 tests against a fake identity provider (signed tokens, every refusal); the real sign-in is tested per environment when it is switched on.
- **Measured in dev (11-29-2026, release sha-c434cc4):** avery.ashby (Larkspur Track Admins) and casey.holloway (Clerks) were linked to their existing dev accounts and signed in as admin and clerk; jordan.reyes (IT Support) was refused with the "ask an admin" page and no account was created. The first attempts were refused too, correctly: Microsoft reused the tenant owner's own signed-in account (in no Larkspur group) without asking, which led to the account picker above.
- **Measured in prod (11-30-2026, release sha-1c41201, the account picker shown):** harper.kingsley (Admins) and logan.radcliffe (Supervisors) were linked and signed in as admin and supervisor; taylor.brooks (IT Support) was refused and no account was created.
- **Offboarding:** removing someone from the Larkspur groups in AD stops their Entra sign-in at the next attempt. A **linked user who also has a local password can still sign in with it**, so deactivate them on the Users page too (runbook).
- **Role changes:** a role changed on the Users page for an Entra user is replaced by their groups at their next Entra sign-in. Change the AD group instead.
- **The client secrets expire** (24 months at most, chosen at creation). Rotate before then with the same script and restart the web pods (runbook); a reminder is set when each secret is created.
- **Connect Sync is a single server.** If lark-sync01 is down, changes in AD stop reaching Entra, but existing cloud accounts keep working. lark-hv01 can't host a staging server (no licence for a third VM).
- **ADSync PowerShell commands work in Windows PowerShell 5.1.** They did not load in PowerShell 7.7.0 on lark-sync01 (cause not confirmed).
