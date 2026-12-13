"""delta_mutate.py -- change a sandbox SOURCE across every service, keep a manifest, and check the target against it.

fableplan2 P5.7 (operator, 7 Dec 2026: "a full delta check"; "fuck with the delta runs as much as possible"):

    python delta_mutate.py --account-id 5 apply --users 30 --manifest m.json   # one round of every change kind
    python delta_mutate.py --account-id 5 chaos --minutes 30 --manifest m.json # random changes WHILE a delta runs
    python delta_mutate.py --account-id 5 check --manifest m.json              # every change, read on the target

Writes go to the SOURCE only, with the seeder's own key (the migration's is read-only there), and only to a declared
sandbox (never a protected or government domain: campaign_changes._guard). The source guard is told a writer is at
work (seed_sandbox._mark_writer), so its next look retakes the baseline instead of blaming Bitport. `check` only reads.

What `check` expects of a Delta: a new or changed item arrives as changed (name, folder, bytes, grants, labels, a new
link pointing at the target's copy); a DELETION is never carried (a Delta does not delete on the target; only the
Mirror proposes deletions, held for a person), so a deleted item is reported NAMED: still on the target, on purpose.
A change made during a run (chaos) may land only on the next Delta: run a quiet Delta after chaos, then check.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
GDOC = "application/vnd.google-apps.document"
FOLDER = "application/vnd.google-apps.folder"
NAMES = ("Δelta — résumé ✓ {t}.txt", "delta {t} with  two  spaces.txt", "delta {t} 日本語 名前.txt",
         "delta {t} " + "long-" * 30 + ".txt", "delta/{t}: slash & colon?.txt")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- the source side ----------------------------------------------------------------------------------------------

class Source:
    """Write clients for one source user, with the seeder's key."""

    def __init__(self, settings, user: str):
        from seed_loader import load_seed_sandbox
        ss = load_seed_sandbox()
        ss._use_own_key(settings)
        self.drive, self.gmail, self.cal = ss.build_services(settings, user)
        try:
            self.people, self.tasks = ss.build_people_tasks(settings, user)
        except Exception:      # noqa: BLE001 - contacts/tasks scopes may be missing: those kinds are skipped
            self.people = self.tasks = None
        self.user = user


def _owned_mapped(db, src: Source, kind: str = "file", plain: bool = True, n: int = 40) -> list[dict]:
    """Mapped items this user OWNS on the source, still there; plain = not Google-native."""
    out = []
    for (sid,) in db.conn.execute("SELECT source_id FROM id_mapping WHERE source_user=? AND type=? ORDER BY random() LIMIT ?",
                                  (src.user, kind, n)).fetchall():
        try:
            f = src.drive.files().get(fileId=sid, fields="id,name,mimeType,parents,trashed,ownedByMe,"
                                      "permissions(id,type,role,emailAddress)", supportsAllDrives=True).execute()
        except Exception:      # noqa: BLE001 - gone or unreadable: next
            continue
        if f.get("trashed") or not f.get("ownedByMe"):
            continue
        if plain and f["mimeType"].startswith("application/vnd.google-apps."):
            continue
        out.append(f)
    return out


def _upload(src: Source, name: str, text: str, parent: str | None = None, mime: str = "text/plain",
            as_mime: str | None = None) -> dict:
    from googleapiclient.http import MediaIoBaseUpload
    body = {"name": name, **({"parents": [parent]} if parent else {}), **({"mimeType": as_mime} if as_mime else {})}
    return src.drive.files().create(body=body, media_body=MediaIoBaseUpload(io.BytesIO(text.encode()), mimetype=mime),
                                    fields="id,name,md5Checksum,parents,mimeType").execute()


def _raw(user: str, tag: str, n: int, subject: str, body: str) -> tuple[str, str]:
    mid = f"<delta-{tag}-{n}-{user.split('@')[0]}@seed.test>"
    date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    raw = (f"From: Delta Sender <sender@example.test>\r\nTo: {user}\r\nSubject: {subject}\r\nMessage-ID: {mid}\r\n"
           f"Date: {date}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n")
    return mid, base64.urlsafe_b64encode(raw.encode()).decode()


