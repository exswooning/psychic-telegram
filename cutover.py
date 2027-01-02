"""
cutover.py -- the checklists before and after a domain switch (the cutover assistant on the Migration page). Read-only.

Before a switch, once something has migrated: does everything match, the groups, what only its owner can migrate (Google deletes
a site with its domain, lesson 286), whose signature has to be saved by hand, which apps people sign into with Google, the mail
DNS of the domain that moves, and what to do on the day. Both lists carry
a message for the people whose signature Google cannot show Bitport; the operator sends it, Bitport never does.

A switch (domain_rename.py: the client moved its domain to the new Workspace) ends a migration. What is left:

  1. the final Delta -- it starts by itself (domain_rename.owe_final_run, then the API's sweep): owed, running, done
  2. every address on the domain: does it reach someone in the new Workspace (switch_addresses.py, lesson 208); and who
     still sends from their old account: those emails are only there, and the final Delta is over (designzgenius's
     info@ sent 4 in ten days and nothing noticed, lesson 194)
  3. mail DNS for the domain the new Workspace now carries: MX at Google, SPF, DKIM, DMARC (mail_dns.assess)
  4. each person's signature on their NEW primary address. The final Delta carries the old account's default
     signature; a named one with the defaults on "No signature" is invisible to Google's API (designzgenius,
     lesson 92), so a signature blank on both sides is a question for the person, never a pass
  5. the apps people signed into with Google, from both audit logs (third_party_scan.py): who has not signed back in
  6. approval -- the operator's click on the final report page, never automatic

Without an administrator in the old Workspace (each person signed in for themselves) nobody at Bitport's end can do or see
what one could: whoever runs the old Workspace is asked to let the domain go, each person looks up their own apps, and once the
old accounts are closed there is nothing left to fetch or to compare (lesson 283).

Items 2-5 read Google and are saved (logs/reports/<account>/cutover-latest.json): the API's domain-rename sweep
checks once the final Delta has finished, then daily until approval, and "Check again" on the page checks on demand.
Items 1 and 6 are read live each time the page asks.

  python cutover.py --account-id 11
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import control_plane_db as cpdb
import mail_dns
from pagination import next_page_token

HERE = Path(__file__).resolve().parent
OK, WAITING, ACTION, ERROR, UNKNOWN = "ok", "waiting", "action", "error", "unknown"
_DNS_STATUS = {mail_dns.OK: OK, mail_dns.WARN: ACTION, mail_dns.STOP: ERROR, mail_dns.UNKNOWN: UNKNOWN}
NOT_CHECKED = {"status": UNKNOWN, "detail": "Not checked yet.", "rows": []}
RECHECK_HOURS = 24      # people go on using an old account for days: info@'s first email from it came five days after
SENT_MAX = 50           # enough to act on; each one found is looked up in the new mailbox


def _path(account_id: int) -> Path:
    return HERE / "logs" / "reports" / str(account_id) / "cutover-latest.json"


def _before_path(account_id: int) -> Path:
    return _path(account_id).with_name("cutover-before.json")


def _worst(statuses) -> str:
    s = set(statuses)
    return next((x for x in (ERROR, ACTION, UNKNOWN, WAITING) if x in s), OK)


def switch(account_id: int) -> dict | None:
    """The account's domain switch: {recordedAt, appliedAt (None until every side is applied), sides, waitsFor}. waitsFor:
    the domain the old Workspace has given up and the new one, still on a name under it, has not taken yet."""
    try:
        with cpdb.ro() as c:
            rows = c.execute("SELECT side, from_domain, to_domain, recorded_at, applied_at FROM domain_renames "
                             "WHERE account_id=? ORDER BY id", (account_id,)).fetchall()
    except sqlite3.OperationalError:      # an install before migration 018
        return None
    if not rows:
        return None
    applied, sides = [r["applied_at"] for r in rows if r["applied_at"]], {}
    for r in rows:      # a side renamed twice: what it was called first, and now
        sides[r["side"]] = {"from": sides.get(r["side"], {}).get("from") or r["from_domain"], "to": r["to_domain"]}
    freed = "" if "target" in sides else sides["source"]["from"]
    waits = freed if freed and (_config(account_id)["domain"] or "").endswith("." + freed) else None
    return {"recordedAt": max(r["recorded_at"] for r in rows),
            "appliedAt": max(applied) if len(applied) == len(rows) and not waits else None,
            "sides": sides, "waitsFor": waits}


def _config(account_id: int) -> dict:
    with cpdb.ro() as c:
        rows = c.execute("SELECT side, domain, admin_email, db_path FROM tenant_configs WHERE account_id=?",
                         (account_id,)).fetchall()
    return {"domain": next((r["domain"] for r in rows if r["side"] == "target"), None),
            "admin": next((r["admin_email"] for r in rows if r["side"] == "target"), None),
            "source": next((r["domain"] for r in rows if r["side"] == "source"), None),
            "db_path": next((r["db_path"] for r in rows if r["db_path"]), None)}


def _alone(account_id: int) -> tuple:
    """(the Settings of a migration whose old Workspace has no administrator, else None; nobody can be read there any more)."""
    import domain_rename
    import user_signin
    st = domain_rename._alone(account_id)
    return st, bool(st) and user_signin.over(st)


def _stamp(when: datetime) -> str:
    """The control plane's own time format (run_events.at), so due() compares like with like."""
    return when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def final_delta(account_id: int, since: str, db_path: str | None) -> dict:
    """How the final Delta ended: the first one after the switch that exited 0, else the newest one started. Reading
    only the first kept the page on "run a Delta again" after a second had succeeded (lesson 158)."""
    import domain_rename
    if db_path and os.path.exists(domain_rename._final_path(db_path, account_id)):
        return {"status": WAITING, "detail": "It starts by itself within ten minutes, once nothing else of this "
                                             "migration is running."}
    with cpdb.ro() as c:
        s = f = None
        for row in c.execute("SELECT id, pid, at FROM run_events WHERE account_id=? AND job_name='delta' "
                             "AND event='started' AND at>=? ORDER BY id", (account_id, since)).fetchall():
            s, f = row, c.execute("SELECT at, rc, detail FROM run_events WHERE account_id=? AND job_name='delta' "
                                  "AND event='finished' AND COALESCE(pid,-1)=COALESCE(?,-1) AND id>? ORDER BY id "
                                  "LIMIT 1", (account_id, row["pid"], row["id"])).fetchone()
            if f and f["rc"] == 0:
                break
    if not (f and f["rc"] == 0) and _alone(account_id)[1]:
        import run_watch
        last = run_watch.last_full_run(account_id)
        return {"status": UNKNOWN, "at": _stamp(last) if last else since, "detail":
                "Nobody's sign-in to the old Workspace works any more, so there is none. If the old accounts still exist, have "
                "everyone open their sign-in link again (Get started, Sign-ins), then start a catch-up of everything on the Migrate "
                "tab. Otherwise, what arrived there after the last catch-up stays behind"}
    if not s:
        return {"status": ERROR, "detail": "It has not started. Start a catch-up of everything on the Migrate tab."}
    if not f:
        return {"status": WAITING, "detail": "Running now.", "at": s["at"]}
    if f["rc"] == 0:
        return {"status": OK, "detail": "Finished.", "at": f["at"]}
    if f["rc"] is None:      # the observer saw the process gone (designzgenius's final Delta, 17 Dec 2026)
        return {"status": UNKNOWN, "detail": f"It ended, but not how: {f['detail'] or 'no exit code was recorded'}. "
                                             "Read the end of its log.", "at": f["at"]}
    return {"status": ERROR, "detail": f"It stopped with a problem (code {f['rc']}). Read its log, then start a "
                                       "catch-up again on the Migrate tab.", "at": f["at"]}


