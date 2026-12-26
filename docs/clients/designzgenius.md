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
  or let the old Workspace lapse (nothing left only there); change both admin passwords.
- Operator: say when to remove the grants above and the BrowserOS sessions.
