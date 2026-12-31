# The least Bitport needs to migrate one Google Workspace into another

27 Dec 2026. Per route: who must act, what must be set in Google, the credentials, the scopes, the room on the new
side, and the box. Each row says what breaks without it and how Bitport checks it before a run. The pre-flight is
`start_checks.check` (the Start button and the API's start), which also runs `readiness.check` for each side. Google's
own rules are cited at the end; nothing here is assumed. `tests/test_minimum_requirements.py` proves each check names
what is missing.

## The minimum, in one sentence per route

- **(a) Admin on both sides:** a super administrator of each Workspace signs in once for setup, with 2-Step
  Verification on so Google's Cloud terms can be accepted. After that nobody signs in; each person needs only an account
  on the new Workspace, with a licence and room for their data.
- **(b) Adminless source:** nobody on the old side but each person, who signs in once and clicks Allow, and one work
  account (2-Step Verification on) that makes the sign-in file once, in about 10 minutes. The new side is as in (a), and
  mail moves through Bitport itself, because Google's import needs an old-side super administrator.
- **(c) Mail:** split mail (the default) and Google's import each add one approval by an old-side super administrator
  and the new side's admin login kept on the box for the import's console. Bitport's own engine needs neither, but
  every message then crosses the box.

## (a) Admin on both sides

| Requirement | Needed for | Without it | How Bitport checks it |
|---|---|---|---|
| A super administrator of the old Workspace, once, at setup | the Cloud project and the domain-wide delegation line; only a super administrator can add one [1] | setup cannot finish | setup stops with Google's refusal |
| A super administrator of the new Workspace, once, at setup | the same on the new side | setup cannot finish | the same |
| 2-Step Verification on both admins | accepting Google Cloud's terms in the Cloud console, required for these organisations since 20 Oct 2026 [2]; gcloud itself needs none | setup stops at the terms (designzgenius, lesson 88) | setup names the terms and stops before making a key (`provision_gcp.terms_refused`) |
| Google Cloud's terms on first use, and the API terms Google asks for | turning the APIs on in a new project | as above | the first-use page shown for approval (`setup_notices`, lessons 88, 112) |
| Both admin accounts stay administrators during the run (their passwords are not used after setup) | Bitport reads each directory as that admin, through delegation | no person can be listed | readiness `service: Directory` (lists the domain's users) |
| One Cloud project, service account and key per side | delegation | nothing runs | readiness `key`, `own project` |
| The APIs on in each project: Drive, Gmail, Calendar, Admin SDK, People, Tasks, Docs, Sheets, Slides, Forms (Chat, Cloud Identity and Licensing for optional passes) | each service's calls | that service answers 403 `SERVICE_DISABLED` | readiness reads once per service; Docs, Sheets, Slides and Forms at their first call |
| The delegation line with the run's scopes, on each side (the table below) | every call | Google refuses the whole token (`unauthorized_client`) | readiness `delegation` names each missing scope; a scope only an optional pass asks for switches that pass off instead |
| Each service on for every person migrated, on both sides | that person's data | 401 "Active session is invalid" or "Mail service not enabled" for that person | readiness reads the admin's own; each person's failure is named in the run |
| An account for every mapped person on the new side, or Bitport allowed to make it (`AUTO_PROVISION_USERS`, the default) | writing their data | every service of that person fails | pre-flight `target accounts` |
| A licence seat for each account Bitport makes | the account's mailbox and Drive | Google stops at the seat limit ("Domain user limit reached") | named at creation, with who holds the seats (`tenant_capacity.seat_holders_outside_migration`) |
| Storage on the new side for what the old side uses (pooled across licences) | the files | copies are refused once it is full | `tenant_capacity.refusal`, asked by the start |
| Server-side copy (the default): the new side lets a shared drive have a member from the old domain | Drive's fast route: each file is copied by Google, no bytes through the box | each file goes by download and upload instead: slower, not stopped | at the run's first copy |
| Nothing from the people themselves | - | - | - |

## (b) Adminless source (each person signs in) with an admin target

| Requirement | Needed for | Without it | How Bitport checks it |
|---|---|---|---|
| Each person on the old side signs in once and clicks Allow | reading their own data | that person is left out, by name | pre-flight `sign-ins`: who has none, and whose no longer works |
| The old Workspace lets people allow outside apps (the default, "Allow users to access any third-party apps"), or trusts Bitport's app, or the app is Internal (its project in the old organisation) [3] | the sign-in | Google shows "Access blocked" and nobody can sign in; Bitport never hears of it | the `sign-ins` row reads 0 of N |
| The sign-in file: an OAuth client (Web application) with Bitport's return address, in a Cloud project of a work account of the client or of the operator's own. Get started gives the steps | the link each person opens | no link to send; a file without the address brings nobody back | readiness `configured`; the upload refuses a file without the address |
| The old domain, typed with the file | knowing whose sign-ins count | everyone is turned away as a stranger (lesson 234) | the upload asks for it |
| Google's services on in that project: Gmail, Drive, Calendar, Contacts, Tasks, Docs, Sheets, Slides, Forms, Groups | reading each one | that service's data stays behind | asked as somebody who signed in, each one that is off named with the page to open (`readiness.app_services`) |
| The app's publishing status: Internal (no limits), or External and in production (unverified: a warning screen and 100 new users in total [4]), never Testing | keeping sign-ins working through the run | in Testing every grant ends after 7 days [5] | the `sign-ins` row names each that no longer works |
| No old-side admin at all | - | Google's import is not possible (it needs an old-side super administrator), and the passes only an admin can make are off: directory-wide reads, rooms, shared contacts, SSO, Keep, Form links (`config.USER_AUTH_OFF`) | each pass left off is named |
| The new side: every new-side row of (a) | - | - | as in (a) |

## (c) Who moves the mail

| Mode | Extra requirement | Needed for | Without it | How Bitport checks it |
|---|---|---|---|---|
| `engine` | nothing beyond the Gmail scopes | - | every message crosses the box, so the box's upload sets the pace (0.9 MB/s on l3novo) | - |
| `split` (default) | the `dms` rows, for mail without a Drive link; the engine moves the mail that carries one | both halves | as below | as below |
| `dms` (Google's import) | an old-side super administrator approves Google's migration connection once | the import | the import waits at "Pending authorization" | `dms_migrate` names it at its first step |
| `dms` | the new side's super administrator login, root-only on the box, deleted at teardown | the import has no API: Bitport drives its Admin console page | the import cannot start | pre-flight `dms login` |
| `dms` | a browser on the box (Chromium through Playwright) | the same console | the import cannot start | at the import's start |

## The scopes, per service

The smallest set on each side's delegation line. "Optional": a line without it is still ready, and only that pass is
off, by name (`fidelity.drop_ungranted`). Old side = read; new side = write.

| Service | Old side | New side | Optional | Without it |
|---|---|---|---|---|
| Drive | `drive` for a server-side copy (Bitport's guard lets it only copy into the run's holding drive), `drive.readonly` for a download-and-upload run | `drive` | no | nothing in Drive moves |
| Native Docs, Sheets and Slides (the check, a rebuild past the export limit) | none of their own: `drive.readonly`/`drive` authorize every read made there (narrowed: `spreadsheets.readonly`, `documents.readonly`, `presentations.readonly` are no longer asked) | covered by `drive` | - | - |
| Forms | `forms.body.readonly` | `forms.body` | new side | Forms are not rebuilt; named |
| Gmail | `gmail.readonly` | `gmail.modify` (it covers inserting mail and making labels: `gmail.insert`, `gmail.labels` are no longer asked) | no | no mail |
| Gmail settings: signatures, filters, forwarding, delegates | read with `gmail.readonly` | `gmail.settings.basic`, `gmail.settings.sharing` (forwarding and delegates) | yes | settings are not carried; named |
| Calendar | `calendar.readonly` | `calendar` | no | no events |
| Calendar sharing | `calendar.acls.readonly` (`calendar.readonly` cannot list a calendar's sharing) | `calendar` | yes | calendar shares are not carried |
| Contacts | `contacts.readonly` | `contacts` | yes | contacts are not carried |
| Other contacts (compose suggestions) | `contacts.other.readonly` | `contacts` | yes | compose suggests few addresses (designzgenius, lesson 89) |
| Tasks | `tasks.readonly` | `tasks` | yes | tasks are not carried |
| Directory | `admin.directory.user.readonly` | `admin.directory.user.readonly`; `admin.directory.user` only while Bitport makes accounts and syncs profiles (`AUTO_PROVISION_USERS`, the default) | the write, when accounts are made elsewhere | nobody can be listed; with the write missing and `AUTO_PROVISION_USERS` on, the line is not ready |
| Groups, and shares with a group | `admin.directory.group.readonly`, only while the groups pass or the SSO pass is on (SSO reads a group to carry a profile assigned to it) | `admin.directory.group` | new side | groups and group shares are not carried |
| Shared contacts (the old m8 feed) | none: Google has no read-only scope for it | `feeds` | yes | shared contacts are not carried |
| Rooms and resources | `admin.directory.resource.calendar.readonly` | `admin.directory.resource.calendar` | yes | rooms are not carried |
| SSO profiles | `cloud-identity.inboundsso.readonly` | `cloud-identity.inboundsso` | yes | SSO is not carried |
| Keep | `keep.readonly` | `keep` | yes | notes are not carried |
| Chat (off by default) | `chat.spaces.readonly`, `chat.messages.readonly`, `chat.memberships.readonly` | `chat.spaces`, `chat.messages`, `chat.memberships`, `chat.import` | yes | Chat is not carried |
| Adminless: what each person allows | `openid`, `userinfo.email`, `drive`, `gmail.readonly`, `calendar.readonly`, `calendar.acls.readonly`, `contacts.readonly`, `tasks.readonly`; optional `chat.spaces.readonly`, `chat.messages.readonly`, `chat.memberships.readonly`, `directory.readonly`, `cloud-identity.groups.readonly` | - | the last five | an unticked optional one leaves out only that person's Chat or groups |

### Narrowed (27 Dec 2026, the operator's go; lesson 148)

The code asked for more than the minimum in four places. Narrowing changes only what a new setup asks for: an existing
delegation line keeps working, because a token may ask for fewer scopes than the line grants.

1. **New side, `gmail.insert` and `gmail.labels`: dropped.** `gmail.modify` authorizes `messages.insert` and
   `labels.create` [6].
2. **Old side, `spreadsheets.readonly`, `documents.readonly` and `presentations.readonly`: dropped.** `drive.readonly`
   (and `drive`) authorize every read Bitport makes there: `spreadsheets.get`, `spreadsheets.values.batchGet`,
   `documents.get`, `presentations.get`, `presentations.pages.getThumbnail` [6].
3. **New side, `admin.directory.user`:** asked only while `AUTO_PROVISION_USERS` is on, the pass that makes accounts
   and syncs their profiles.
4. **Old side, `admin.directory.group.readonly`:** asked only while the groups pass or the SSO pass is on. Setup still
   puts it on the line it writes, so both passes work from the start.

## Not needed to start

- **DNS:** MX, SPF, DKIM and DMARC are for cutover. The cutover checklist reads them after the domain switch.
- **The domain switch:** it ends a migration; nothing before it needs it.
- **Writes to the old side:** none. The old side's key is checked read-only before every run (readiness
  `read-only`). The one write scope, `drive`, is held by Bitport's guard to copying into the run's holding drive on
  the new side.

## The box

The smallest machine for one migration, from l3novo (27 Dec 2026) and the small-box test (1 core, 2 GB, 20 GB):

- **Python:** 3.12 or later (lesson 96). Pre-flight `python`.
- **Memory:**
  - the services idle at about 200 MB (API 113 MB, dashboard 35, fleet 29, sampler 16);
  - about 330 MB more for the browser during setup and the import's console steps;
  - about 105 MB per job (a process and a worker: `resources._process_mb`).

  A 1-core 2 GB box held four jobs at once (`resources.JOBS_PER_CORE`). Pre-flight `memory`.
- **Disk:**
  - about 450 MB for Bitport's Python packages and about 300 MB for the browser;
  - the ledger, at about 4.5 KB per migrated item: a. to b. (300 people) used 1.9 GB, account 3 (45 people) 624 MB;
  - logs, compressed after each backup.

  A 20 GB disk holds a 300-person migration with room. Pre-flight `disk`.
- **Network:** outbound HTTPS to Google (`*.googleapis.com`, and `admin.google.com` for the import's console).
  - With server-side copy and Google's import, no file or message crosses the box.
  - Bitport's own mail does (the link mail in split mode, every message in engine mode), and so do files that go by
    download and upload.
  - Pre-flight `network`.

## Sources

1. Google: Control API access with domain-wide delegation ("You must be signed in as a super administrator for this
   task"): https://knowledge.workspace.google.com/admin/apps/control-api-access-with-domain-wide-delegation
2. Google Cloud: mandatory 2-step verification (Cloud Identity organisations created before 3 Aug 2026: on or after
   20 Oct 2026; "Automated workloads aren't affected"): https://docs.cloud.google.com/docs/authentication/mfa-requirement
3. Google: Control which third-party and internal apps access Google Workspace data:
   https://knowledge.workspace.google.com/admin/apps/control-which-apps-access-google-workspace-data
   Service accounts "aren't subject to domain policies set by Google Workspace administrators":
   https://developers.google.com/identity/protocols/oauth2
4. Google Cloud: Unverified apps ("100 new users in total"): https://support.google.com/cloud/answer/7454865
5. Google: refresh token expiration, an External app in Testing ("a refresh token expiring in 7 days"):
   https://developers.google.com/identity/protocols/oauth2
6. API references, the scopes each method accepts:
   - Gmail `users.messages.insert`: https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/insert
   - Gmail `users.labels.create`: https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.labels/create
   - Sheets `spreadsheets.get`: https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/get
   - Docs `documents.get`: https://developers.google.com/workspace/docs/api/reference/rest/v1/documents/get
   - Slides `presentations.get`: https://developers.google.com/workspace/slides/api/reference/rest/v1/presentations/get
   - Calendar `acl.list`: https://developers.google.com/workspace/calendar/api/v3/reference/acl/list
   - Sheets `spreadsheets.values.batchGet`: https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets.values/batchGet
   - Slides `presentations.pages.getThumbnail`: https://developers.google.com/workspace/slides/api/reference/rest/v1/presentations.pages/getThumbnail
