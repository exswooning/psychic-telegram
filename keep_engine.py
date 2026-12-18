"""
keep_engine.py -- Google Keep notes, per user (the Keep API, keep.googleapis.com/v1).

What the API carries: a note's title and its body -- text, or a checklist with nested items and their checked state.
Attachments are downloaded and placed in a "Keep attachments" folder of the user's target Drive, linked from the note
(the API cannot attach a file to a new note, and a note cannot be edited after it is made, so the links are written
in at creation). Not carried, because the API has no field for them: colour, labels, pinned, archived, reminders.
Trashed notes are not copied.

Collaborators: re-sharing a note can notify people, and a migration never notifies anyone on its own (operator rule),
so by default the note keeps a line naming who it was shared with; MIGRATE_KEEP_SHARING=1 re-shares it with the
collaborators who were migrated (identity map), never with outsiders.

Idempotent: every copy is recorded (id_mapping type 'keep_note'); an unmapped target note with the same title and
text is adopted instead of created again -- what a create whose reply was lost leaves behind.
Scopes: keep.readonly on the source, keep on the target (and drive.file on the target for attachments).
"""
from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger(__name__)
FOLDER = "Keep attachments"


_READS: dict = {}
_READS_LOCK = threading.Lock()


def _read_limiter(side: str):
    """Keep allows 90 reads a minute per Cloud project, and each side is one project shared by every worker and shard.
    Retries alone were not enough: a. -> b. Delta, 12 Dec 2026, 4 users failed after 9 retries on 429."""
    from resilience import RateLimiter
    with _READS_LOCK:
        if side not in _READS:
            per_min = float(os.getenv("KEEP_READS_PER_MIN", "80") or 80)
            share = max(1, int(os.getenv("PROCESS_SHARE", "1") or 1))
            _READS[side] = RateLimiter(per_min / 60 / share)
        return _READS[side]


def _text(note: dict) -> str:
    body = note.get("body") or {}
    if "text" in body:
        return (body["text"] or {}).get("text") or ""
    lines = []

    def walk(items, depth=0):
        for it in items or []:
            lines.append(("  " * depth) + ("[x] " if it.get("checked") else "[ ] ") + ((it.get("text") or {}).get("text") or ""))
            walk(it.get("childListItems"), depth + 1)
    walk((body.get("list") or {}).get("listItems"))
    return "\n".join(lines)


def _key(note: dict) -> tuple:
    return ((note.get("title") or "").strip(), _text(note).strip())


def _new_body(note: dict, extra_lines: list[str]) -> dict:
    """The create body: the source's title and content; extra lines (attachment links, collaborators) appended."""
    body = note.get("body") or {}
    out = {"title": note.get("title") or ""}
    tail = "\n".join(extra_lines)
    if "list" in body:
        items = (body.get("list") or {}).get("listItems") or []

        def clean(it, parent_checked=False):
            # Keep refuses a checked item with an unchecked child ("Child list items must be checked if parent is
            # checked", field test 28 Nov 2026): a checked parent checks its children, as Keep itself shows them.
            checked = bool(it.get("checked")) or parent_checked
            c = {"text": {"text": ((it.get("text") or {}).get("text") or "")}, "checked": checked}
            if it.get("childListItems"):
                c["childListItems"] = [clean(x, checked) for x in it["childListItems"]]
            return c
        items = [clean(i) for i in items]
        if tail:
            items.append({"text": {"text": tail}, "checked": False})
        out["body"] = {"list": {"listItems": items}}
    else:
        text = (body.get("text") or {}).get("text") or ""
        out["body"] = {"text": {"text": (text + ("\n\n" + tail if tail else "")).strip("\n")}}
    return out


