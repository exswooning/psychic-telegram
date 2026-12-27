# Mail from cPanel or other IMAP hosts into Google Workspace (design note)

27 Dec 2026, feature list item 8. Design only: build after the operator's go. Checked against Google's page
"Import email from an IMAP account" (last updated 17 Dec 2026). Lesson 138's manual chain (GoDaddy -> Thunderbird ->
a cPanel mailbox -> the target) ends with this hop.

## The route: Google's data import tool, IMAP source

What the Admin console offers today:

- **Who and where:** a super administrator, Admin console > Data > Data import & export > Data import > IMAP >
  Import. `dms_migrate.py` already drives this tool for a Google source; after the first step the steps are the same
  (upload the map, settings, start, read the status, delta import).
- **Step 1:** the IMAP server address (for cPanel, usually `mail.<client domain>`), then Test connection. The page
  names no port, security or server-type setting, and no admin or master login.
- **Step 2, the map file:** columns `Source ImapUser`, `Source ImapPassword`, `TargetGUser`. Under 128 MB, **at most
  100 users per import**, one IMAP mailbox to one Workspace user. "You need to provide each user's IMAP password";
  some servers need an app-specific password instead.
- **Step 3, settings:** a start date, whether to import deleted and spam mail, and folders to leave out
  (`Travel/Asia` for a subfolder).
- **Then:** Google reads the IMAP host itself. The mail never crosses the box, so its 0.9 MB/s upload does not limit
  it. Status shows emails discovered, imported, skipped and failed, and a delta import brings mail that arrived later.
- **Limits:** one import at a time per target ("You can't start a new import until you exit a completed import"). It
  adds a client ID with domain-wide delegation for Data Import on the target, as the Google source does.
- **What moves:** mail, with folders as labels. Google's page does not say whether read and starred carry over; the
  first test import settles it. Contacts, calendars, filters and signatures do not move. A cPanel webmail address book
  exported as vCard goes through the backup-restore `.vcf` reader (`docs/tasks/backup-restore.md`).

## What each person must supply

Their mailbox password: Google's tool has no admin login. Three ways, chosen per client by the operator.

1. **Each person types it once** on a Bitport page, like the adminless sign-in link. Bitport tries an IMAP login with
   it before keeping it. Nothing changes for the person, but every person has to act.
2. **Temporary passwords on cutover day.** With the client's cPanel login, Bitport lists the mailboxes and their sizes
   (cPanel UAPI `Email::list_pops_with_disk`), sets a random password on each (`Email::passwd_pop`) and imports. Nobody
   has to act, but every phone and mail app on those mailboxes stops working until the person uses the new password
   or moves to Google. Only on the operator's word, per client.
3. **A master login on the host** (Dovecot `user*master`). This needs the server's root (WHM), so it is usually the
   hosting company, not the client, and Google's page does not mention it. It needs a test before it is offered.

## What Bitport checks before a run

- **The host:** the name resolves, port 993 answers with TLS and a certificate valid for the name, and one supplied
  login works.
- **Each person:** the login works (IMAP `LOGIN`, then `LOGOUT`; nothing is read), plus the size and message count of
  each folder (`STATUS`) for the count check afterwards.
- **The target:** each person's account exists, has a licence and has storage room for the mailbox.
- **Google's limit:** more than 100 people are split into imports of 100, run one after another.

A check that cannot be made reads as unknown, never as a pass, as in `mail_dns.py`.

## How passwords are kept and deleted

- **Where:** root-only on the box (`/etc/bitport/imap/<account>/`), like the adminless Google tokens and the admin
  logins. Never in the repo, the ledger, a log or the UI.
- **The map file:** written just before the upload and deleted right after. Google keeps its copy with the import
  until the import is exited ("Exit and delete import").
- **At approval:** deleted, with the rest of the migration's keys, at teardown. Temporary passwords (option 2) are
  handed to the people or reset by the client.

## Checks after, and catch-ups

- **Count check:** per folder, IMAP `STATUS` on the host against the label's count on the target, the same shape as
  the backup-restore check. A short folder is named with its gap.
- **Catch-ups:** the tool's delta import, run by the catch-up schedule (`catch_up.py`) until the domain's MX moves to
  Google.

## Another way: Bitport's own IMAP reader

The backup-restore design produces each message's bytes, folder and flags from a backup. An IMAP reader (`imaplib`,
standard library) can feed the same restore path into Gmail, keeping the ledger, the duplicate check, read and
starred, and the count check, with no 100-person limit. Every byte then crosses the box's line, though: about 3 GB an
hour, so days for a 200 GB host.

**Recommendation:** Google's tool for the bulk; Bitport's reader for small hosts, for mail the tool refuses, and for
the per-folder check.

## Build, after the go

1. The pre-flight above, and the per-person password page (option 1).
2. `dms_migrate.py`'s IMAP source: the server step and the three-column map, in imports of 100.
3. The per-folder count check.
4. Catch-ups through the delta import.

## Questions for the operator

1. Which client is first, and does it have the cPanel login or only mailbox passwords?
2. Which password route: people type their own (option 1), or temporary passwords on cutover day (option 2)?
3. May the password page be public on the box's Funnel, as `/api/v2/signin` is?