# Each change: (source, db, tag, peer) -> manifest entry. `peer` is another sampled user, for sharing.
def drive_new_file(src, db, tag, peer):
    text = f"delta new file {tag} {random.random()}"
    f = _upload(src, random.choice(NAMES).format(t=tag), text)
    return {"service": "drive", "kind": "new_file", "sid": f["id"], "expect": {"name": f["name"], "md5": f["md5Checksum"]}}


def drive_new_folder(src, db, tag, peer):
    d = src.drive.files().create(body={"name": f"delta folder {tag}", "mimeType": FOLDER}, fields="id,name").execute()
    f = _upload(src, f"inside {tag}.txt", f"inside a new folder {tag}", parent=d["id"])
    return {"service": "drive", "kind": "new_folder_file", "sid": f["id"],
            "expect": {"name": f["name"], "md5": f["md5Checksum"], "parent_sid": d["id"]}}


def drive_edit_bytes(src, db, tag, peer):
    from googleapiclient.http import MediaIoBaseUpload
    f = (_owned_mapped(db, src) or [None])[0]
    if not f:
        return None
    text = f"edited on the source {tag} {random.random()}"
    out = src.drive.files().update(fileId=f["id"], media_body=MediaIoBaseUpload(io.BytesIO(text.encode()), mimetype=f["mimeType"]),
                                   fields="md5Checksum", supportsAllDrives=True).execute()
    return {"service": "drive", "kind": "edit_bytes", "sid": f["id"], "expect": {"md5": out["md5Checksum"]}}


def drive_rename(src, db, tag, peer):
    f = (_owned_mapped(db, src, plain=False) or [None])[0]
    if not f:
        return None
    name = random.choice(NAMES).format(t=tag)
    src.drive.files().update(fileId=f["id"], body={"name": name}, supportsAllDrives=True).execute()
    return {"service": "drive", "kind": "rename", "sid": f["id"], "expect": {"name": name}}


def drive_move(src, db, tag, peer):
    files = _owned_mapped(db, src, plain=False)
    folders = _owned_mapped(db, src, kind="folder", plain=False)
    f = files[0] if files else None
    to = next((d for d in folders if f and d["id"] not in (f.get("parents") or [])), None)
    if not (f and to):
        return None
    src.drive.files().update(fileId=f["id"], addParents=to["id"], removeParents=",".join(f.get("parents") or []),
                             supportsAllDrives=True).execute()
    return {"service": "drive", "kind": "move", "sid": f["id"], "expect": {"parent_sid": to["id"]}}


def drive_share_add(src, db, tag, peer):
    f = (_owned_mapped(db, src) or [None])[0]
    if not (f and peer):
        return None
    src.drive.permissions().create(fileId=f["id"], body={"type": "user", "role": "writer", "emailAddress": peer},
                                   sendNotificationEmail=False, supportsAllDrives=True).execute()
    return {"service": "drive", "kind": "share_add", "sid": f["id"], "expect": {"grantee": peer, "role": "writer"}}


def drive_share_remove(src, db, tag, peer):
    for f in _owned_mapped(db, src, plain=False):
        for p in f.get("permissions") or []:
            if p.get("type") == "user" and p.get("role") != "owner" and p.get("emailAddress"):
                src.drive.permissions().delete(fileId=f["id"], permissionId=p["id"], supportsAllDrives=True).execute()
                return {"service": "drive", "kind": "share_remove", "sid": f["id"], "expect": {"not_grantee": p["emailAddress"]}}
    return None