def dns(domain: str, lookup=mail_dns.dig) -> dict:
    rows = [{"label": r["title"], "status": _DNS_STATUS[r["level"]], "detail": r["detail"]}
            for r in mail_dns.assess(domain, lookup)]
    bad = [r["label"] for r in rows if r["status"] != OK]
    return {"status": _worst(r["status"] for r in rows),
            "detail": f"To fix where the domain is managed: {'; '.join(bad)}." if bad else
                      "All right for Google (MX, SPF, DKIM and DMARC).", "rows": rows}


def first_passwords(auth, pairs) -> dict:
    """Who has never opened their new account: an account that Bitport made has a password nobody knows."""
    try:
        people, token, seen = {}, None, set()
        directory = auth.directory("target")
        while True:
            r = directory.users().list(customer="my_customer", maxResults=500, pageToken=token).execute(num_retries=3)
            people.update({a.lower(): u for u in r.get("users", []) for a in (u["primaryEmail"], *u.get("aliases", []))})
            token = next_page_token(r, token, seen, "Directory users")
            if not token:
                break
    except Exception as exc:      # noqa: BLE001 - not read is never "everybody"
        return {"status": UNKNOWN, "detail": f"The new Workspace's people could not be read: {str(exc)[:160]}", "rows": []}
    # Google writes 1970 for an account nobody has signed in to.
    never = [t for _, t in pairs if t.lower() in people and str(people[t.lower()].get("lastLoginTime") or "1970").startswith("1970")]
    if not never:
        return {"status": OK, "detail": "Everybody has signed in to their new account at least once.", "rows": []}
    return {"status": ACTION, "rows": [{"label": t, "status": ACTION, "detail": "Has never signed in to it."} for t in never],
            "detail": f"{len(never)} of {len(pairs)} {'person has' if len(pairs) == 1 else 'people have'} never opened their new account, "
                      "and a password from the old Workspace does not open it. Give each of them a first one before the switch: in the "
                      "new Workspace, admin.google.com, Directory, Users, the person, Reset password, with \"Ask for a password "
                      "change at the next sign-in\" ticked. Tell it to them yourself: Bitport writes to nobody."}


