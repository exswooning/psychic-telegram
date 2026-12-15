# Adminless source: each user signs in (SOURCE_AUTH=user)

For a source tenant whose admin is kept by a vendor, or personal accounts. Built 9 Dec 2026 (265f62a), tested live on
a. -> b. with p137@a (not an admin). Not deployed. Operator: work it only where it cannot touch account 5's run.

## Through the UI (14 Dec 2026, ff49967; not deployed yet)

- Migration detail > "Source has no admin?": upload the source org's OAuth client JSON (Web, Internal; redirect URI
  ending in `/api/v2/signin/callback`). Its presence in the account's keys folder makes the account adminless
  (config: SOURCE_AUTH=user per account).
- The Sign-ins card then lists everyone who should and did sign in, copies a link per person or one for everyone,
  and "Check they still work" names a withdrawn sign-in. Bitport never emails the links.
- The link is `<origin>/api/v2/signin?account=N`, served by the API (public, like login). The origin is the client's
  redirect URI host, or BITPORT_SIGNIN_ORIGIN.
- Public address (15 Dec 2026, operator enabled Funnel): `https://l3novo.tail085751.ts.net/api/v2/signin`, Tailscale
  Funnel on l3novo for that path ONLY (`tailscale funnel --bg --set-path /api/v2/signin http://127.0.0.1:8090/api/v2/signin`).
  Checked from the internet: /api/v2/signin and its /callback reach the API; /, /app, /api/v2/status and every other
  path get Tailscale's own 404. Off: `tailscale funnel --https=443 off`. A client's sign-in app needs the redirect URI
  `https://l3novo.tail085751.ts.net/api/v2/signin/callback`.

## How it works

- Each source user opens one link (`user_signin.py serve`), signs in, presses Allow. Bitport keeps that user's token
  (mode 0600 beside the account's keys) and reads only that user's data with it. The target is written by its admin's
  delegation, as always.
- The users are the ones who signed in (`list_domain_users`). Passes that need the source admin are off
  (`config.USER_AUTH_OFF`): SSO, groups, Chat, rooms, shared contacts, Keep, form links. The source delegation audit
  is skipped (`scope_guard.audit`).
- Mail: the engine moves all of it (the DMS needs the source admin's approval of Google's app): an exception to the
  split rule that the operator must allow per migration. Throughput is the box's upload.

## Measured (p137@a in OU /noadmin-test on a.; kept for later tests)

| Vendor setting | Result |
|---|---|
| Google Cloud, Takeout and all 64 additional services OFF | no effect |
| A service OFF (Tasks) | its API answers 404: that data cannot move |
| Drive sharing outside OFF (receiving off) | server-side copy refused (shareInNotPermitted); falls back to download_upload by itself, 0 failed |
| Sharing outside OFF, receiving ON | joins the staging drive, copy refused (insufficientParentPermissions); same fallback |
| Third-party apps "Don't allow", internal apps trusted | Internal app still works |
| Internal apps not trusted | "Access blocked: admin needs to review" (400 access_not_configured); existing tokens revoked at once |
| Gmail delegates | readable only with delegation: never moved |

Link flip (TRANSFER_MODE=link_flip) works adminless: the source user's token publishes and restores, the TARGET user
copies, so the copy is charged to the target's daily allowance, not the source's. Sharing comes back owner-only. But
every flip bumps the SOURCE file's modifiedTime to the flip time (a re-flipped file carries it to the copy). Fixed
(link_transfer: the time is saved with the ACL backup and put back after the restore); not deployed.

## Proven end to end (p137@a -> p251@b, only p137's sign-in for the source, 9 Dec 2026)

- Drive: all 204 files + 6 folders by server-side copy, 0 failed; the folder tree rebuilt.
- Mail (engine mode): 378 emails; all 6 link emails that point at p137's own files and folders rewritten to b.'s
  copies (checked in the delivered bytes). Links to files of users who never signed in stay pointing at a.
- Sharing: a reader grant to a colleague on a.(p138@a) re-created on the copy as p138@b reader.
- Split mail cannot work adminless (no DMS, and one unresolvable link holds the whole mailbox): `config` now forces
  engine mode for SOURCE_AUTH=user. A user token also hits Gmail's per-user rate limit in the split scan.
- Rule learned the hard way: a test that writes to the source (a grant, a flip) is seen by a running migration's
  source guard and stops it -- the guard stopped account 5's DMS delta at 18:47 UTC. Write to a source only when no
  migration of it is open.

## The 100-user cap (Google's documentation)

- An External app that is not verified is capped at 100 new users that grant sensitive or restricted scopes (Gmail
  and Drive are restricted), **over the lifetime of the Cloud project**; it cannot be reset, and a user revoking does
  not free a slot. Exhausting it can disable sign-in for the app.
- The cap belongs to the **project that hosts the app**, not to a tenant. A different project (in any tenant) has its
  own 100. Many projects to dodge the cap is the kind of use Google may act against; verification (plus a yearly CASA
  assessment for Gmail/Drive) removes the cap.
- **Internal** apps have no cap and no warning screen, but only serve users of the org that owns the project.

## Consumer mode (personal Gmail -> Workspace): design, not built

- App: a Bitport-owned External app (Internal is impossible: a gmail.com user has no org). Unverified: warning screen,
  100 users per project; refresh tokens of a Testing-status app expire after 7 days, so publish it (In production).
- Sign-in: no `hd` hint and no domain check; the token's own address is the identity. Users are mapped by a list the
  operator uploads (personal address -> target address); a sign-in by an address not on the list is refused.
- What moves: Gmail (all mail by the engine), Drive (My Drive; no shared drives), Calendar, Contacts, Tasks. Server-side
  copy cross-org from a consumer account into a Workspace staging drive: unknown, test first; download_upload works.
- Test only with a throwaway gmail.com account the operator supplies; never the operator's own.

## Live test through the UI (15 Dec 2026, account 12: a. -> b., p137 only)

p137 signed in through the link (localhost:8765 forward to the API); the run started from the API the UI calls.
Moved by the person's own sign-in: Drive 210/210, mail 386 (0 missing), calendar 65/65, contacts 25/25, tasks 20/20
identical. Not moved without an admin, by design: Keep, Chat, groups, the directory profile and photo.
Six gaps found and fixed (lessons 61-66): split-mail default (now engine), readiness asked for an admin, the source
manifest and the check asked for the directory, Keep re-enabled when chosen, and engine mail never looked for an
existing copy (384 duplicates on b., deleted; the rerun adopted all 384). Left by the test setup, not Bitport: 6
emails whose Drive links point to colleagues' files (rewritten by account 5's ledger, unknown to this one) and 2
calendar shares with colleagues who never signed in (p206, c09). In a real run every person signs in, so both map.