def drive_doc_edit(src, db, tag, peer):
    """A Google Doc's text replaced (Drive imports a text/plain upload into a native Doc)."""
    from googleapiclient.http import MediaIoBaseUpload
    docs = [f for f in _owned_mapped(db, src, plain=False) if f["mimeType"] == GDOC]
    if not docs:
        return None
    text = f"doc edited on the source {tag}"
    src.drive.files().update(fileId=docs[0]["id"], media_body=MediaIoBaseUpload(io.BytesIO(text.encode()), mimetype="text/plain"),
                             supportsAllDrives=True).execute()
    return {"service": "drive", "kind": "doc_edit", "sid": docs[0]["id"], "expect": {"text": text}}


def drive_delete(src, db, tag, peer):
    f = (_owned_mapped(db, src) or [None])[0]
    if not f:
        return None
    src.drive.files().delete(fileId=f["id"], supportsAllDrives=True).execute()
    return {"service": "drive", "kind": "delete", "sid": f["id"], "expect": {"deleted": True, "name": f["name"]}}


def mail_new(src, db, tag, peer):
    mid, raw = _raw(src.user, tag, random.randint(0, 10**6), f"delta new mail {tag}", f"plain new mail {tag}")
    src.gmail.users().messages().insert(userId="me", internalDateSource="dateHeader",
                                        body={"raw": raw, "labelIds": ["INBOX", "UNREAD"]}).execute()
    return {"service": "gmail", "kind": "new_mail", "message_id": mid, "expect": {}}


def mail_link_to_new_file(src, db, tag, peer):
    """A new Doc, then new mail linking it: the copy on the target must name the TARGET's Doc."""
    doc = _upload(src, f"delta linked doc {tag}", f"linked {tag}", as_mime=GDOC)
    url = f"https://docs.google.com/document/d/{doc['id']}/edit"
    mid, raw = _raw(src.user, tag, random.randint(0, 10**6), f"delta link {tag}", f"see {url}")
    src.gmail.users().messages().insert(userId="me", internalDateSource="dateHeader",
                                        body={"raw": raw, "labelIds": ["INBOX"]}).execute()
    return {"service": "gmail", "kind": "link_mail", "message_id": mid, "sid": doc["id"], "expect": {"links_to_sid": doc["id"]}}


def mail_label_add(src, db, tag, peer):
    msgs = src.gmail.users().messages().list(userId="me", maxResults=20, q="-in:trash -in:spam -in:draft").execute().get("messages", [])
    if not msgs:
        return None
    m = random.choice(msgs)
    name = f"Delta {tag}"
    have = {l["name"]: l["id"] for l in src.gmail.users().labels().list(userId="me").execute().get("labels", [])}
    lid = have.get(name) or src.gmail.users().labels().create(userId="me", body={"name": name}).execute()["id"]
    src.gmail.users().messages().modify(userId="me", id=m["id"], body={"addLabelIds": [lid, "STARRED"]}).execute()
    meta = src.gmail.users().messages().get(userId="me", id=m["id"], format="metadata", metadataHeaders=["Message-ID"]).execute()
    mid = next((h["value"] for h in meta["payload"].get("headers", []) if h["name"].lower() == "message-id"), None)
    if not mid:
        return None
    return {"service": "gmail", "kind": "label_add", "message_id": mid, "expect": {"labels": [name, "STARRED"]}}


def mail_trash(src, db, tag, peer):
    msgs = src.gmail.users().messages().list(userId="me", maxResults=20, q="-in:trash -in:spam -in:draft").execute().get("messages", [])
    if not msgs:
        return None
    m = random.choice(msgs)
    meta = src.gmail.users().messages().get(userId="me", id=m["id"], format="metadata", metadataHeaders=["Message-ID"]).execute()
    mid = next((h["value"] for h in meta["payload"].get("headers", []) if h["name"].lower() == "message-id"), None)
    src.gmail.users().messages().trash(userId="me", id=m["id"]).execute()
    return {"service": "gmail", "kind": "trash", "message_id": mid, "expect": {"deleted": True}} if mid else None


def cal_new(src, db, tag, peer):
    start = datetime.now(timezone.utc) + timedelta(days=random.randint(1, 60), hours=random.randint(0, 8))
    ev = src.cal.events().insert(calendarId="primary", body={
        "summary": f"delta event {tag}", "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(hours=1)).isoformat()},
        **({"attendees": [{"email": peer}]} if peer else {})}, sendUpdates="none").execute()
    return {"service": "calendar", "kind": "new_event", "sid": f"primary::{ev['id']}", "expect": {"summary": ev["summary"]}}


