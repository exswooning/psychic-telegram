# Restore from a backup into Google Workspace

Design note, 26 Dec 2026. Built in phases after it (see the end). It replaces GAM and GYB (Got Your Back) for
restores: Bitport does not call them and does not depend on them. They are references for behaviour only.

This is a restore feature. It does not change the 9 Dec 2026 decision to leave Takeout import out of the adminless
route. The target uses Bitport's usual domain-wide delegation; the backup's source system needs no access at all.

## 1. Inputs

- **A Google Takeout:** zip or tgz parts, split at 2-50 GB, usually under a top `Takeout/` folder.
- **An admin's Data Export or a Vault export:** per-person archives in a Cloud Storage bucket. Bitport reads the
  bucket with the target admin's delegated `devstorage.read_only`; to confirm against Google's current export pages
  before building.
- **Plain mailbox backups:** mbox, EML, EMLX, Maildir (including cPanel and Dovecot backups), PST, OST and MSG. Each
  can be alone or inside a zip, tar(.gz) or 7z.
- **Where they come from:** a resumable, chunked upload through the web UI, or a root-only folder on the box
  (`/var/lib/bitport/restore/<account>/`, 0700).

**The format is detected from its content, never its file name:**

| Format | How it is recognised |
|---|---|
| zip | `PK\x03\x04` |
| gzip | `1f 8b` |
| 7z | `37 7A BC AF 27 1C` |
| tar | `ustar` at byte 257 |
| PST and OST | `!BDN` |
| MSG | the OLE header `D0 CF 11 E0`, with `__substg1.0_` streams |
| mbox | a first line starting `From ` |
| EMLX | a byte count on the first line, then a message and a trailing plist |
| EML | RFC 822 headers |
| Maildir | a folder with `cur`, `new` and `tmp` |
| Calendar and contacts | `BEGIN:VCALENDAR` and `BEGIN:VCARD` |
| Takeout | a zip whose entries start with `Takeout/` |

**Archives are streamed, never unpacked whole.** `zipfile` and `tarfile` read one member at a time. A 7z needs
`py7zr` (LGPL-2.1; licence to confirm before shipping) or the `7z` program, one member at a time into a scratch folder.

**Disk:** the box has about 21 GB free. Before each part, Bitport checks free space against the part's size plus a
2 GB margin and refuses with the numbers. Each part is deleted once its restore is verified.

## 2. One reader per format, all giving the same thing

Each reader yields `Item(raw: bytes, folder: str, flags: {read, starred, draft, deleted, spam}, source_ref: str)`.
`source_ref` gives a part and an offset, for the report; it never holds content.

- **mbox:** the `mboxo` and `mboxrd` quoting (`>From ` lines unquoted under the right rule), read line by line.
  - **Takeout:** its `X-Gmail-Labels` header gives the labels.
  - **Thunderbird:** `X-Mozilla-Status` gives read and flagged.
  - **Apple Mail:** an `.mbox` folder holding an `mbox` file, plus `Status` and `X-Status` headers.
- **EML:** one message per file. The folder is the file's directory path inside the backup.
- **EMLX (Apple Mail):** the first line is a byte count. Read exactly that many bytes for the message, then parse the
  plist that follows for its flags (bit 0 read, bit 4 flagged).
- **Maildir:**
  - **Folders:** `cur` and `new`. A file in `new` is unread.
  - **Flags:** from the file name (`:2,` then `S` seen, `F` flagged, `D` draft, `T` trashed).
  - **Folder names:** Maildir++ folders `.Parent.Child` become `Parent/Child`.
  - **cPanel full backups:** `homedir/mail/<domain>/<user>/`, with one mailbox per account in the backup.
- **PST and OST:** `readpst` (Ubuntu `pst-utils`; GPL-2.0-or-later, confirmed from its man page), run as a separate
  program into a scratch folder: mail as EML per folder, contacts as vCard, calendar and tasks as iCalendar.
  - **Licences:** run as a program, its GPL licence doesn't bind Bitport's code. `libpff` is the alternative (licence
    to confirm before choosing it).
  - **OST:** an OST often has no readable content outside its own Outlook; named as "not readable", never guessed.