def _send_as(svc) -> list[dict]:
    return svc.users().settings().sendAs().list(userId="me").execute().get("sendAs", [])


def _signed(entry: dict) -> bool:
    return bool((entry.get("signature") or "").strip())


def _signature(auth, src: str, tgt: str) -> tuple[str, str]:
    try:
        have = _send_as(auth.target_gmail(tgt))
    except Exception as exc:      # noqa: BLE001 - named per person, never a pass
        return UNKNOWN, f"The new mailbox could not be read: {str(exc)[:160]}"
    primary = next((e for e in have if e.get("isPrimary")), {})
    new = primary.get("sendAsEmail") or tgt
    if _signed(primary):
        return OK, f"Set on {new}"
    elsewhere = [e.get("sendAsEmail") for e in have if not e.get("isPrimary") and _signed(e)]
    if elsewhere:
        return ACTION, f"Set on {', '.join(elsewhere)}, not on the new address {new}. In Gmail's settings, choose it there too."
    try:
        old = any(_signed(e) for e in _send_as(auth.source_gmail(src)) if e.get("isPrimary"))
    except PermissionError:      # without an administrator, and their own sign-in there has ended: only they know
        old = False
    except Exception as exc:      # noqa: BLE001
        return UNKNOWN, f"None on {new}, and the old mailbox could not be read: {str(exc)[:120]}"
    if old:
        return ERROR, ("The old mailbox has one, the new one has none. A catch-up of Gmail brings it, if Bitport may "
                       "change Gmail settings in both Workspaces.")
    # A named signature with the defaults on "No signature" is invisible to Google's API (designzgenius, lesson 92).
    return ACTION, "Google shows Bitport no signature here. Ask whether they use one: only they can bring it over."


def signatures(auth, pairs) -> dict:
    rows = []
    for src, tgt in pairs:
        st, why = _signature(auth, src, tgt)
        rows.append({"label": tgt, "status": st, "detail": why})
    n = {s: sum(r["status"] == s for r in rows) for s in (OK, ACTION, ERROR, UNKNOWN)}
    said = [f"{n[OK]} set", f"{n[ERROR]} not there yet", f"{n[ACTION]} to ask about", f"{n[UNKNOWN]} not read"]
    return {"status": _worst(r["status"] for r in rows) if rows else OK,
            "detail": ", ".join(s for s in said if not s.startswith("0 ")) or "There is none to compare.", "rows": rows}


def groups(auth, db, settings) -> dict | None:
    """Each group of the old Workspace beside its copy: a catch-up brings who is new, never takes anyone out (lesson 224).
    None when there are no groups. Without an administrator nobody can say that (lesson 308)."""
    from tenant_verify import TenantCheck
    try:
        found = TenantCheck(auth, db, settings).groups()
    except Exception as exc:      # noqa: BLE001 - not read is never "the same"
        return {"status": UNKNOWN, "detail": f"They could not be read: {str(exc)[:160]}", "rows": []}
    n, differ = found["compared"], found["differenceCount"]
    unseen = ("Google shows Bitport a group only when somebody who signed in is in it and may see who else is. Compare with the "
              "client's own list of groups: after the switch, emails to one that is not in the new Workspace come back."
              if getattr(settings, "source_auth", "admin") == "user" else "")
    if not n:
        return {"status": UNKNOWN, "rows": [], "detail": f"No group was seen. {unseen}"} if unseen else None
    return {"status": ACTION, "rows": [{"label": d["item"], "status": ACTION, "detail": "; ".join(d["diffs"]) + "."}
                                       for d in found["differences"]],
            "detail": (f"{differ} of {n} {'differs' if differ == 1 else 'differ'} from the old Workspace. Bitport takes nobody "
                       "out of a group: whoever is only in the new one has left the old one, or was added since." if differ else
                       f"{'The one group is' if n == 1 else f'All {n} are'} in the new Workspace with the same people.")
                      + " Who may write to a group is not migrated: for each one that gets emails from outside, such as sales@, "
                        "check in the new Workspace (admin.google.com, Directory, Groups) that people outside may write to it."
                      + (f" {unseen}" if unseen else "")}


