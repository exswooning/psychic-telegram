# Microsoft 365 from GoDaddy into Google Workspace, without GoDaddy's admin

Design note, 26 Dec 2026. **Not built. Build only after the operator's go.** Bitport implements only Google today
(`providers.py`, CODE_GUIDE "Only Google is implemented"); this would be its first non-Google source.

It replaces the manual chain used so far: GoDaddy's Microsoft 365 -> Thunderbird (IMAP) -> a cPanel mailbox -> the
Google target. Thunderbird gets in because each person signs in with Microsoft under Thunderbird's own registered app.
Bitport must never borrow another product's client ID; it needs its own Microsoft app.

## 1. What a GoDaddy-federated tenant lets the customer's admin do

GoDaddy-sold Microsoft 365 tenants are "federated" to GoDaddy. GoDaddy keeps the tenant's Global Administrator and
partner access, and the admin center links send the customer back to GoDaddy's dashboard. I found no official
Microsoft or GoDaddy page listing the exact limits: the sources are a Microsoft Q&A thread and IT-vendor blogs, so
**check each client**. What matters for each route:

| Capability | Who controls it | Needed by |
|---|---|---|
| Global Administrator | GoDaddy, normally; a customer may not hold an unrestricted one | Google's data import tool (route 2) |
| Admin consent to a third-party app (Global, Application or Cloud Application Administrator) | GoDaddy, unless the customer holds one of those roles | Route 3, where users may not consent |
| The tenant's user-consent setting | GoDaddy (Entra admin center) | Route 3 |
| Exchange application roles: ApplicationImpersonation, or `Application EWS.AccessAsApp` under RBAC for Applications | an Exchange administrator | EWS-based tools |
| App registrations in the customer's tenant | not needed: Bitport's app is registered in a tenant the operator controls | none |

On impersonation: Microsoft's "RBAC for Applications" page (updated 27 Oct 2026) names `Application EWS.AccessAsApp`
("full access to all mailboxes") as the EWS role, and says it replaces Application Access Policies. The page doesn't
mention ApplicationImpersonation. Migration vendors (BitTitan) report that Microsoft began retiring
ApplicationImpersonation in February 2025; I could not confirm that on Microsoft's own pages. Either way, both need
an Exchange administrator, which a GoDaddy customer usually is not.

## 2. Google's data import tool from Exchange Online: least work, when it is possible

Google's current page ("Use the default data import method for Exchange Online", updated 17 Dec 2026):
- **Connecting needs a Microsoft Global Administrator:** "Click Connect and sign in to your Microsoft 365 account as a
  Global Administrator." On the Google side it needs a super administrator, and "resellers cannot import data for
  their customer accounts".
- **What it moves:** email (with folders and importance), calendar events (other calendars and resource calendars
  optional), contacts, and To Do tasks. Up to 1,000 users per import.
- **What it does not move:** a message whose attachments make it larger than 25 MB. OneDrive is a separate import.
  The page says "not all Exchange Online features are supported", linking to "What's imported in an Exchange Online
  import" (not yet read: rules, signatures and shared mailboxes are unconfirmed).
- Google Workspace Migrate for Exchange Online ends at the end of 2026; Google points to this tool instead.

So this route works only where the client holds a real Global Administrator, either one GoDaddy grants or one they
get by defederating. When it does, it is the least work. `dms_migrate.py` already drives Google's migration console;
it would need one new step, the Microsoft "Connect" sign-in by the client's Global Administrator. That click is
theirs in a browser, or Bitport's browser using a login the client gives, which would never be stored.

## 3. Per-person sign-in, like the Google adminless route

Bitport registers one multi-tenant app in Microsoft Entra, in a tenant the operator controls, with delegated
Microsoft Graph permissions: `Mail.Read`, `Calendars.Read`, `Contacts.Read`, `Files.Read`, `offline_access` and
`User.Read`. Each person opens one link, signs in with Microsoft, and accepts once. Bitport keeps a refresh token,
exactly as `user_signin.py` and `oauth_store.py` do for Google.

**Can people in another tenant consent to Bitport's app?** That depends on that tenant's setting, not on Bitport.
From Microsoft's pages:
- **Default:** "By default, all users are allowed to consent to applications for permissions that don't require
  administrator consent." The four delegated permissions above don't require admin consent, so under this setting
  each person can accept by themselves.
- **"Allow user consent for apps from verified publishers, for selected permissions"**
  (`microsoft-user-default-low`): only an app from a verified publisher, and only for permissions the admin has
  classified as low impact. Mail.Read isn't classified that way unless the admin does it, so this means admin consent
  in practice.
- **Risk-based step-up consent turned on:** "users can't consent to most newly registered multitenant apps that
  aren't publisher verified". Newly registered means after 8 Nov 2020.
- **User consent turned off:** only an admin can consent, directly or through the admin consent workflow.

So Bitport's app should be **publisher-verified**: free, but it needs a Microsoft AI Cloud Partner Program account,
a publisher domain that isn't `*.onmicrosoft.com` (the operator's own), a DNS-verified email domain, and an
Application Administrator who signs in with MFA. Without it, any tenant with stricter settings blocks every user.

Where a tenant blocks user consent, whoever holds admin consent there grants it once, through one link. In a
GoDaddy-federated tenant that is GoDaddy (a support request) unless the customer holds Application Administrator.
Bitport detects this: the person's sign-in shows "Need admin approval", and Bitport records that instead of a token.