- **MSG (Outlook single message):** rebuild MIME from the property streams with `olefile` (BSD): headers from
  `PR_TRANSPORT_MESSAGE_HEADERS`, bodies, and attachments. `extract-msg` is the alternative (licence to confirm).

## 3. Mail into Gmail

- **The path:** Bitport's own path in `gmail_engine`: `messages.insert` with `internalDateSource='dateHeader'`.
  - **Not `messages.import`:** insert keeps the original date as the internal date and runs no spam scan and no
    filters, which is what a restore wants.
  - **What applies as for a migration:** the ledger, rate limiter, resume and count check. Each item is recorded
    under the restore's own source key.
- **Folders to labels:**
  - Inbox, Sent and Trash become `INBOX`, `SENT` and `TRASH`; Archive and "All mail" get no label.
  - Takeout's `X-Gmail-Labels` are used as they are, including `Starred`, `Unread`, `Important` and categories.
  - Nested folders become nested labels.
- **State:** unread becomes `UNREAD`, starred becomes `STARRED`, and drafts go through `drafts.create`.
- **Junk and Spam folders:** these go to a `Restored/Junk` label, never `SPAM`. Gmail deletes spam after 30 days,
  and a restore must not quietly lose mail.
- **Duplicates:** each message is keyed by its `Message-ID`, or a SHA-256 of its raw bytes when it has none (headers
  folded, the trailing newline removed). A rerun skips what was restored. A second copy inside the same backup gets
  the first one's labels added; it is named, not imported twice.
- **Too big or broken:** Gmail's limit is 150 MB per message (the `messages.import` reference; to confirm for
  `insert` before building). Every message too big or too broken to import is reported by folder, date and subject,
  never dropped silently.
- **Quota:** each insert costs Gmail quota units, and the rate limiter learns the per-person ceiling from the first
  refusal, as it does now.

## 4. Drive, from a Takeout

- **Upload:** Takeout gives Docs, Sheets and Slides as Office files. They are uploaded with conversion to Google
  formats, keeping the folder tree under a `Restored from Takeout <date>` folder. Other files are uploaded as they are.
- **What can't come back:** sharing, comments, version history, and Forms with their responses (Takeout gives a
  Form's responses as a Sheet at most). The report lists them.

## 5. Calendar and contacts

- **Calendar:** each `.ics` through `events.import`, which keeps iCalUID, so a rerun updates instead of duplicating.
  No guest is notified.
- **Contacts:** each `.vcf` through the People API (`createContact` in batches), with groups as contact groups.

## 6. Who it lands in

- **Mapping:** each backup, or each mailbox inside a multi-mailbox backup (cPanel, a PST per person), maps to a
  target person through the user map. It is confirmed in the UI before anything is written.
- **Access:** domain-wide delegation on the target only.

## 7. Checks

- **Counts:** each backup folder's count against its label on the target.
- **The report:** restored, skipped as already there, too big, broken, or not restorable, per folder, written as the
  Migration page's restore report.

## 8. Privacy

- **Storage:** archives and scratch folders are root-only (0700 folders, 0600 files).
- **Logs:** no message content, subject or address in logs. The report names subjects only on the operator's page.
- **Deletion:** each archive is deleted once its restore is verified.

## Build, in phases

1. Readers for mbox, EML, EMLX, Maildir and cPanel; one `restore.py` module (detection, streaming, mapping, insert
   through gmail_engine, count check, report); a command-line entry. Tests with small synthetic samples and the
   Gmail fake.
2. PST, OST and MSG. `readpst` needs `pst-utils` on the box (operator's go); tests use its converted output.
3. The rest of a Takeout: Drive, calendar `.ics` and contacts `.vcf`.
4. "Restore from a backup" on the Migration page: resumable upload, the mapping, progress and the report.

## Questions for the operator

1. Which real backup is first, and into which tenant? No live writes on designz (11) or infinex (13) without a go.
2. Uploads through the web UI, a folder on the box, or both?
3. May `pst-utils` be installed on the box?

## Sources

- Gmail API `messages.import` (150 MB, 25 quota units): https://developers.google.com/gmail/api/reference/rest/v1/users.messages/import
- readpst licence: https://man.archlinux.org/man/extra/libpst/readpst.1.en
