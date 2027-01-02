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

## State (26 Dec 2026, evening NPT)

- Migrated on 26 Dec: run 08:45-09:01Z, Google's import 09:01-09:22Z (0 failed), Delta and import catch-up by
  10:12Z. The full check at 10:32Z (profiles included) read 286 of 289 items identical.
- Parity gate: NOT_PARITY, 2 of 3 at parity (info@, chiragkesharipandey@). rohanbhandari@ differs only in two
  Forms, both for a person: "Marketing Strategy & Content Onboarding Brief" has no title on the source (only its
  file name; Google's API requires a title, so the copy shows the file name), and "Requirement Collection Form"
  lost its file-upload question (no API creates one) and one pricing question reads differently.
- Shared drive "DM Plans": the target admin info@i. is an organizer the source never had. Approving account 13
  removes it (lesson 116; previewed read-only: rohanbhandari@i. stays its organizer). Not approved yet.

## 27 Dec 2026: chirag's "Infinex Sales&Cost" Sheet (lessons 149-153)

- The catch-up's in-place re-import of the edited Sheet cut a merge, froze rows and lost cell formats. The repair put
  the structure back (lesson 149), then rewrote the cells from the original (lessons 150-151) and the check was fixed
  to stop misreading the padding (lesson 153). Parity gate: PARITY, 3 of 3, at 4:43 pm NPT; #968 and #969 resolved.
- Three repair backups (".Repair backup - Infinex Sales&Cost") are in chirag@i.'s Drive, made at 4:04, 4:06 and
  4:26 pm NPT. Only the first holds the copy as it was before the rewrites. Deleting them waits for the operator.
- Automatic repairs were paused 4:08 pm (a rewrite loop, lesson 151) and turned back on at 4:45 pm once fixed.

## 28-30 Dec 2026: catch-ups

- Every half hour since 30 Dec, 3:22 pm NPT, on the operator's word (every 4 hours before), by Bitport's own schedule
  (lesson 215). A quiet one takes about 5 minutes with its check. One that takes longer than half an hour is followed by the
  next at once; two never overlap. Each one so far ended clean.
- One more, on the operator's word, on 28 Dec at 1:28 pm NPT (lesson 197).
- Compared on 30 Dec at 3:27 pm NPT: all 3 people match. One accepted difference: the answer Sheet of a copied Form has one
  tab more, which Google adds.
- That Sheet (Rohan's "Requirement Collection Form (Responses)") was accepted without a look at its cells: its answers are
  all there, but its headings read black on dark purple, white in the old account. Bitport repairs it by itself once lesson
  219 is live, with a backup in Rohan's new Drive.
- 30 Dec, 3:52 pm NPT: the first catch-up with a new ordinary email since they run every half hour. One press, 1 email
  imported, 11 minutes with its check (25-40 before); all 3 match.
- Compared on 29 Dec at 1:34 pm NPT: all 3 people match.

## Before the domain switch (read-only check, 27 Dec 2026)

- Signatures: Google shows none for the 3 people on either side. A named signature is invisible to the API, so ask
  each person; one they used must be set again.
- Outside apps signed into with Google: OpenAI (1 person) and an "Untitled project" (1 person) to ask about. Who
  signs back in can't be read until the new Workspace grants admin.reports.audit.readonly (operator's go).
- DNS: infinexcreation.com has MX, SPF and DKIM; no DMARC record. After the switch, generate and start DKIM in the
  new Workspace's Admin console and publish the new key.
- No groups or aliases on either side. Nothing has to be recorded on the day: Bitport sees the change in Google itself.
- 31 Dec, 3:52 am NPT: one catch-up failed because the server's Wi-Fi was down. Bitport opened the old Workspace's Admin
  console by mistake and got no further than Google's own warning page; nothing was changed there (lesson 220). The next one,
  half an hour later, and all 15 up to 11:28 am ended 3 of 3.
- 31 Dec, 11:58 am NPT: Bitport gave Rohan's "Requirement Collection Form (Responses)" its look back by itself (lesson 219), with
  a backup in Rohan's Drive. One link in it, to an uploaded file (cell K2), became plain text; the address is right. The checks
  read 2 of 3 until lesson 223 was live.
- 31 Dec, 7:03 pm NPT: lessons 220 to 232 went live. Bitport put that link back by itself, and the first catch-up after it read
  3 of 3 at 7:28 pm, 0 differences. The two "Copy of Requirement Collection Form" in Rohan's new Drive are in the Trash. That
  catch-up named two of Rohan's Forms as edited in the old account, which is wrong (lesson 233): nothing has to be done there.
- Google Chat is not migrated, and nothing is lost: on 30 Dec each of the 3 had one conversation in the old Workspace, with an
  app, 7 messages in all (read-only count, lesson 218).

## The day of the switch (rehearsed on copies, 29 Dec 2026, lesson 206)

- Ask first who sold the old Workspace. Google lets the new Workspace have the domain within a day or two, but up to seven
  days later if the old account was bought from a reseller. Emails to infinexcreation.com have nowhere to go meanwhile.
- Old Workspace: another domain (say old.infinexcreation.com) becomes the main one, all 3 people get an address on it, then
  infinexcreation.com is removed. New Workspace: add it, make it the main domain, then click "Give everyone their address" on
  the migration's page (lesson 208; tried read-only on 29 Dec: it finds the 3 and has the permissions it needs).
- Bitport looks every ten minutes, follows each half, waits until all 3 have their new address, and runs a last catch-up
  after each half. Both orders were played through on copies of its records: all 314 migrated items kept their person.
