"""
switch_addresses.py -- on a domain switch, every address on the domain reaches someone in the new Workspace.

Google changes nobody's address by itself, and lets a domain go only once no person, group or extra address (an alias)
uses it. So on the day an extra address is deleted in the old Workspace and nobody in the new one has it: emails to it
come back to the sender. Bitport migrates no aliases (scope.py) and said nothing about them. And every person and group had
to be given their address on the domain by hand (lesson 208).

  note  read-only: who has which address on the domain in the old Workspace, and the account or group in the new one it
        belongs to. Daily until a switch is recorded (the API's domain sweep) and with every check of the list
        (cutover.py). An address gone from the old Workspace stays noted for KEEP_DAYS: on the day they go there first.
  look  read-only: which of them nobody in the new Workspace has yet.
  give  the operator's click: each migrated person and group gets their own name on the domain (Google keeps the former
        address as an extra one), each extra address goes to whoever had it, and the admin comes last, because that is
        how Bitport notices the switch (domain_rename.watch). Nothing is deleted, or taken from anyone. A run of this
        migration is stopped first; the last catch-up after the switch covers it.

Without an administrator in the old Workspace nobody can list its addresses. Noted are those Bitport knows: who signed in, whoever
has an account in the new one (colleague_map), and the groups they are in; whoever runs the old one is asked for the rest (lesson 283).

Kept in logs/reports/<account>/addresses.json. The old Workspace is only ever read.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

from googleapiclient.errors import HttpError

import control_plane_db as cpdb
import cutover
import domain_rename
from pagination import next_page_token

KEEP_DAYS = 14      # Google can hold a freed domain for up to seven days before the new Workspace may have it
GIVE_SEC = 60       # ponytail: one address after another, a minute a click; a pool once a client has hundreds of people


def _file(account_id: int):
    return cutover._path(account_id).with_name("addresses.json")


def _load(account_id: int) -> dict:
    try:
        return json.loads(_file(account_id).read_text())
    except (OSError, ValueError):
        return {}


def _save(account_id: int, **changed) -> dict:
    saved, path = {**_load(account_id), **changed}, _file(account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=1))
    return saved


def _at(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _open(account_id: int, settings, auth):
    if settings is None:
        from config import Settings
        settings = Settings(account_id=account_id)
    if auth is None:
        from auth import AuthManager
        auth = AuthManager(settings)
    return settings, auth


def _homes(db_path: str) -> dict[str, str]:
    """{address in the old Workspace: its account or group in the new one}, as the migration maps them."""
    with cpdb.ro(db_path) as c:
        return {s.lower(): t.lower() for s, t in c.execute(
            "SELECT source_email, target_email FROM colleague_map "
            "UNION ALL SELECT source_email, target_email FROM identity_map WHERE entity_type IN ('user','left') "
            "AND COALESCE(target_email,'')<>'' "
            "UNION ALL SELECT source_id, target_id FROM id_mapping WHERE type='group' AND source_id LIKE '%@%'")}


def _known(settings, homes: dict) -> list[dict]:
    """_holders() of an old Workspace without an administrator, as far as Bitport knows it."""
    import oauth_store
    with cpdb.ro(settings.db_path) as c:
        groups = {s.lower() for s, in c.execute("SELECT source_id FROM id_mapping WHERE type='group'")}
    return [{"id": a, "main": a, "group": a in groups, "off": False, "addresses": [a]}
            for a in sorted({*homes, *oauth_store.signed_in(settings.user_token_dir)})]


def _holders(directory, what: str) -> list[dict]:
    """Every person ("users") or group ("groups") of a Workspace, with every address they answer to."""
    out, token, seen = [], None, set()
    while True:
        r = getattr(directory, what)().list(customer="my_customer", maxResults=200, pageToken=token).execute(num_retries=3)
        for x in r.get(what, []):
            main = (x.get("primaryEmail") or x.get("email") or "").lower()
            out.append({"id": x.get("id") or main, "main": main, "group": what == "groups",
                        "off": bool(x.get("suspended") or x.get("archived")),
                        "addresses": [main, *(a.lower() for a in x.get("aliases", []) + x.get("nonEditableAliases", []))]})
        token = next_page_token(r, token, seen, f"Directory {what}")
        if not token:
            return out


def note(account_id: int, *, settings=None, auth=None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    settings, auth = _open(account_id, settings, auth)
    domain, before, alone = settings.source_domain.lower(), _load(account_id), settings.source_auth == "user"
    try:
        homes, directory = _homes(settings.db_path), None if alone else auth.source_directory()
        holders = _known(settings, homes) if alone else _holders(directory, "users")
    except Exception as exc:      # noqa: BLE001 - said on the list, tried again tomorrow; what was noted stays
        return _save(account_id, triedAt=_at(now), error=str(exc)[:200])
    try:
        holders += [] if alone else _holders(directory, "groups")
        unread = ""
    except Exception as exc:      # noqa: BLE001 - no permission for groups: said, never "there are none"
        unread = str(exc)[:200]
    found, others = {}, Counter()
    for h in holders:
        home = next((homes[a] for a in h["addresses"] if a in homes), None)
        if h["off"] and not home:      # a suspended account nobody migrates: emails to it come back today already
            continue
        for a in h["addresses"]:
            dom = a.rpartition("@")[2]
            if dom == domain:
                found[a] = {"of": h["main"], "group": h["group"], "to": home, "seen": f"{now:%Y-%m-%d}"}
            elif not dom.endswith(("." + domain, ".test-google-a.com")):      # its own new name, Google's test address
                others[dom] += 1
    old_enough = f"{now - timedelta(days=KEEP_DAYS):%Y-%m-%d}"
    was = before.get("addresses") or {} if before.get("domain") == domain else {}
    kept = {a: n for a, n in was.items() if n["seen"] > old_enough}
    return _save(account_id, domain=domain, at=_at(now), triedAt=_at(now), error="", groupsUnread=unread, alone=alone,
                 others=dict(others), addresses={**kept, **found},
                 joined=[] if alone else _joined(account_id, was, found, before))      # a late sign-in: oversight.watch_signins


def _joined(account_id: int, was: dict, found: dict, before: dict) -> list[str]:
    """Who came into the old Workspace since an earlier look and is not in this migration: said once, on the day it is
    seen. Until 31 Dec 2026 only the list before a switch named them, which nobody opens for weeks (lesson 222). Who was
    left out from the start is nobody new, and a new group comes by itself (main._groups_due). Closed once they are
    migrated too, or gone."""
    out = {a for a, n in found.items() if a == n["of"] and not n["to"] and not n["group"]}
    new = sorted(out - set(was)) if was else []
    waiting = sorted(out & {*before.get("joined", []), *new})
    if new:
        domain_rename._incident(account_id, "joined", "Someone new in the old Workspace is not in this migration", (
            f"New there: {', '.join(waiting)}. What they have stays in "
            "the old Workspace until they are migrated too: on the User map page, connect each person to their account in the "
            "new Workspace, then start the migration again (it takes only who is not finished yet). If they should stay out, "
            "close this problem."))
    elif before.get("joined") and not waiting:
        domain_rename._close(account_id, ("joined",), "everyone new in the old Workspace is in the migration now, or gone")
    return waiting


def left_out(account_id: int, pairs: dict[str, str]) -> list[str]:
    """The people of the old Workspace, as last noted, whom `pairs` ({old address: new one}) does not migrate, for the User
    map. None once the domain has moved: the note names the addresses from before it. Without an administrator there is no
    list to note, and who signed in is who can be migrated."""
    from config import Settings
    st = Settings(account_id=account_id)
    if st.source_auth == "user":
        import oauth_store
        return [u for u in oauth_store.signed_in(st.user_token_dir) if u not in pairs]
    saved = _load(account_id)
    if not saved.get("at") or saved["domain"] != (cutover._config(account_id)["source"] or "").lower():
        return []
    return [a for a, n in sorted(saved["addresses"].items()) if a == n["of"] and not n["group"]
            and n["seen"] == saved["at"][:10] and a not in pairs and n["to"] not in pairs.values()]


def due(now: datetime | None = None) -> list[int]:
    """Migrations under way whose old Workspace was last read over a day ago. None once a switch is recorded: the list is
    what the old Workspace had before it."""
    day_ago = _at((now or datetime.now(timezone.utc)) - timedelta(days=1))
    return [a for a in domain_rename.watched_accounts()
            if (_load(a).get("triedAt") or "") < day_ago and cutover._migrated(a) and not cutover.switch(a)]


def names(account_id: int) -> tuple[str, str]:
    """(the domain that moves, what the new Workspace was called before it)."""
    cfg, sides = cutover._config(account_id), (cutover.switch(account_id) or {}).get("sides", {})
    return ((sides["source"]["from"] if "source" in sides else cfg["source"]) or "",
            (sides["target"]["from"] if "target" in sides else cfg["domain"]) or "")


def plan(domain: str, former: str, noted: dict, homes: set, holders: list[dict], admin: str) -> tuple[list[dict], list[str]]:
    """What the new Workspace still lacks: the addresses to give, in order, and those nobody can be given."""
    by = {a: h for h in holders for a in h["addresses"]}

    def step(address, h, main):
        return {"address": address, "id": h["id"], "who": h["main"], "group": h["group"], "main": main}
    first, last, extra, nobody = [], [], [], []
    for h in sorted(holders, key=lambda h: h["main"]):
        boss = admin in h["addresses"]
        if h["main"].endswith("@" + former) and (boss or homes.intersection(h["addresses"])):
            (last if boss else first).append(step(f"{h['main'].partition('@')[0]}@{domain}", h, True))
    have = {*by, *(s["address"] for s in first + last)}
    for a, n in sorted(noted.items()):
        if a in have:
            continue
        to = n["to"] or ""
        h = by.get(to) or by.get(to.replace("@" + former, "@" + domain))
        if h:
            extra.append(step(a, h, False))
        else:
            nobody.append(a)
    return first + extra + last, nobody


def _rows(steps: list[dict], nobody: list[str], unread: list[str], why: dict | None = None) -> list[dict]:
    return [{"address": s["address"], "can": True, "why": (why or {}).get(s["address"]) or (
        f"not given yet, {'the group' if s['group'] else 'their account'} there is still {s['who']}." if s["main"] else
        f"not given yet, it belongs to {s['who']}.")} for s in steps] + [
        {"address": a, "can": False, "why": "a group's address, and Bitport may not read groups in the new Workspace. Look there in "
                                            "Directory, Groups." if a in unread else
                                            "nobody in the new Workspace has it, so emails to it come back to the sender. Give it "
                                            "to someone there as an extra address, in Directory, Users."} for a in nobody]


def _lacking(account_id: int, settings, directory, groups) -> tuple[list[dict], list[str], list[str]]:
    """plan() for the account as Google has it now, and the noted addresses of groups nobody could look up."""
    domain, former = names(account_id)
    saved, holders, unread = _load(account_id), _holders(directory, "users"), []
    noted = saved.get("addresses", {}) if saved.get("domain") == domain else {}
    try:
        holders += _holders(groups(), "groups")
    except Exception:      # noqa: BLE001 - no permission for groups: named as not checked, never as there
        unread = [a for a, n in noted.items() if n["group"]]
    admin = (cutover._config(account_id)["admin"] or "").lower()
    return *plan(domain, former, noted, set(_homes(settings.db_path).values()), holders, admin), unread


def look(account_id: int, *, settings=None, auth=None) -> dict:
    settings, auth = _open(account_id, settings, auth)
    try:
        directory = auth.directory("target")
        left = _rows(*_lacking(account_id, settings, directory, lambda: directory))
    except Exception as exc:      # noqa: BLE001 - said on the list, never read as "everyone has theirs"
        return _save(account_id, lookError=str(exc)[:200])
    return _save(account_id, lookedAt=_at(datetime.now(timezone.utc)), left=left, lookError="")


def _has(what, key: str, s: dict) -> bool:
    try:
        return what.get(**{key: s["address"]}).execute(num_retries=3).get("id") == s["id"]
    except HttpError:
        return False


def _give_one(directory, s: dict) -> None:
    what, key = (directory.groups(), "groupKey") if s["group"] else (directory.users(), "userKey")
    if s["main"]:
        what.patch(**{key: s["id"], "body": {"email" if s["group"] else "primaryEmail": s["address"]}}).execute(num_retries=3)
        return
    try:
        what.aliases().insert(**{key: s["id"], "body": {"alias": s["address"]}}).execute(num_retries=3)
    except HttpError as exc:
        if exc.resp.status != 409 or not _has(what, key, s):      # 409 and theirs: this request's first answer was lost
            raise


def give(account_id: int, *, settings=None, auth=None, budget: float = GIVE_SEC) -> tuple[bool, str]:
    """(everything given, what happened, in words). Clicking again does only what is left."""
    import lifecycle
    if lifecycle.state(account_id).get("approved_at"):
        return False, "This migration is approved, so Bitport no longer changes anything in its Workspaces."
    domain, _ = names(account_id)
    if settings is None:
        from config import Settings
        settings = Settings(account_id=account_id)
    # By the admin's permanent id where it is known: their address changes here, or has just been changed by hand.
    settings.target_admin = domain_rename.admin_id(account_id, "target") or settings.target_admin
    settings, auth = _open(account_id, settings, auth)
    by_hand = " Or do it by hand: in the new Workspace, admin.google.com, Directory, Users."
    try:
        directory = {False: auth.directory("target", writable=True)}
        steps, *rest = _lacking(account_id, settings, directory[False], lambda: auth.directory("target", groups=True))
    except Exception as exc:      # noqa: BLE001 - nothing was changed yet
        return False, f"The new Workspace could not be read, so nothing was changed: {str(exc)[:200]}.{by_hand}"
    done, why, stopped, stop = [], {}, 0, time.monotonic() + budget
    for s in steps:
        if time.monotonic() > stop:
            break
        try:
            if s["group"] not in directory:
                directory[True] = auth.directory("target", groups=True)
            _give_one(directory[s["group"]], s)
            done.append(s["address"])
            if len(done) == 1:      # a run of this migration signs in with the addresses that are changing now
                stopped = domain_rename.stop_jobs(account_id, "everyone's address in the new Workspace is changing")
        except Exception as exc:      # noqa: BLE001 - said per address
            taken = getattr(getattr(exc, "resp", None), "status", None) == 409
            if not taken and not done:      # the domain is not there, or Bitport may not: the same for everyone
                return False, (f"Google refused the first address, {s['address']}, so nothing was changed. Is {domain} in the new "
                               f"Workspace, as a domain of its own, and confirmed there? Google's answer: {str(exc)[:200]}.{by_hand}")
            why[s["address"]] = ("someone else in the new Workspace has it already." if taken else
                                 f"Google refused it: {str(exc)[:160]}")
    left = [s for s in steps if s["address"] not in done]
    _save(account_id, lookedAt=_at(datetime.now(timezone.utc)), left=_rows(left, *rest, why), lookError="")
    said = [f"{len(done)} address{'' if len(done) == 1 else 'es'} given on {domain}." if done else ""]
    said += [f"{a}: {w}" for a, w in why.items()] + ([by_hand.strip()] if any("refused" in w for w in why.values()) else [])
    said += ["What was running for this migration was stopped: a last catch-up brings the rest."] if stopped else []
    waiting = len(left) - len(why)
    said += [f"{waiting} still to give: click again." if waiting else ""]
    if not steps:
        said = [f"Everyone in this migration already has their address on {domain}."]
    elif done and not left:
        said.append("Google can take ten minutes to use them everywhere, and up to a day for an extra address. Bitport goes on "
                    "by itself.")
    return not why, " ".join(x for x in said if x)


# -- on the checklist (cutover.py) ---------------------------------------------------------
def _n(n: int, one: str, many: str = "") -> str:
    return f"{n or 'no'} {one if n == 1 else many or one + 's'}"


def before(account_id: int, domain: str) -> dict:
    """The item before a switch: who uses the domain today, and what nobody would have after it."""
    saved = _load(account_id)
    item = {"key": "addresses", "title": f"Addresses on {domain}", "rows": []}
    if saved.get("domain") != domain or not saved.get("at"):
        why = f"The old Workspace could not be read: {saved['error']}" if saved.get("error") else "Not checked yet."
        return {**item, "status": cutover.UNKNOWN, "detail": why}
    noted = saved["addresses"]
    mains = Counter(n["group"] for a, n in noted.items() if a == n["of"])
    extra = len(noted) - sum(mains.values())
    rows = [{"label": a, "status": cutover.ACTION, "detail": "a group that is not in the new Workspace yet. A catch-up brings "
             "new groups once a day." if n["group"] else "not part of this migration, so nobody in the new Workspace would "
             "have it. Add them to the migration, or decide who gets the address."} for a, n in sorted(noted.items()) if not n["to"]]
    rows += [{"label": d, "status": cutover.ACTION, "detail": f"{_n(n, 'address', 'addresses')} in the old Workspace "
              f"{'is' if n == 1 else 'are'} on this domain. Bitport follows the switch of one domain only: switch this one by hand "
              "too, or emails to it stop with the old Workspace."} for d, n in sorted(saved["others"].items())]
    if saved["groupsUnread"]:
        rows.append({"label": "Groups", "status": cutover.UNKNOWN, "detail": "Bitport could not read them. Look in the old "
                     "Workspace, admin.google.com, Directory, Groups: each needs its address in the new one too."})
    people = _n(mains[False], 'person', 'people')
    if saved.get("alone"):
        rows.append({"label": "Any other address", "status": cutover.ACTION, "detail": "only an administrator of the old Workspace "
                     "sees them all: colleagues who never signed in, extra addresses and other groups. Ask whoever runs it for "
                     "the list, and give each one to somebody in the new Workspace, or emails to it come back to the sender."})
    return {**item, "rows": rows, "at": saved["at"], "status": cutover._worst([cutover.OK, *(r["status"] for r in rows)]),
            "detail": (f"Bitport knows of {people} and {_n(mains[True], 'group')}" if saved.get("alone") else
                       f"Used in the old Workspace by {people}, "
                       f"{'groups not read' if saved['groupsUnread'] else _n(mains[True], 'group')} and "
                       f"{_n(extra, 'extra address', 'extra addresses')}") + ". On the day, one click gives the same addresses in "
                      "the new one."}


def after(account_id: int, domain: str) -> list[dict]:
    """The item after a switch. None for a switch from before Bitport noted the addresses."""
    saved = _load(account_id)
    if saved.get("domain") != domain or not saved.get("addresses"):
        return []
    item = {"key": "addresses", "title": f"Addresses on {domain}", "rows": []}
    if saved.get("lookError") or "left" not in saved:
        said = {"detail": f"The new Workspace could not be read: {saved['lookError']}"} if saved.get("lookError") else {}
        return [{**item, **cutover.NOT_CHECKED, **said, **action(account_id, domain)}]
    left = [{"label": r["address"], "status": cutover.ACTION, "detail": r["why"]} for r in saved["left"]]
    n = len(saved["addresses"])
    return [{**item, "rows": left, "at": saved["lookedAt"], "status": cutover.ACTION if left else cutover.OK,
             "detail": f"{len(left)} of {n} {'has' if len(left) == 1 else 'have'} nobody in the new Workspace yet." if left else
                       f"{'It reaches' if n == 1 else f'All {n} reach'} someone in the new Workspace." + (
                           " Bitport knows of no others: those on the list from whoever ran the old Workspace are yours to check."
                           if saved.get("alone") else ""),
             **(action(account_id, domain) if any(r["can"] for r in saved["left"]) else {})}]


def action(account_id: int, domain: str) -> dict:
    """The button, and what it asks before it does anything."""
    saved = _load(account_id)
    names = sorted(a.partition("@")[0] for a, n in saved.get("addresses", {}).items() if n["to"]) if saved.get("domain") == domain else []
    who = f" ({', '.join(names[:10])}{f' and {len(names) - 10} more' if len(names) > 10 else ''})" if names else ""
    return {"action": {"label": "Give everyone their address", "ask": (
        f"In the new Workspace, every migrated person and group gets their address on {domain}{who}, and an extra address goes "
        "to whoever had it. From then on people sign in to the new Workspace with it, no longer with the one from before, which "
        f"keeps receiving emails. Nothing is deleted. Do this once the new Workspace has {domain}: until then Google refuses "
        "and nothing changes.")}}