class KeepMigrator:
    def __init__(self, auth, db, settings, source_user: str, target_user: str):
        self.auth, self.db, self.settings = auth, db, settings
        self.source_user, self.target_user = source_user, target_user
        self.src = auth.api("source", "keep", source_user)
        self.tgt = auth.api("target", "keep", target_user)
        self.stats = {"notes": 0, "adopted": 0, "skipped": 0, "attachments": 0, "failed": 0}
        self._folder = None

    def _notes(self, svc, side: str = "source") -> list[dict]:
        out, token = [], None
        while True:
            # No server-side filter: Keep answered 400 "invalid filter" to 'trashed = false' (field test 28 Nov 2026);
            # trashed notes are left out here instead.
            # Retried: Keep's read quota is per minute, and 48 workers spent it at once (a. -> b., 7 Dec 2026: 150
            # users failed on 429 'Read requests per minute'). Reads only: a retried create could make a duplicate.
            from resilience import retry_on_google_error
            _read_limiter(side).acquire()
            r = retry_on_google_error(label="keep.notes.list")(svc.notes().list(pageSize=100, pageToken=token).execute)()
            out += [n for n in r.get("notes", []) if not n.get("trashed")]
            token = r.get("nextPageToken")
            if not token:
                return out

    def _attachment_links(self, note: dict) -> list[str]:
        links = []
        for att in note.get("attachments") or []:
            mime = (att.get("mimeType") or ["application/octet-stream"])[0]
            try:
                from resilience import retry_on_google_error
                _read_limiter("source").acquire()
                data = retry_on_google_error(label="keep.media.download")(
                    self.src.media().download(name=att["name"], mimeType=mime).execute)()
                drive = self.auth.target_drive(self.target_user)
                if self._folder is None:
                    self._folder = drive.files().create(body={"name": FOLDER, "mimeType": "application/vnd.google-apps.folder"},
                                                        fields="id").execute()["id"]
                from googleapiclient.http import MediaInMemoryUpload
                name = f"{(note.get('title') or 'note')[:60]} - {os.path.basename(att['name'])}"
                made = drive.files().create(body={"name": name, "parents": [self._folder]},
                                            media_body=MediaInMemoryUpload(data, mimetype=mime),
                                            fields="id,webViewLink").execute()
                links.append(f"Attachment: {made.get('webViewLink') or made['id']}")
                self.stats["attachments"] += 1
            except Exception as exc:      # noqa: BLE001 - a missing attachment is named, never a failed note
                links.append(f"Attachment not copied ({att.get('name')}): {str(exc)[:80]}")
        return links

    def _collaborators(self, note: dict) -> tuple[list[str], list[str]]:
        mapped, named = [], []
        for p in note.get("permissions") or []:
            if p.get("role") == "OWNER" or not p.get("email"):
                continue
            named.append(p["email"])
            tgt = self.db.resolve_identity(p["email"]) if hasattr(self.db, "resolve_identity") else None
            if tgt:
                mapped.append(tgt)
        return mapped, named

    def run(self) -> dict:
        notes = self._notes(self.src, "source")
        targets = self._notes(self.tgt, "target")
        mapped = {r[0] for r in self.db.conn.execute(
            "SELECT target_id FROM id_mapping WHERE source_user=? AND type='keep_note'", (self.source_user,))}
        strays = {}
        for t in targets:
            if t["name"] not in mapped:
                strays.setdefault(_key(t), []).append(t["name"])
        share = os.getenv("MIGRATE_KEEP_SHARING", "0") == "1"
        for note in notes:
            sid = note["name"]
            if self.db.get_target_id(self.source_user, sid, "keep_note"):
                self.stats["skipped"] += 1
                continue
            if self.settings.dry_run:
                self.stats["notes"] += 1
                continue
            try:
                mapped_people, named = self._collaborators(note)
                extra = self._attachment_links(note)
                if named and not share:
                    extra.append("Shared with (not re-shared by the migration): " + ", ".join(named))
                landed = strays.get(_key(note)) if not extra else None
                if landed:
                    tid = landed.pop()
                    self.stats["adopted"] += 1
                else:
                    tid = self.tgt.notes().create(body=_new_body(note, extra)).execute()["name"]
                    self.stats["notes"] += 1
                if share and mapped_people:
                    self.tgt.notes().permissions().batchCreate(parent=tid, body={"requests": [
                        {"parent": tid, "permission": {"email": e, "role": "WRITER"}} for e in mapped_people]}).execute()
                self.db.record_mapping(self.source_user, sid, tid, "keep_note")
                self.db.log_audit(self.source_user, sid, "keep_note", "SUCCESS",
                                  "colour, labels, pinned, archived and reminders are not carried by the Keep API")
            except Exception as exc:      # noqa: BLE001
                self.db.log_audit(self.source_user, sid, "keep_note", "FAILED", str(exc)[:300])
                self.stats["failed"] += 1
        return dict(self.stats)