def _mapped_event(db, src):
    row = db.conn.execute("SELECT source_id FROM id_mapping WHERE source_user=? AND type='event' ORDER BY random() LIMIT 1",
                          (src.user,)).fetchone()
    return row[0].split("::", 1) if row and "::" in row[0] else None


def cal_edit(src, db, tag, peer):
    ce = _mapped_event(db, src)
    if not ce:
        return None
    summary = f"delta edited event {tag}"
    try:
        # A cancelled event is a deletion a Delta never carries: editing it judged 2 correct targets FAIL (a3, 12 Dec).
        if src.cal.events().get(calendarId=ce[0], eventId=ce[1]).execute().get("status") == "cancelled":
            return None
        src.cal.events().patch(calendarId=ce[0], eventId=ce[1], body={"summary": summary}, sendUpdates="none").execute()
    except Exception:      # noqa: BLE001 - not the organizer's copy, or gone: no change made
        return None
    return {"service": "calendar", "kind": "edit_event", "sid": "::".join(ce), "expect": {"summary": summary}}


def cal_delete(src, db, tag, peer):
    ce = _mapped_event(db, src)
    if not ce:
        return None
    try:
        src.cal.events().delete(calendarId=ce[0], eventId=ce[1], sendUpdates="none").execute()
    except Exception:      # noqa: BLE001
        return None
    return {"service": "calendar", "kind": "delete_event", "sid": "::".join(ce), "expect": {"deleted": True}}


def contact_new(src, db, tag, peer):
    if not src.people:
        return None
    p = src.people.people().createContact(body={"names": [{"givenName": "Delta", "familyName": tag}],
                                                "emailAddresses": [{"value": f"delta-{tag}@example.test"}]}).execute()
    return {"service": "contacts", "kind": "new_contact", "sid": p["resourceName"], "expect": {"family": tag}}


def contact_edit(src, db, tag, peer):
    if not src.people:
        return None
    row = db.conn.execute("SELECT source_id FROM id_mapping WHERE source_user=? AND type='contact' ORDER BY random() LIMIT 1",
                          (src.user,)).fetchone()
    if not row:
        return None
    try:
        p = src.people.people().get(resourceName=row[0], personFields="names,metadata").execute()
        src.people.people().updateContact(resourceName=row[0], updatePersonFields="names", body={
            "etag": p["etag"], "names": [{"givenName": "Edited", "familyName": tag}]}).execute()
    except Exception:      # noqa: BLE001
        return None
    return {"service": "contacts", "kind": "edit_contact", "sid": row[0], "expect": {"family": tag}}


def task_new(src, db, tag, peer):
    if not src.tasks:
        return None
    t = src.tasks.tasks().insert(tasklist="@default", body={"title": f"delta task {tag}"}).execute()
    return {"service": "tasks", "kind": "new_task", "sid": t["id"], "expect": {"title": t["title"]}}


CHANGES = [drive_new_file, drive_new_folder, drive_edit_bytes, drive_rename, drive_move, drive_share_add,
           drive_share_remove, drive_doc_edit, drive_delete, mail_new, mail_link_to_new_file, mail_label_add,
           mail_trash, cal_new, cal_edit, cal_delete, contact_new, contact_edit, task_new]


def sample_users(db, n: int) -> list[str]:
    users = [r[0] for r in db.conn.execute(
        "SELECT source_email FROM identity_map WHERE entity_type='user' ORDER BY source_email").fetchall()]
    if n >= len(users):
        return users
    step = len(users) / n
    return [users[int(i * step)] for i in range(n)]


