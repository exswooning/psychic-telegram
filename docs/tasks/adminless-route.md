# Adminless source: each user signs in (SOURCE_AUTH=user)

For a source tenant whose admin is kept by a vendor, or personal accounts. Built 9 Dec 2026 (265f62a), tested live on
a. -> b. with p137@a (not an admin). Not deployed. Operator: work it only where it cannot touch account 5's run.

## Through the UI (14 Dec 2026; to the end since 31 Dec, lesson 234)

- **Get started** > "No, they don't", then: the new Workspace is connected; the sign-in file is made and uploaded; the
  people click their link; Bitport makes the list of people by itself; Start. In Full, a migration's page has the same
  steps under "Source has no admin?".
- **The sign-in file** is the OAuth client of an app in a Google Cloud project (Web application). Best: **Internal**, in
  a project made with any work account of the old organisation (no warning, no limit; that account needs 2-Step
  Verification). Else **External** in the operator's own Google account, published ("In production"): each person gets
  Google's "hasn't verified this app" warning, and one project is good for 100 people in all. Not tried yet.
  The page gives the steps in the words on Google's buttons, and a copy of them for the client.
- It must hold Bitport's return address (`user_signin.return_address`: BITPORT_SIGNIN_ORIGIN or BITPORT_CLIENT_ORIGIN,
  then `/api/v2/signin/callback`). Google gives the file only once, so a file without the address is refused at the upload.
- **The old domain** is asked with the file, for no administrator's sign-in tells it. Only its people can sign in; a
  personal Google account on a work address is refused in plain words, for it is not in the Workspace.
- The file in the account's keys folder makes the account adminless (config: SOURCE_AUTH=user per account). An account
  whose old Workspace an administrator connected refuses it.
- **Google's services** (Gmail, Drive, Calendar, Contacts, Tasks, Docs, Sheets, Slides, Forms, Groups) must be on in the
  app's project. Bitport asks each one as somebody who signed in (`readiness.app_services`) and names what is off, with
  the page that switches it on: on the page when somebody new signs in, and before the start.
- The Sign-ins card lists who signed in, and "Check they still work" names a sign-in Google no longer accepts. Whoever
  signs in after the list was made is offered there: added before the start, migrated with one click after it (an account
  takes a licence). Bitport never emails the links; the page has the message to send.
- **Who has not signed in** stands there too, each with their own link, where the old Workspace shows its directory to apps: it is
  read as somebody who allowed it at their sign-in (`user_signin.everybody`, lesson 287). Where it does not, Google answers with an
  empty list and no error (measured on our own test Workspace), so the card says to compare the list with the client's own: people, and
  mailboxes such as info@. The list before the switch says the same.