def not_signed_in(settings) -> dict:
    """Without an administrator in the old Workspace: whose account there Bitport cannot read. Nothing more of theirs is migrated,
    and the switch may close it for good. Mailboxes such as info@ are forgotten first (lesson 287)."""
    import user_signin

    def why(r):
        return ("Google no longer accepts their sign-in, so nothing new of theirs is migrated." if r["again"] else
                "Has an account in the old Workspace and never signed in." if not r["signedIn"] else
                "" if r["status"] else "Signed in, and not in the migration yet: \"Migrate them too\" on the list of sign-ins takes "
                                       "them in.")
    people, known = user_signin.everybody(settings, fresh=True)
    rows = [{"label": r["user"], "status": ACTION, "detail": said} for r in people if (said := why(r))]
    return {"status": ACTION if rows else OK if known else UNKNOWN, "rows": rows, "detail": " ".join(s for s in (
        "The switch may close their old account for good. Send each of them their link from the list of sign-ins, unless the client "
        "does not need the account." if rows else "",
        "Google does not show Bitport who else has an account in the old Workspace. Compare the list of sign-ins with the client's "
        "own list of people, and of mailboxes such as info@." if not known else
        "" if rows else "Everybody with an account in the old Workspace has signed in. Accounts that are switched off there do not "
                        "show.") if s)}


def by_hand(db, domain: str) -> dict | None:
    """What stayed in the old Workspace because Google hands it to nobody but its owner (config.BY_HAND). It goes with the old
    account, and a Google Site sooner: "If you remove a domain, any sites built in that domain are permanently deleted" (Google's
    page on removing a domain, read 1 Jan 2027; lesson 286). None when there is none."""
    from config import BY_HAND
    found = Counter((who, one) for who, said in db.conn.execute(
        "SELECT source_user, error_message FROM audit_log WHERE item_type='file' AND status='SKIPPED_UNEXPORTABLE' ORDER BY source_user")
        for _, _, one, _ in BY_HAND.values() if f"no API can copy {one}:" in (said or ""))
    if not found:
        return None
    todo = {one: what for _, _, one, what in BY_HAND.values()}
    site = BY_HAND["application/vnd.google-apps.site"][2]
    return {"status": ACTION, "rows": [{"label": who if n == 1 else f"{who} ({n})", "status": ACTION,
                                        "detail": f"{one[0].upper()}{one[1:]}. {todo[one][0].upper()}{todo[one][1:]}."}
                                       for (who, one), n in found.items()],
            "detail": "Google lets only its owner migrate what is named here, while the old account still opens." + (
                f" Sites come first: Google deletes them for good as soon as {domain} is removed from the old Workspace."
                if any(one == site for _, one in found) else "")}


def _only_in_old(auth, src: str, tgt: str, after: int) -> list[int]:
    """When each email was sent from `src` since `after` (epoch seconds) that `tgt` does not have, in milliseconds."""
    old, new = auth.source_gmail(src).users().messages(), auth.target_gmail(tgt).users().messages()
    out = []
    for m in old.list(userId="me", q=f"in:sent after:{after}", maxResults=SENT_MAX).execute().get("messages", []):
        got = old.get(userId="me", id=m["id"], format="metadata", metadataHeaders=["Message-ID"]).execute()
        mid = next((h["value"] for h in got.get("payload", {}).get("headers", []) if h["name"].lower() == "message-id"), "")
        mid = mid.strip("<> ")
        if not mid or not new.list(userId="me", q=f"rfc822msgid:{mid}", includeSpamTrash=True).execute().get("messages"):
            out.append(int(got["internalDate"]))
    return out


def old_accounts(auth, pairs, since: str) -> dict:
    """Who has sent from their old account since the switch, counting only what the new mailbox lacks: it clears once a
    catch-up has migrated it. Named by the old address, the one they are reading."""
    after = int(datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp())
    rows, first = [], None
    for src, tgt in pairs:
        try:
            only = _only_in_old(auth, src, tgt, after)
        except Exception as exc:      # noqa: BLE001 - named per person, never a pass
            rows.append({"label": src, "status": UNKNOWN, "detail": f"A mailbox could not be read: {str(exc)[:160]}"})
            continue
        if not only:
            rows.append({"label": src, "status": OK, "detail": "No email is only in the old account."})
            continue
        first = min([*only, *([first] if first else [])])
        n = f"{len(only)}{' or more' if len(only) >= SENT_MAX else ''}"
        rows.append({"label": src, "status": ACTION, "detail": (
            f"{n} email{'' if n == '1' else 's'} sent from the old account since the switch "
            f"{'is' if n == '1' else 'are'} only there, the last on "
            f"{datetime.fromtimestamp(max(only) / 1000, timezone.utc):%-d %b}.")})
    using, unread = (sum(r["status"] == s for r in rows) for s in (ACTION, UNKNOWN))
    people = f"of {len(rows)} {'person' if len(rows) == 1 else 'people'}"
    if using:
        days = min(90, (datetime.now(timezone.utc) - datetime.fromtimestamp(first / 1000, timezone.utc)).days + 2)
        detail = (f"{using} {people} still {'sends' if using == 1 else 'send'} from the old account. Once they are signed "
                  f"out of it everywhere, start a catch-up of the last {days} days on the Migrate tab, with Google's "
                  "import, to migrate those emails.")
    else:
        detail = f"{unread} {people} could not be read." if unread else "None since the switch that the new accounts do not already have."
    return {"status": _worst(r["status"] for r in rows), "detail": detail, "rows": rows}


