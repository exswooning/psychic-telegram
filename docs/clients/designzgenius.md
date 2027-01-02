# designzgenius (Bitport account 11): state as of 22 Dec 2026

Real client. Read this before touching account 11; the binding rule is in memory
`client-jobs-before-box-wide-tests` (no restart, deploy or box-wide test while an account-11 job runs).

## The two Workspaces (after the operator's domain switch, 17 Dec)

| Side | Domain | Admin | People |
|---|---|---|---|
| Old (source) | source.designzgenius.com | creative@source.designzgenius.com (no 2-Step Verification) | creative@, info@ |
| New (target) | designzgenius.com | info@designzgenius.com | creative@, info@ |

- The migration is finished: final Delta after the switch (17 Dec), 13 missing emails copied by hand (18 Dec, lesson 81).
- Bitport's own setup on the new Workspace was torn down 18 Dec (project wsmig-tgt-56615 deleted, lesson 82).
- The old Workspace's subscription was suspended for non-payment, then reactivated 21 Dec; its card
  still shows as declined (lesson 91). Everything only it held is now saved.

## Access Bitport holds now (remove on the operator's word)

Both grants are for Bitport's sandbox service account `target-sa@wsmig-tgt-94671`
(client ID 101008343632481500584, key `keys/5/target-sa.json` on the box), not a designz project:

- **Old Workspace, read-only:** gmail.readonly, contacts.other.readonly, contacts.readonly,
  admin.directory.user.readonly, admin.reports.audit.readonly.
- **New Workspace:** contacts, contacts.other.readonly, gmail.settings.basic, admin.directory.user.readonly,
  gmail.readonly (added 22 Dec for the email count).
- A dead grant for client 118106808594117404087 (the deleted project) is still on the old Workspace; harmless.
- BrowserOS (agent browser) is signed in as creative@source.designzgenius.com and info@designzgenius.com.
- No designz password is in the repo. On the box, root-only: both admin logins kept for teardown
  (`/etc/bitport/teardown/11-source.json`, `11-target.json`) and `/etc/bitport/clients/designzgenius-source.pw`
  (corrected 26 Dec; the 22 Dec note said none). The client should change both admins' passwords: both were sent in chat.

## Done for the customer's complaints (21 Dec)

- "Addresses missing when writing mail": Gmail's Other contacts copied as contacts, group
  "Other contacts (old account)": creative@ 2,070, info@ 1,853. Undo list: `logs/11/other-contacts-created-20261221.json` (box, root-only).
- "Signature blank": creative@'s named signature "Genius Designs" set on creative@designzgenius.com (lesson 92).
  info@ has none on the new side; whether the old info@ had one is unknown (needs that account's sign-in).
- Saved from the old side (box, root-only): `logs/11/source-snapshot-20261221.json`,
  `logs/11/creative-signature-genius-designs.html`.
- Sites the customer used with "Sign in with Google": pixelcut, magnific, chatgpt, unsplash, canva; the
  email-code route was sent; the reconnect notices now carry per-app links (reconnect_pack.py).

## Email counts, 22 Dec (counted per message, outside Trash and Spam)

| Mailbox | Old | New |
|---|---|---|
| creative@ | 16,533 | 16,552 (mail since the switch) |
| info@ | 7,687 | 7,719 (mail since the switch) |

info@'s 115 emails in the new Trash are the import's extra copies of its drafts, trashed by Bitport 11-15 Dec
(ledger status `TRASHED`, kind `dms_draft_duplicate`); every old draft is still a draft on the new side.

## Open

- Customer: DNS fixes in `designzgenius-dns-fixes.md` (SPF, DKIM, DMARC; DNS on Cloudflare); fix the declined card
  or let the old Workspace lapse; change both admin passwords.
- Google Chat was not migrated (it is, only when asked for) and may be left only in the old Workspace: ask whether the
  two people used it before that Workspace lapses. Bitport cannot look, its access there is removed (30 Dec, lesson 218).
- Operator: say when to remove the grants above and the BrowserOS sessions.

## 27 Dec 2026: emails whose Drive links still open the old Workspace (lesson 169)

- Read-only check of all 3,666 candidate emails, attached messages included: 12 emails (not the 14 first counted)
  link to a file that has a copy here. 143 were rewritten earlier. That check wrote nothing.
- Source ids, creative@: 1821f48708de1abe 195d590a1f464417 195d74b9c8014eec 19daaaa8d74160e6 19db91fdc1f6b423
- Source ids, info@: 16a0548887c574d0 18c5330c802beab3 18c571cbbafc751c 18c57c64e89f495a 195d74bd4cc9afa4
  19daaaa8c1f3686e 19db91fdda32ef44
- Replaced 27 Dec, 9:22 pm NPT, on the operator's yes: 12 of 12, each read back with one live copy whose links open
  the new Workspace's files; the 12 old copies are permanently deleted (the old Workspace still has the originals).
  https://mail.google.com/ was added to client 101008343632481500584 on designzgenius.com for this and removed right
  after; the entry is back to its five permissions.

## 28 Dec 2026: the old Workspace is still being used (read-only check, headers only)
- info@ sent 4 emails from the old mailbox after the switch (22 Dec, 23 Dec twice, 27 Dec). They existed only there, and replies to them still
  go there; none had come in by 28 Dec, 8:40 am NPT. creative@ sent nothing from the old one. OpenAI mail also still goes to both old addresses.
- Migrated 28 Dec, 11:39 am NPT, on the operator's yes: 4 of 4 in the new Sent folder, content, date and label checked, one copy each
  (new mailbox 7,737 -> 7,741). Source ids: 1a29c34472d8c3f8 1a2a1b6a8a4c4893 1a2a2070ee24e44e 1a2b5ec0ad81723d. gmail.insert was added to
  client 101008343632481500584 on designzgenius.com for about 3 minutes and removed; Google refuses it again and the entry is back to its
  five permissions. Anything info@ sends from the old mailbox after 27 Dec, 10:59 am NPT needs the same again.
- New mailboxes: creative@ 16,757 emails, info@ 7,736; mail is arriving; no bounces in 7 days on either side.
- DNS unchanged: SPF still without Google, no DKIM key, no DMARC. Google mails the old admin "Pooled storage limit exceeded" daily.
- Bitport's 7 alerts for account 11 dated from 11 to 25 Dec and were all settled; closed on 29 Dec. #959 (source refuses every read) was Bitport's own removed access, not an outage.