def _do(change, settings, db, user, tag, peer, clients) -> dict:
    src = clients.get(user) or clients.setdefault(user, Source(settings, user))
    try:
        e = change(src, db, tag, peer)
    except Exception as exc:      # noqa: BLE001 - recorded, never stops the round
        return {"service": change.__name__.split("_")[0], "kind": change.__name__, "user": user, "at": now(),
                "error": str(exc)[:300]}
    if e is None:
        return {"service": change.__name__.split("_")[0], "kind": change.__name__, "user": user, "at": now(), "skipped": "nothing of that shape"}
    return {**e, "user": user, "at": now()}


def _guard_and_mark(settings) -> None:
    from campaign_changes import _guard
    _guard(f"x@{settings.source_domain}", settings.source_domain, "changes")
    from seed_loader import load_seed_sandbox
    load_seed_sandbox()._mark_writer(settings.source_domain)


def apply(settings, db, users: list[str], tag: str) -> list[dict]:
    _guard_and_mark(settings)
    out, clients = [], {}
    try:
        for i, u in enumerate(users):
            peer = users[(i + 1) % len(users)] if len(users) > 1 else None
            for ch in CHANGES:
                e = _do(ch, settings, db, u, f"{tag}-{i}", peer, clients)
                out.append(e)
                print(json.dumps(e, ensure_ascii=False)[:240], flush=True)
            _guard_and_mark(settings)      # per user, as chaos does: a writer that runs for minutes is marked as it goes
    finally:
        _guard_and_mark(settings)
    return out


def chaos(settings, db, users: list[str], tag: str, minutes: float, pause: float = 2.0) -> list[dict]:
    """Random changes for `minutes`, meant to run while a Delta does: edits under its feet."""
    _guard_and_mark(settings)
    out, clients, end, n = [], {}, time.time() + minutes * 60, 0
    try:
        while time.time() < end:
            u = random.choice(users)
            peer = random.choice([x for x in users if x != u] or [None])
            e = _do(random.choice(CHANGES), settings, db, u, f"{tag}-c{n}", peer, clients)
            out.append(e)
            print(json.dumps(e, ensure_ascii=False)[:240], flush=True)
            n += 1
            # The guard stands down only for the newest row's moment: a writer that runs for minutes marks again after every
            # change, and once more when it stops (a single mark at the start let the guard stop the run, 8 Dec: 156 writes).
            _guard_and_mark(settings)
            time.sleep(pause)
    finally:
        _guard_and_mark(settings)
    return out


# ---- the target side (read only) ----------------------------------------------------------------------------------

def _target_for(db, sid: str, types=("file", "folder")) -> str | None:
    marks = ",".join("?" for _ in types)
    row = db.conn.execute(f"SELECT target_id FROM id_mapping WHERE source_id=? AND type IN ({marks}) ORDER BY rowid DESC LIMIT 1",
                          (sid, *types)).fetchone()
    return row[0] if row else None