def apps(events) -> dict:
    """events(side) -> the audit log's events for that side (third_party_scan._reports_events)."""
    import third_party_scan as tps
    try:
        used = tps.google_apps(events("source"))
    except Exception as exc:      # noqa: BLE001
        return {"status": UNKNOWN, "detail": f"The old Workspace's sign-in records could not be read: {str(exc)[:160]}",
                "rows": []}
    if not used:
        return {"status": OK, "detail": "Nobody signed into an app with Google in the last 180 days.", "rows": []}
    try:
        missing = tps.not_reconnected(used, tps.google_apps(events("target")))
        after = ""
    except Exception as exc:      # noqa: BLE001 - the list still stands; who signed back in is not known
        missing, after = None, (" Who has is not known: Bitport may not read the new Workspace's sign-in records "
                                f"(admin.reports.audit.readonly; {str(exc)[:120]}).")
    rows = []
    for person, names in tps.by_user(used).items():
        if missing is None:
            rows.append({"label": person, "status": ACTION, "detail": "Sign back in to " + ", ".join(names)})
        elif missing.get(person):
            rows.append({"label": person, "status": ACTION,
                         "detail": "Not signed back in yet: " + ", ".join(missing[person])})
        else:
            rows.append({"label": person, "status": OK, "detail": "Signed back in to " + ", ".join(names)})
    todo = sum(r["status"] != OK for r in rows)
    return {"status": ACTION if todo else OK, "rows": rows,
            "detail": f"{todo} of {len(rows)} {'person' if len(rows) == 1 else 'people'} still to sign back in." + after}


def own_apps(people: list[str], switched: bool) -> dict:
    """apps() and apps_before() without an administrator in the old Workspace: only one could see who signs into what with
    Google. Each person sees their own, before the switch."""
    return {"status": UNKNOWN if switched else ACTION, "rows": [], "message": {"to": people, "text": TRY_APPS if switched else LOOK_UP_APPS},
            "detail": "Only an administrator of the old Workspace could see " + (
                "which apps people used, so who still has to sign back in is not known. Ask everyone to try theirs." if switched else
                "them. Each person sees their own, so ask everyone to look before the switch.")}


SAVE_IT = """Hello,

Your email will soon change over to your new Google Workspace. If your emails end with a signature, please keep a copy of it before then:

1. Open Gmail on a computer, click the gear icon at the top right, then "See all settings".
2. On the "General" tab, scroll down to "Signature".
3. Copy your signature into a document and keep it.

After the change we will ask you to add it again. If you don't use a signature, there is nothing to do.

Thank you."""
ADD_IT = """Hello,

Your email has changed over to your new Google Workspace. If your emails used to end with a signature, please add it again:

1. Open Gmail on a computer, click the gear icon at the top right, then "See all settings".
2. On the "General" tab, scroll down to "Signature", click "Create new" and paste your signature.
3. Under "Signature defaults", choose it for new emails and for replies.
4. Click "Save Changes" at the bottom of the page.

If you don't use a signature, there is nothing to do.

Thank you."""


SIGN_OUT = """Hello,

Your email has changed over to your new Google Workspace, but some emails are still being sent from your old account. Please change over every computer and phone you use:

1. On a computer: open Gmail, click your picture at the top right and sign out. Sign in again with your usual email address and the password of your new account.
2. On a phone: open the Gmail app, tap your picture, then "Manage accounts on this device". Remove the old account and add your usual email address again.

Nothing you sent is lost: we will migrate those emails to your new account.

Thank you."""


LOOK_UP_APPS = """Hello,

Your email will soon change over to your new Google Workspace. If you use "Sign in with Google" on other websites or apps, please make sure before then that you can also get into them without it:

1. On a computer, open https://myaccount.google.com/linkedapps and check at the top right that it shows your work account.
2. Choose "Sign in with Google". You see every website and app you get into that way. If there are none, there is nothing to do.
3. In each one you still need, set a password, or check that it can send you a sign-in code by email.

After the change some of them may not recognise you when you press "Sign in with Google". You can then use the password or the code.

Thank you."""
TRY_APPS = """Hello,

Your email has changed over to your new Google Workspace. If you use "Sign in with Google" on other websites or apps, please try each of them once:

1. Press "Sign in with Google" there and choose your usual email address.
2. If it does not recognise you, or opens a new, empty account, sign out again. Then sign in with your email address and your password there, or have a code or a new password sent to you by email.
3. In the settings of that website or app, connect Google again.

If you cannot get into something you need, tell us which one it is.

Thank you."""


def reminder(found: dict, text: str) -> dict:
    """{"message": {to, text}} for the people who have something to do themselves, {} when there are none."""
    to = [r["label"] for r in found.get("rows", []) if r["status"] == ACTION]
    return {"message": {"to": to, "text": text}} if to else {}