- **When Google stops somebody at the sign-in** it says so on its own page and never sends them back, so Bitport cannot notice (lesson
  292). The message for the people says what to try, and to send a picture. At the foot of Google's page stands a code, and the card says
  for each what helps: `org_internal` another account was chosen; `disallowed_useragent` the link opened inside a chat app;
  `admin_policy_enforced` or `access_not_configured` the old Workspace keeps the app out: a file made with an account of the client's
  usually gets in (measured below), else only whoever runs that Workspace can let it in; `access_denied` the app is still in test mode;
  `policy_enforced` Google's Advanced Protection; `rate_limit_exceeded` too many people for now
  (https://support.google.com/accounts/answer/16668185, read 1 Jan 2027). So: try the link with one person first, best whoever made the file.
- **A sign-in that ends** (taken back, a new password, the app removed) is noticed before every run and once an hour
  (`user_signin.tried`, `oversight.watch_signins`, lesson 274). A notice names the person, with their link. Catch-ups leave
  them out and go on for everyone else, and go on with them by themselves once they signed in again. Everybody's at once is
  one notice, and no run starts until somebody can be read.
- The time a migration takes is shown once it runs: Google's import does not move this email, so its speed says nothing.
- **Nothing has to be started by hand afterwards** (lessons 275 to 281). A run of everything ends with a count, the full check of
  its people and the verdict; so does every catch-up, without the count. Get started asks how often what is new is brought over
  (every half hour unless somebody chooses Off). What only a person can end is on Home and the Simple page under "Needs you":
  who has to sign in again with their link, a deleted account, no free licence, a schedule nobody chose. A run that cannot
  start says why, once.
- **Before the switch** the list names who never opened their new account: Bitport's accounts have a password nobody knows. Nobody
  here can sign in to the old Workspace as its administrator, so it also says what to ask whoever runs it: to let go of the
  domain, and for the addresses Bitport cannot see. Where Google does not let them change the main domain, they close the old
  Workspace; where nobody answers, Google has a form. Two messages for the staff are about the apps they open with Google (283).
- **The switch** is seen by the sign-ins themselves: each renewal names its account as it is called now (`user_signin.tried`).
  Once nobody is on the domain any more, the old side has switched, and the rest goes as with an administrator: everybody's
  sign-in goes by their new address, and the last catch-up starts by itself. A link sent before it goes on working.
- **When the old accounts are closed first** nobody's sign-in works any more. Once the new Workspace has the domain, the old one
  goes by `old.<domain>` in Bitport, there is no last catch-up, and the last check's result stands: everything that arrived
  after the last catch-up stays behind. So: one more catch-up and "Everything matches" first, then the domain. If somebody can
  sign in again after all, Google's permanent id knows them, and the migration goes on.
- The link is `<origin>/api/v2/signin?account=N`, served by the API (public, like login).
- Public address (15 Dec 2026, operator enabled Funnel): `https://l3novo.tail085751.ts.net/api/v2/signin`, Tailscale
  Funnel on l3novo for that path ONLY (`tailscale funnel --bg --set-path /api/v2/signin http://127.0.0.1:8090/api/v2/signin`).
  Checked from the internet: /api/v2/signin and its /callback reach the API; /, /app, /api/v2/status and every other
  path get Tailscale's own 404. Off: `tailscale funnel --https=443 off`. A client's sign-in app needs the redirect URI
  `https://l3novo.tail085751.ts.net/api/v2/signin/callback`.

## How it works

- Each source user opens one link (`user_signin.py serve`), signs in, presses Allow. Bitport keeps that user's token
  (mode 0600 beside the account's keys) and reads only that user's data with it. The target is written by its admin's
  delegation, as always.
- **Accounts** in the new Workspace are made for who signed in and has none, under the name their own sign-in says, with a
  licence (lesson 271). Nobody else gets one. One that is deleted or switched off there is left alone and said.
- **Shared drives** (lesson 272): the old Workspace's own, each once, read as a signed-in member. Whose a drive is, is asked
  of its members (`shared_drives.ours`): a manager of the old domain makes it the client's. A partner's stays a partner's;
  files of it that people were working with are handled like any outsider's. While Google does not answer whose one is,
  nothing of it is touched and the next run asks again (lesson 306). A drive nobody who signed in may look into is
  named: once one of its managers signs in, the next catch-up migrates it. A drive nobody who signed in is in at all cannot
  be seen: ask the client which shared drives there are.
- **Groups** (lesson 308): each is read as somebody who signed in and is in it, at the start and once a day after it. Google leaves
  out, without a word, a group whose members that person may not see
  (https://docs.cloud.google.com/identity/docs/reference/rest/v1/groups.memberships/searchDirectGroups, read 2 Jan 2027), so
  one of a kind only its managers may look into is found once a manager of it signs in. Ask the client which groups there are,
  such as sales@: after the switch, emails to one that was never made come back. The list before the switch says so.
- **What outsiders share** reaches the new account at every catch-up, not at the first run alone (lesson 281): the same access,
  given in the person's name without an email, else a copy that follows its owner's edits.
- **Comments** keep their author's name (lesson 287). A newer one, brought by a catch-up, is posted by its author's own new
  account where that account can open the file. On a first run a file is shared only after its comments are written, so that Google
  tells nobody about them: a colleague's comment is then the owner's, as "[Name, date] text". That holds on both routes.
- **Who signs in later** is migrated by "Migrate them too" on the Sign-ins card. What the others wrote about their files follows: an
  email, a to-do note, a meeting, a comment or a Doc that names one opens its new copy from then on (lessons 317 to 320).
- **A licence for everybody**: whose new account has none is named under "Needs you" and waits; the next catch-up gives them a
  free one by itself and goes on with them (lesson 313).
- **What an old account does not have** (no licence there, or Drive, email, the calendar or the to-dos are switched off) is said once,
  and the rest of theirs is migrated. The same when nobody has it any more, which is how a subscription ends that nobody pays, one
  service after the other within hours (calendar and to-dos first, then email, on 2 Jan 2027):
  Google may cancel one that was suspended for more than 60 days, and its data can then be lost
  (https://knowledge.workspace.google.com/admin/billing/restore-a-suspended-subscription, read 2 Jan 2027). What was migrated
  stays, and once it is paid again the next catch-up reads what came in between (lessons 315, 316 and 325).
- **Who already works in the new account** may change anything there, and it stays as they made it. The check counts that apart
  from what the migration got wrong, so they read "Matches"; Status says how many items it was (lesson 326).
- **The mirror** reads what changed as the old Workspace's administrator, so it is refused here; "Keep the new Workspace up to
  date" is what there is.
- **The verdict** covers everything but the directory entry, which nobody can read there (`parity_gate.judged`, 273).
- The users are the ones who signed in (`list_domain_users`). Passes that need the source admin are off
  (`config.USER_AUTH_OFF`): SSO, rooms, shared contacts, Keep, form links. Groups and Chat are read as the people who
  signed in. The source delegation audit is skipped (`scope_guard.audit`).
- A share that ends in the old Workspace after the migration ends in the new one only when that colleague signed in too:
  only their own sign-in shows their account is still there. Otherwise the access stays and the check names it (lesson 246).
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
identical. Not moved without an admin, by design: Keep, the directory profile and photo; Chat and groups came the same day,
read as the people who are in them (2 groups with 63 members in the server's own logs).
Six gaps found and fixed (lessons 61-66): split-mail default (now engine), readiness asked for an admin, the source
manifest and the check asked for the directory, Keep re-enabled when chosen, and engine mail never looked for an
existing copy (384 duplicates on b., deleted; the rerun adopted all 384). Left by the test setup, not Bitport: 6
emails whose Drive links point to colleagues' files (rewritten by account 5's ledger, unknown to this one) and 2
calendar shares with colleagues who never signed in (p206, c09). In a real run every person signs in, so both map.
