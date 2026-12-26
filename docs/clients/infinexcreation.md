# infinexcreation (Bitport account 13): state as of 26 Dec 2026

Real client. The rule in memory `client-jobs-before-box-wide-tests` applies: no restart, deploy or box-wide test
while an account-13 job runs.

## The two Workspaces

| Side | Domain | Admin | Cloud project | Client ID | Setup |
|---|---|---|---|---|---|
| Old (source) | infinexcreation.com | info@infinexcreation.com | wsmig-src-97294 | 118227237981560406889 | 26 Dec, 21/21 scopes live |
| New (target) | i.infinexcreation.com | info@i.infinexcreation.com | wsmig-tgt-32155 | 114117184468159202869 | 26 Dec, 25/25 scopes live |

- Migration 13 was opened under the Operator login (account 9), like designz.
- Both sides pass Bitport's readiness check (26 Dec 08:31Z).
- The old side has no `apps.licensing` grant, so licence plans can't be read. Each side's pooled storage is
  96.6 GB, which suggests 3 Business Starter licences.

## What the old Workspace holds (inventory, 26 Dec)

| Person | Emails | Drive |
|---|---|---|
| info@ | 23 | 17.8 GB |
| rohanbhandari@ | 63 | 105 MB |
| chiragkesharipandey@ | 25 | 0.5 MB |

The new Workspace has only info@i.infinexcreation.com, and stores 11 KB. A run creates the two missing accounts
before it copies anything (`AUTO_PROVISION_USERS`, on by default).

## Setup notes (lesson 112)

Google's Cloud first-use box changed. The new version has no terms, only Country, an optional marketing box and
Continue. On the operator's word, Bitport clicked Continue on both sides, with Nepal selected and marketing left
unticked. The source's box was done in the agent browser; the target's through the setup UI's review.

## Access Bitport holds (removed at teardown)

- Both admin logins are kept root-only on the box (`/etc/bitport/teardown/13-source.json`, `13-target.json`), so
  the automatic teardown can sign in. The teardown deletes them.
- Both passwords were sent in chat (26 Dec), so the client should change them.
- The agent browser (BrowserOS) is signed in as info@infinexcreation.com.

## Not started

The migration run itself: Drive server-side, mail split with Google's DMS, plus calendar, contacts and tasks.
It waits on the operator's go.