def _migrated(account_id: int) -> bool:
    with cpdb.ro() as c:
        return c.execute("SELECT 1 FROM run_events WHERE account_id=? AND job_name IN ('migrate', 'delta') "
                         "AND event='finished' AND rc=0 LIMIT 1", (account_id,)).fetchone() is not None


def _parity(account_id: int) -> dict:
    try:
        g = json.loads(_path(account_id).with_name("parity-gate-latest.json").read_text())
    except (OSError, ValueError):
        return {"status": UNKNOWN, "detail": "Not checked yet. Run the final checks first."}
    import status_view
    ok, left = g.get("verdict") == "PARITY", (status_view._check(g) or {}).get("left") or []
    return {"status": OK if ok else ACTION, "at": g.get("asOf"),
            "detail": f"{g.get('usersAtParity')} of {g.get('users')} people match on both sides."
                      + ("" if ok else f"{' Still open: ' + '; '.join(k['title'] for k in left) + '.' if left else ''}"
                                       " Finish the rest before the switch.")}


def apps_before(events) -> dict:
    """Who signs into what with Google today. An app may know a person by their old Google account, not their address."""
    import third_party_scan as tps
    try:
        used = tps.by_user(tps.google_apps(events("source")))
    except Exception as exc:      # noqa: BLE001 - not read is never "nobody"
        return {"status": UNKNOWN, "detail": f"The old Workspace's sign-in records could not be read: {str(exc)[:160]}",
                "rows": []}
    if not used:
        return {"status": OK, "detail": "Nobody signed into an app with Google in the last 180 days.", "rows": []}
    return {"status": ACTION, "detail": "Before the switch, each person checks that they can also get in without "
                                        "Google: with a password or a code sent by email.",
            "rows": [{"label": who, "status": ACTION, "detail": ", ".join(names)} for who, names in used.items()]}


def _let_go(domain: str, alone: bool) -> list[str]:
    """How the old Workspace gives the domain up, in Google's order (its help pages on changing and removing a domain, read 29
    Dec 2026): it removes a domain only once no person, group or extra address uses it, and changes nobody's address by itself.
    `alone`: nobody here can sign in there as an administrator, so whoever runs it is asked (the same pages and Google's form
    for a domain still in use elsewhere, read 1 Jan 2027)."""
    if not alone:
        return ["In the old Workspace, sign in to admin.google.com as the admin. In Account, Domains, Manage domains, make "
                "another domain the main one. In Directory, give each person and group an address on that other domain, and "
                f"remove any extra address on {domain}. Then go back to Manage domains and remove {domain}."]
    return ["Tell everyone the day: from then on they use only their new account. Wait for one more catch-up, and for \"Everything "
            "matches\" above. Once the old accounts are closed, nothing more can be fetched from them.",
            f"Ask whoever runs the old Workspace, usually the company it was bought from, to let go of {domain}. In their "
            "admin.google.com, under Account, Domains, Manage domains, they make another domain the main one. Under Directory, they "
            f"give each person and group an address on it and remove any extra address on {domain}. Then they remove {domain}. Ask them "
            "to leave the accounts open for two more weeks, so that Bitport can still fetch what arrived last.",
            f"Google may not let them change the main domain, for example where they bought {domain} together with the Workspace. They "
            "then have to close the old Workspace instead.",
            "Nobody there answers? Tell Google with its form for a domain that is still in use, and it replies within two days: "
            "https://toolbox.googleapps.com/apps/recovery/domain_in_use"]


def _take(domain: str) -> list[str]:
    """How the new Workspace takes it, and what Bitport does then."""
    return [f"In the new Workspace, open Manage domains, add {domain} and make it the main domain.",
            f"Then click \"Give everyone their address\" below: it gives each person and group in the new Workspace their address on "
            f"{domain}. By hand it is one at a time, in Directory.",
            "Leave the rest to Bitport: it notices the change within about ten minutes, waits until everyone has their new "
            "address, and starts the last catch-up by itself, for whatever arrived since."]


def _noticed(account_id: int, step: str, title: str) -> list[dict]:
    """A standing notice of domain_rename's kind as a line of the list, while it is open."""
    with cpdb.ro() as c:
        row = c.execute("SELECT summary, last_seen_at FROM incidents WHERE fingerprint=? AND status IN ('open','acknowledged') "
                        "ORDER BY id DESC LIMIT 1", (f"domain-rename:{account_id}:{step}",)).fetchone()
    return [{"key": step, "title": title, "status": ACTION, "rows": [], "detail": row["summary"],
             "at": row["last_seen_at"]}] if row else []


def _people_left(account_id: int) -> list[dict]:
    """Who still has their old address while a switch is under way (domain_rename.auto_step)."""
    return _noticed(account_id, "people", "People still on their old address")