def check_entry(e: dict, auth, db) -> tuple[str, str]:
    """(PASS | FAIL | NAMED | SKIP, why) for one manifest entry."""
    if e.get("error") or e.get("skipped"):
        return "SKIP", e.get("error") or e.get("skipped")
    tgt_user = db.resolve_identity(e["user"]) or e["user"]
    x = e.get("expect") or {}
    svc = e["service"]
    if svc == "drive":
        tid = _target_for(db, e["sid"])
        if x.get("deleted"):
            return ("NAMED", f"deleted on the source, still on the target ({tid}) as a Delta never deletes") if tid else \
                   ("NAMED", "deleted on the source; it had no copy")
        if not tid:
            return "FAIL", "no copy on the target"
        d = auth.target_drive(tgt_user)
        f = d.files().get(fileId=tid, fields="id,name,parents,md5Checksum,trashed,permissions(emailAddress,role)",
                          supportsAllDrives=True).execute()
        if f.get("trashed"):
            return "FAIL", "the copy is in the trash"
        if "name" in x and f["name"] != x["name"]:
            return "FAIL", f"name {f['name']!r}, expected {x['name']!r}"
        if "md5" in x and f.get("md5Checksum") != x["md5"]:
            return "FAIL", f"bytes differ (md5 {f.get('md5Checksum')} vs {x['md5']})"
        if "parent_sid" in x and _target_for(db, x["parent_sid"], ("folder",)) not in (f.get("parents") or []):
            return "FAIL", "not in the copy of its source folder"
        emails = {(p.get("emailAddress") or "").lower(): p.get("role") for p in f.get("permissions") or []}
        if "grantee" in x:
            want = (db.resolve_identity(x["grantee"]) or x["grantee"]).lower()
            if emails.get(want) != x["role"]:
                return "FAIL", f"{want} holds {emails.get(want)!r}, expected {x['role']}"
        if "not_grantee" in x:
            gone = (db.resolve_identity(x["not_grantee"]) or x["not_grantee"]).lower()
            if gone in emails:
                return "FAIL", f"{gone} still holds {emails[gone]} on the target"
        if "text" in x:
            body = d.files().export(fileId=tid, mimeType="text/plain").execute()
            if x["text"] not in (body.decode("utf-8", "replace") if isinstance(body, bytes) else body):
                return "FAIL", "the Doc's text is not the edited text"
        return "PASS", ""
    if svc == "gmail":
        from config import DEFERRED_TO_DMS
        g = auth.target_gmail(tgt_user)
        hits = g.users().messages().list(userId="me", q=f"rfc822msgid:{e['message_id']}", includeSpamTrash=True).execute().get("messages", [])
        if x.get("deleted"):
            return "NAMED", f"trashed on the source; {len(hits)} copy(ies) on the target"
        if not hits and e.get("kind") == "new_mail":
            # Split mail: a plain new message is the DMS's, not the Delta's. The Delta must OWE it (a deferred row after the
            # change); it reaches the target with the next DMS delta. Naming it, never passing it and never failing it.
            owed = db.conn.execute(
                "SELECT 1 FROM audit_log WHERE source_user=? AND item_type='message' AND status=? AND timestamp>=? LIMIT 1",
                (e["user"], DEFERRED_TO_DMS, e["at"])).fetchone()
            if owed:
                return "NAMED", "plain new mail: owed to the DMS (deferred in the ledger), not on the target until the DMS delta"
        if len(hits) != 1:
            return "FAIL", f"{len(hits)} copies on the target"
        m = g.users().messages().get(userId="me", id=hits[0]["id"], format="raw").execute()
        if "labels" in x:
            names = {l["id"]: l["name"] for l in g.users().labels().list(userId="me").execute().get("labels", [])}
            have = {names.get(i, i) for i in m.get("labelIds") or []}
            missing = [l for l in x["labels"] if l not in have]
            if missing:
                return "FAIL", f"labels missing on the target: {missing}"
        if "links_to_sid" in x:
            from split_mail import ids_in_raw
            ids = set(ids_in_raw(base64.urlsafe_b64decode(m["raw"])))
            want = _target_for(db, x["links_to_sid"])
            if x["links_to_sid"] in ids:
                return "FAIL", "the link still names the SOURCE's Doc"
            if not want or want not in ids:
                return "FAIL", f"the link does not name the target's Doc ({want})"
        return "PASS", ""
    if svc == "calendar":
        cal_id, ev_id = e["sid"].split("::", 1)
        tid = _target_for(db, e["sid"], ("event",)) or _target_for(db, f"{e['user']}::{ev_id}", ("event",))
        if x.get("deleted"):
            return "NAMED", f"deleted on the source; target copy {tid or 'none'}"
        if not tid:
            return "FAIL", "no copy on the target"
        tcal = _target_for(db, cal_id, ("calendar",)) if cal_id not in ("primary", e["user"]) else "primary"
        ev = auth.target_calendar(tgt_user).events().get(calendarId=tcal or "primary", eventId=tid).execute()
        if ev.get("summary") != x["summary"]:
            # Edited after an earlier round cancelled it: a cancellation is a deletion, never carried by a Delta.
            src_ev = auth.source_calendar(e["user"]).events().get(calendarId=cal_id, eventId=ev_id).execute()
            if src_ev.get("status") == "cancelled":
                return "NAMED", f"cancelled on the source before this edit; the target copy stays ({tid})"
            return "FAIL", f"summary {ev.get('summary')!r}, expected {x['summary']!r}"
        return "PASS", ""
    if svc == "contacts":
        tid = _target_for(db, e["sid"], ("contact",))
        if not tid:
            return "FAIL", "no copy on the target"
        p = auth.target_people(tgt_user).people().get(resourceName=tid, personFields="names").execute()
        fam = [(n.get("familyName") or "") for n in p.get("names") or []]
        return ("PASS", "") if x["family"] in fam else ("FAIL", f"names {fam}, expected {x['family']}")
    if svc == "tasks":
        tid = _target_for(db, e["sid"], ("task",))
        return ("PASS", "") if tid else ("FAIL", "no copy on the target")
    return "SKIP", f"no check for {svc}"