**What Bitport reads** (Graph, delegated):
- **Mail:** `/me/mailFolders` recursively, and each folder's messages through a delta query, which is also the
  catch-up. Each message's MIME comes from `/me/messages/{id}/$value`; `isRead` and `flag.flagStatus` give its state.
- **Calendar, contacts, files:** `/me/events` (series and exceptions), `/me/contacts`, and `/me/drive` for OneDrive.
- **Throttling:** Graph limits each app per mailbox (Microsoft's Outlook service limits; to verify before building).
  Bitport's rate limiter learns the ceiling from the first refusal, as it does for Google.

## 4. Writing into Google

- **Mail:** each MIME message goes through gmail_engine's existing path. That is `messages.insert` with
  `internalDateSource='dateHeader'`, not `messages.import`: the original date stays, and there is no spam scan or
  filter. The ledger, rate limiter, resume and per-person verification apply as they do now. Each message is keyed
  by its `internetMessageId` (a content hash when it has none), so a rerun skips what landed.
- **Folders:** Inbox to `INBOX`, Sent Items to `SENT`, Deleted Items to `TRASH`, and Drafts through `drafts.create`.
  Junk goes to a label, not `SPAM`, because Gmail deletes spam after 30 days. Other folders become nested labels
  (`Parent/Child`).
- **State:** read and unread map to `UNREAD`, and flagged to `STARRED`.
- **After mail:**
  - Calendar (`events.import`, keeping iCalUID, with no guest notifications).
  - Contacts (People API).
  - OneDrive files uploaded to Drive with the folder tree; Office files stay Office unless conversion is chosen.
    Sharing does not carry, because Microsoft identities don't map to Google ones.
- **Count check:** each source folder's count (`totalItemCount`) against its Gmail label.

## 5. GoDaddy's Microsoft to your own Microsoft: recommend defederation, not a Microsoft target

Microsoft's GoDaddy defederation page defers to GoDaddy's own guide ("Move my Microsoft 365 email away from GoDaddy")
and warns against unofficial steps; it says nothing about copying data. Community answers agree on two things:
- **Same tenant:** defederation keeps the tenant and its mailboxes, and licences are then bought from Microsoft.
- **Order:** don't cancel GoDaddy until the domain is managed, GoDaddy is removed under Settings, Partner
  relationships, and the new licences are assigned.

No copy is needed at all. Building a Microsoft target would be a second engine in Bitport (Graph and Exchange
writes, the ledger, verification), with nothing reused.

**Recommendation:** for GoDaddy's Microsoft to the client's own Microsoft, defederation, with Bitport only advising.
Build Bitport for Microsoft to Google only.

## 6. What each person does, what Bitport checks, and how tokens are kept

- **Each person:** opens one link, signs in with Microsoft, and accepts. That is all, unless their tenant needs admin
  consent (section 3).
- **Before a run, from each token:**
  - The token works and holds all five permissions.
  - Folder count and item count per folder; folders with no Gmail match are listed.
  - OneDrive used and quota.
  - The target's storage (`storage_check`, as now).
  - Messages over Gmail's 150 MB limit (from `messages.import`'s reference) are named before the run.
- **Tokens:** root-only files under the account's keys (`keys/<id>/user-tokens/`, as the adminless Google tokens are),
  never logged. They are deleted at teardown, and a person can withdraw access in Microsoft's My Apps.

## Build plan (after the go)

1. A `microsoft_source.py` adapter: Graph sign-in (auth code with PKCE), folder walk, delta pages, MIME download.
2. Mail through the existing ledger, rate limiter and resume; the per-folder count check against `totalItemCount`.
3. The catch-up pass from the delta tokens.
4. Calendar, contacts and OneDrive after mail.
5. Tests with a Graph fake in `tests/fakes.py`; no Microsoft tenant is available.

## Questions for the operator

1. Which route: Google's data import tool (only where the client has a Global Administrator), per-person sign-in,
   or both?
2. Who registers Bitport's Microsoft app and verifies its publisher (a Microsoft AI Cloud Partner Program account
   and the operator's domain)?
3. Which client is first, and do they hold any Microsoft admin role?
4. Is a Microsoft target wanted at all, or is defederation the answer there?

## Sources

- Microsoft, user consent: https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/configure-user-consent
- Microsoft, publisher verification: https://learn.microsoft.com/en-us/entra/identity-platform/publisher-verification-overview
- Microsoft, GoDaddy defederation: https://learn.microsoft.com/en-us/microsoft-365/admin/get-help-with-domains/godaddy-defederation-process
- Microsoft, RBAC for Applications in Exchange Online: https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac
- Google, Exchange Online data import: https://knowledge.workspace.google.com/admin/migrate/migrate-data-from-an-exchange-online-account
- Google, migration product matrix: https://knowledge.workspace.google.com/admin/migrate/google-workspace-migration-product-matrix
- Google, migration terms (EWS role account): https://knowledge.workspace.google.com/admin/migrate/migration-terms-to-know
- Gmail API, `messages.import` (150 MB): https://developers.google.com/gmail/api/reference/rest/v1/users.messages/import
- GoDaddy tenant limits (secondary): https://learn.microsoft.com/en-us/answers/questions/5430966/administration-limitations-for-m365-subscriptions