def before(account_id: int, domain: str | None) -> list[dict]:
    import switch_addresses
    alone = bool(_alone(account_id)[0])
    try:
        saved = json.loads(_before_path(account_id).read_text())
    except (OSError, ValueError):
        saved = {}
    sig = saved.get("signatures", NOT_CHECKED)
    return [
        {"key": "parity", "title": "Everything matches", "rows": [], **_parity(account_id)},
        *_noticed(account_id, "licences", "Who has no licence yet"),
        *([{"key": "signins", "title": "Who has not signed in", **(saved.get("signins") or NOT_CHECKED)}] if alone else []),
        switch_addresses.before(account_id, domain),
        *([{"key": "groups", "title": "Groups", **saved["groups"]}] if saved.get("groups") else []),
        *([{"key": "byHand", "title": "What only its owner can migrate", **saved["byHand"]}] if saved.get("byHand") else []),
        {"key": "passwords", "title": "First passwords", **(saved.get("passwords") or NOT_CHECKED)},
        {"key": "signatures", "title": "Email signatures", **sig, **reminder(sig, SAVE_IT)},
        {"key": "apps", "title": "Apps people sign into with Google", **saved.get("apps", NOT_CHECKED)},
        {"key": "dns", "title": f"Email settings of {domain} today", **saved.get("dns", NOT_CHECKED)},
        # Nothing records a switch by hand: domain_rename.watch sees it in Google and owes the last Delta (lesson 191).
        {"key": "day", "title": "On the day", "status": WAITING, "rows": [], **switch_addresses.action(account_id, domain),
         "detail": f"Once the old Workspace lets go of {domain}, Google can take up to two days before the new one can have "
                   "it, and up to seven if the old Workspace was bought from a reseller. Emails sent to it may not arrive "
                   "until then, so pick a quiet time.", "steps": [
             *_let_go(domain, alone), *_take(domain), "In the new Workspace, turn on email signing: Apps, Google Workspace, Gmail, Authenticate email (DKIM)."]}]


def approval(account_id: int) -> dict:
    import lifecycle
    s = lifecycle.state(account_id)
    if s.get("approved_at"):
        return {"status": OK, "detail": f"Approved by {s.get('approved_by')}.", "at": s["approved_at"]}
    return {"status": ACTION, "detail": "Once the client confirms all is well, approve it on the final report page. Bitport "
                                        f"then stops watching, and removes its own access {lifecycle.TEARDOWN_DAYS:g} days later."}


def view(account_id: int) -> dict:
    """What the Migration page shows: before a switch the list to prepare it (once something has migrated), then the
    list of what is left. Nothing once approved without one."""
    sw = switch(account_id)
    approved = approval(account_id)
    if not sw or (not sw["appliedAt"] and approved["status"] == OK):
        if approved["status"] == OK or not _migrated(account_id):
            return {"accountId": account_id, "switch": None}
        path = _before_path(account_id)
        return {"accountId": account_id, "switch": None, "items": before(account_id, _config(account_id)["source"]),
                "checkedAt": json.loads(path.read_text()).get("checkedAt") if path.exists() else None}
    import switch_addresses
    if sw["waitsFor"]:
        d = sw["waitsFor"]
        return {"accountId": account_id, "switch": sw, "items": [
            *_people_left(account_id),
            {"key": "switch", "title": "The domain switch is half done", "status": ACTION, "rows": [],
             **switch_addresses.action(account_id, d),
             "detail": f"The old Workspace now uses {sw['sides']['source']['to']}. The new one does not have {d} yet, and "
                       "emails sent to it may not arrive until it does. Done already? Google can take a while to show it.",
             "steps": [(f"Ask whoever runs the old Workspace whether {d} is still listed in their admin.google.com, under Account, "
                        "Domains, Manage domains. If it is, they remove it." if _alone(account_id)[0] else
                        f"In the old Workspace, open Account, Domains, Manage domains on admin.google.com. If {d} is still "
                        "listed there, remove it."), *_take(d)]}]}
    if not sw["appliedAt"]:
        return {"accountId": account_id, "switch": sw, "items": [
            *_people_left(account_id),
            {"key": "switch", "title": "Domain switch", "status": WAITING, "rows": [],
             **switch_addresses.action(account_id, switch_addresses.names(account_id)[0]),
             "detail": "Noticed. Bitport follows it once Google shows the change in both Workspaces."}]}
    cfg = _config(account_id)
    try:
        saved = json.loads(_path(account_id).read_text())
    except (OSError, ValueError):
        saved = {}
    domain = (sw["sides"].get("target") or {}).get("to") or cfg["domain"]
    sig, old = saved.get("signatures", NOT_CHECKED), saved.get("oldAccounts", NOT_CHECKED)
    over = _alone(account_id)[1]
    if over and "source" in sw["sides"]:      # its name may be one Bitport gave it (domain_rename.watch)
        sw["sides"]["source"]["to"] = "no longer open to Bitport"
    return {"accountId": account_id, "switch": sw, "checkedAt": saved.get("checkedAt"), "items": [
        {"key": "finalDelta", "title": "The last catch-up", "rows": [], **final_delta(account_id, sw["appliedAt"],
                                                                                      cfg["db_path"])},
        *switch_addresses.after(account_id, domain),
        *([] if over else [{"key": "oldAccounts", "title": "Emails sent from the old accounts", **old, **reminder(old, SIGN_OUT)}]),
        {"key": "dns", "title": f"Email settings of {domain}", **saved.get("dns", NOT_CHECKED)},
        {"key": "signatures", "title": "Email signatures on the new addresses", **sig, **reminder(sig, ADD_IT)},
        {"key": "apps", "title": "Apps people signed into with Google", **saved.get("apps", NOT_CHECKED)},
        {"key": "approval", "title": "Approval", "rows": [], **approved}]}