def superseded(manifest: list[dict], i: int) -> str | None:
    """Why entry i is not the final state of its item: a later change undid it (a share added, then removed for the
    same person) or the item was deleted after it. Judging it alone failed 6 correct targets in round a3 (12 Dec 2026)."""
    e = manifest[i]
    for later in manifest[i + 1:]:
        if not e.get("sid") or later.get("sid") != e["sid"]:
            continue
        if later.get("kind") in ("delete", "drive_delete"):
            return f"deleted on the source after this change ({later.get('at')})"
        if e.get("kind") == "share_add" and later.get("kind") == "share_remove" and \
                (later.get("expect") or {}).get("not_grantee") == (e.get("expect") or {}).get("grantee"):
            return f"the share was removed again on the source ({later.get('at')})"
    return None


def check(auth, db, manifest: list[dict]) -> dict:
    out = {"PASS": 0, "FAIL": 0, "NAMED": 0, "SKIP": 0, "items": []}
    for i, e in enumerate(manifest):
        try:
            why = superseded(manifest, i)
            verdict, why = ("SKIP", f"superseded: {why}") if why else check_entry(e, auth, db)
        except Exception as exc:      # noqa: BLE001 - a read that failed is a FAIL with its reason, never a pass
            verdict, why = "FAIL", f"could not read: {str(exc)[:200]}"
        out[verdict] += 1
        out["items"].append({**e, "verdict": verdict, "why": why})
        if verdict in ("FAIL", "NAMED"):
            print(f"{verdict} {e['user']} {e['kind']}: {why}", flush=True)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account-id", type=int, required=True)
    ap.add_argument("mode", choices=("apply", "chaos", "check"))
    ap.add_argument("--users", type=int, default=30)
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--manifest", default=None)
    ap.add_argument("--tag", default=datetime.now(timezone.utc).strftime("%m%d%H%M"))
    args = ap.parse_args(argv)
    from config import Settings
    from db import MigrationDB
    st = Settings(account_id=args.account_id)
    db = MigrationDB(st.db_path)
    path = args.manifest or os.path.join(HERE, "logs", "delta", str(args.account_id), f"manifest-{args.tag}.json")
    if args.mode == "check":
        from auth import AuthManager
        manifest = json.load(open(path, encoding="utf-8"))
        rep = check(AuthManager(st), db, manifest)
        out = path.replace(".json", f"-check-{now().replace(':', '')}.json")
        json.dump(rep, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"CHECK: {rep['PASS']} pass, {rep['FAIL']} fail, {rep['NAMED']} named (deletions), {rep['SKIP']} skipped -> {out}")
        return 0 if rep["FAIL"] == 0 else 1
    users = sample_users(db, args.users)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else []
    done = apply(st, db, users, args.tag) if args.mode == "apply" else chaos(st, db, users, args.tag, args.minutes)
    json.dump(old + done, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    made = sum(1 for e in done if not e.get("error") and not e.get("skipped"))
    print(f"{args.mode.upper()}: {made} change(s) made, {sum(1 for e in done if e.get('error'))} error(s) -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