def check(account_id: int, *, settings=None, auth=None, events=None, lookup=mail_dns.dig) -> dict:
    """Read the old accounts, DNS, signatures and apps now and save them; then the page's view. Nothing while a recorded
    switch waits to be applied, nor before a switch when the page has no list."""
    sw = switch(account_id)
    if not view(account_id).get("items") or (sw and not sw["appliedAt"]):
        return view(account_id)
    if settings is None:
        from config import Settings
        settings = Settings(account_id=account_id)
    if auth is None:
        from auth import AuthManager
        auth = AuthManager(settings)
    if events is None:
        import third_party_scan
        events = lambda side: third_party_scan._reports_events(settings, side, 180)      # noqa: E731
    from db import MigrationDB, mail_account, not_there
    cfg = _config(account_id)
    db = MigrationDB(cfg["db_path"] or settings.db_path)
    try:      # people only (a group has no mailbox), each with the account their mail goes to (User map)
        pairs = [(r["source_email"], mail_account(db, r["source_email"], r["target_email"]))
                 for r in db.all_identities() if r["entity_type"] == "user" and r["target_email"]]
        off = not_there(db.conn)
        mailboxes = [p for p in pairs if (p[0], "gmail") not in off]      # the others have no signature there, and send nothing from it
        in_groups = None if sw or not settings.migrate_groups else groups(auth, db, settings)
        left = None if sw else by_hand(db, cfg["source"] or settings.source_domain)
    finally:
        db.close()
    if sw:
        domain = (sw["sides"].get("target") or {}).get("to") or cfg["domain"] or settings.target_domain
    else:
        domain = cfg["source"] or settings.source_domain
    found, (alone, over) = signatures(auth, mailboxes), _alone(account_id)
    if not sw:      # people still work in the old Workspace: name them, and write to them, by the address they use
        found["rows"] = [{**r, "label": src} for (src, _), r in zip(mailboxes, found["rows"])]
    saved = {"checkedAt": _stamp(datetime.now(timezone.utc)), "dns": dns(domain, lookup), "signatures": found, "groups": in_groups,
             "byHand": left, "signins": not_signed_in(settings) if alone and not sw else None,
             "passwords": None if sw else first_passwords(auth, pairs),
             "apps": own_apps([t if sw else s for s, t in pairs], bool(sw)) if alone else apps(events) if sw else apps_before(events)}
    import switch_addresses
    (switch_addresses.look if sw else switch_addresses.note)(account_id, settings=settings, auth=auth)
    if sw and not over:
        saved["oldAccounts"] = old_accounts(auth, mailboxes, sw["appliedAt"])
    path = _path(account_id) if sw else _before_path(account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=1))
    return view(account_id)


def due() -> list[int]:
    """Accounts whose final Delta has ended since the checklist was last read, or was read over a day ago: the sweep
    checks each once, then daily until it is approved."""
    try:
        with cpdb.ro() as c:
            ids = [r[0] for r in c.execute("SELECT DISTINCT account_id FROM domain_renames WHERE applied_at IS NOT NULL")]
    except sqlite3.OperationalError:
        return []
    out, day_ago = [], (datetime.now(timezone.utc) - timedelta(hours=RECHECK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    for aid in ids:
        v = view(aid)
        final = next((i for i in v.get("items", []) if i["key"] == "finalDelta"), {})
        approved = next((i for i in v.get("items", []) if i["key"] == "approval"), {}).get("status") == OK
        if not final.get("at") or final["status"] == WAITING or approved:
            continue
        if (v.get("checkedAt") or "") < max(final["at"], day_ago):
            out.append(aid)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--account-id", type=int, required=True)
    a = ap.parse_args(argv)
    v = check(a.account_id)
    if not v.get("items"):
        print("nothing migrated yet, or already approved")
        return 0
    for it in v["items"]:
        print(f"{it['status']:8} {it['title']}: {it['detail']}")
        for n, step in enumerate(it.get("steps", []), 1):
            print(f"           {n}. {step}")
        for r in it.get("rows", []):
            if r["status"] != OK:
                print(f"           {r['status']:8} {r['label']}: {r['detail']}")
        if it.get("message"):
            print(f"\nTo: {', '.join(it['message']['to'])}\n\n{it['message']['text']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
