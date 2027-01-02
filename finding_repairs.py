"""Target-only repair handlers. Every action has a durable, per-item outcome.

Unsupported or ambiguous operations remain NEEDS_ATTENTION with a concrete reason;
no filename match, CSV equality or successful write alone certifies full fidelity.
"""

from __future__ import annotations

import functools
import hashlib
import io
import json
import logging
import re
import sqlite3

from account_in_use import BOTH, NO_WAY, TWICE, content_written, keeps
from db import utc_now
from pagination import every_permission
from verification_reads import error_detail, status_of

log = logging.getLogger("finding_repairs")


def _target(db, settings, user):
    from domain_guard import require_not_source

    target = db.resolve_identity(user)
    if not target or user.rsplit("@", 1)[-1].lower() != settings.source_domain.lower():
        raise RuntimeError("Missing or invalid source identity")
    if target.rsplit("@", 1)[-1].lower() != settings.target_domain.lower():
        raise RuntimeError(
            "Repair destination differs from the configured target tenant"
        )
    require_not_source(target.rsplit("@", 1)[-1], settings.source_domain)
    if not settings.source_read_only:
        raise RuntimeError("Repair requires read-only source credentials")
    return target


def record(db, user, service, item, state, detail):
    with db.write() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS finding_repair_actions (
            source_user TEXT, service TEXT, item_id TEXT, state TEXT, detail TEXT,
            checked_at TEXT, PRIMARY KEY(source_user,service,item_id))""")
        c.execute(
            """INSERT INTO finding_repair_actions VALUES(?,?,?,?,?,?)
            ON CONFLICT(source_user,service,item_id) DO UPDATE SET state=excluded.state,
            detail=excluded.detail,checked_at=excluded.checked_at""",
            (user, service, item, state, json.dumps(detail, default=str), utc_now()),
        )


def repair_tasks(auth, db, settings, user, result, apply=False):
    from link_rewrite import rewrite_fields
    from verify_sample import compare_task, _stop_check

    out = {"candidates": 0, "changed": 0, "verified": 0, "errors": []}
    target = _target(db, settings, user)
    src, tgt = auth.source_tasks(user), auth.target_tasks(target)
    linked = db if settings.rewrite_drive_links else None
    lists = list(
        db.conn.execute(
            "SELECT source_id,target_id FROM id_mapping WHERE source_user=? AND type='task_list'",
            (user,),
        )
    )
    for item in result.get("differences", []):
        _stop_check()
        sid, tid = item.get("source"), item.get("target")
        if not sid or not tid or item.get("scope") == "list":      # a list's name and order: recopy_gone_items
            continue
        out["candidates"] += 1
        try:
            if db.get_target_id(user, sid, "task") != tid:
                raise RuntimeError("Task mapping changed")
            if not apply or settings.dry_run:
                continue
            pair = None
            for row in lists:
                try:
                    source = (
                        src.tasks().get(tasklist=row["source_id"], task=sid).execute()
                    )
                    pair = row
                    break
                except Exception as exc:

                    if status_of(exc) != 404:
                        raise
            if pair is None:
                raise RuntimeError("Source task no longer belongs to a mapped list")
            at = item.get("list") or pair["target_id"]      # the check can have found it in another list
            try:
                before = tgt.tasks().get(tasklist=at, task=tid).execute()
            except Exception as exc:
                if status_of(exc) != 404 or at == pair["target_id"]:
                    raise
                at = pair["target_id"]      # the task above it was moved first, and took it along
                before = tgt.tasks().get(tasklist=at, task=tid).execute()
            desired_parent = (
                db.get_target_id(user, source["parent"], "task")
                if source.get("parent")
                else None
            )
            if source.get("parent") and not desired_parent:
                raise RuntimeError("Parent task is not mapped; repair the parent first")
            differences = compare_task(source, before, linked)
            texts = rewrite_fields(source, ("title", "notes"), db.target_for_source_id) if linked else source
            body = {f: texts.get(f) or "" for f in ("title", "notes", "status")}
            body["due"] = source.get(
                "due"
            )  # explicit null clears a target-only due date
            body["completed"] = (
                source.get("completed") if source.get("status") == "completed" else None
            )
            record(
                db,
                user,
                "tasks",
                sid,
                "APPLYING",
                {"target": tid, "before": before, "fields": list(body)},
            )
            if differences:
                req = tgt.tasks().patch(tasklist=at, task=tid, body=body)
                if not before.get("etag"):
                    raise RuntimeError(
                        "Target task has no ETag; concurrent edit protection unavailable"
                    )
                req.headers["If-Match"] = before["etag"]
                req.execute()
                out["changed"] += 1
            if (before.get("parent") or None) != desired_parent or at != pair["target_id"]:
                kw = {"tasklist": at, "task": tid}
                if desired_parent:
                    kw["parent"] = desired_parent
                if at != pair["target_id"]:
                    kw["destinationTasklist"] = pair["target_id"]
                moved = tgt.tasks().move(**kw).execute()
                if moved.get("id", tid) != tid:
                    tid = moved["id"]
                    db.record_mapping(user, sid, tid, "task")
                out["changed"] += 1
            after = tgt.tasks().get(tasklist=pair["target_id"], task=tid).execute()
            remaining = compare_task(source, after, linked)
            if (after.get("parent") or None) != desired_parent:
                remaining.append("parent task differs")
            fresh = src.tasks().get(tasklist=pair["source_id"], task=sid).execute()
            if fresh != source:
                remaining.append("source task changed during repair")
            if remaining:
                raise RuntimeError("; ".join(remaining))
            record(
                db,
                user,
                "tasks",
                sid,
                "VERIFIED",
                {"target": tid, "scope": "writable task fields and parent"},
            )
            out["verified"] += 1
        except Exception as exc:
            message = error_detail(exc)
            out["errors"].append(f"{sid}: {message}")
            record(db, user, "tasks", sid, "NEEDS_ATTENTION", {"error": message})
    return out


def _meta(svc, fid):
    req = svc.files().get(
        fileId=fid,
        supportsAllDrives=True,
        fields="id,name,mimeType,parents,owners(emailAddress),ownedByMe,createdTime,modifiedTime,version,md5Checksum,size,trashed,appProperties,"
               "starred,description,folderColorRgb,copyRequiresWriterPermission,downloadRestrictions(itemDownloadRestriction),"
               "writersCanShare,contentRestrictions,driveId,"
               "inheritedPermissionsDisabled",
    )
    captured = {}
    original = getattr(req, "postproc", None)
    if original:

        def capture(resp, content):
            captured["etag"] = resp.get("etag")
            return original(resp, content)

        req.postproc = capture
    value = req.execute()
    return value, captured.get("etag")


def _pages(collection, **kw):
    return every_permission(lambda token: collection.list(pageToken=token, **kw).execute())


def _backup(auth, target, db, user, sid, tid, metadata):
    """Recoverable server-side TARGET copy, never export the original to a new format."""
    tgt = auth.target_drive(target)
    name = ".Repair backup - " + metadata.get("name", tid)
    made = (
        tgt.files()
        .copy(
            fileId=tid,
            supportsAllDrives=True,
            body={
                "name": name,
                "parents": [],
                "appProperties": {"bitportRepairBackupOf": tid},
            },
            fields="id",
        )
        .execute()
    )
    record(
        db,
        user,
        "drive-backup",
        sid + ":" + made["id"],
        "RETAINED",
        {"target": tid, "backup": made["id"], "version": metadata.get("version")},
    )
    if metadata.get("mimeType") == "application/vnd.google-apps.spreadsheet":
        try:
            _drop_side_forms(auth, target, db, user)
        except Exception as exc:      # noqa: BLE001 - the backup stands; a Form too many is only clutter
            log.warning("[%s] could not look for a Form copied along with a backup: %s", user, str(exc)[:160])
    return made["id"]


def _drop_side_forms(auth, target, db, user):
    """Google copies a Form along with the Sheet that collects its answers, so each backup of one left a "Copy of <form>",
    open for answers, in the person's Drive (infinexcreation.com, 31 Dec 2026, lesson 232). It is there when the copy
    returns. To the Trash goes every Form Bitport has no record of that writes into one of its own backups."""
    backups = {r[0].rpartition(":")[2]: r[1] for r in db.conn.execute(
        "SELECT item_id, checked_at FROM finding_repair_actions WHERE source_user=? AND service='drive-backup'", (user,))}
    tgt, forms = auth.target_drive(target), auth.api("target", "forms", target).forms()
    # ponytail: the 100 newest Forms since the first backup; page through them if one person ever makes more than that
    found = tgt.files().list(
        q="mimeType='application/vnd.google-apps.form' and 'me' in owners and trashed=false "
          f"and createdTime >= '{min(backups.values())[:10]}T00:00:00'",
        orderBy="createdTime desc", pageSize=100, fields="files(id)").execute().get("files", [])
    for fid in (f["id"] for f in found):
        if db.conn.execute("SELECT 1 FROM id_mapping WHERE target_id=?", (fid,)).fetchone():
            continue
        if forms.get(formId=fid, fields="linkedSheetId").execute().get("linkedSheetId") in backups:
            tgt.files().update(fileId=fid, supportsAllDrives=True, body={"trashed": True}, fields="id").execute()


def _one_backup(tgt, db, user, sid, tid):
    """After a rewrite that checked out, a file keeps one backup, its first: the one just made goes to the Trash. Every
    catch-up of an edited Sheet left another in chirag@infinexcreation.com's Drive, four by 30 Dec 2026 (lesson 213)."""
    kept = []
    for r in db.conn.execute("SELECT item_id, detail FROM finding_repair_actions WHERE source_user=? AND "
                             "service='drive-backup' AND state='RETAINED' AND item_id LIKE ? ORDER BY checked_at, rowid",
                             (user, sid + ":%")).fetchall():
        detail = json.loads(r[1])
        if detail.get("target") != tid:
            continue
        try:
            meta = _meta(tgt, detail["backup"])[0]
        except Exception:      # noqa: BLE001 - removed by a person: not a backup any more
            continue
        if not meta.get("trashed"):
            kept.append((r[0], detail, meta))
    if len(kept) < 2:
        return
    item, detail, meta = kept[-1]
    if (meta.get("appProperties") or {}).get("bitportRepairBackupOf") != tid:
        return
    tgt.files().update(fileId=detail["backup"], supportsAllDrives=True, body={"trashed": True}, fields="id").execute()
    record(db, user, "drive-backup", item, "TRASHED", detail)


def _conditional(req, etag):
    if not etag:
        raise RuntimeError("No target ETag; automatic replacement is blocked")
    req.headers["If-Match"] = etag
    return req.execute()


def _form_title(auth, db, settings, user, target, sid, tid):
    """Repair only the TARGET Form's title after checking the exact mapping."""
    from verify_sample import _stop_check

    if db.get_target_id(user, sid, "file") != tid or sid == tid:
        raise RuntimeError("Form mapping changed before title repair")
    source_api = auth.api("source", "forms", user)
    target_api = auth.api("target", "forms", target)
    source = source_api.forms().get(formId=sid).execute()
    before = target_api.forms().get(formId=tid).execute()
    info = source.get("info")
    if not isinstance(info, dict):
        raise RuntimeError("Source Form title is unavailable")
    # Google leaves an empty title out of the answer: a Form with only a file name has none (infinexcreation.com,
    # 26 Dec 2026: read as "unavailable" and never repaired, lesson 117). Absent is "".
    wanted = info.get("title", "")
    if not isinstance(wanted, str):
        raise RuntimeError("Source Form title is unavailable")
    if not wanted.strip():
        # ...and the Forms API refuses an empty one ("info.title was not provided", tried live on the same Form).
        raise RuntimeError("the source Form has no title, and Google's Forms API requires one: its copy keeps "
                           "the file name as its title")
    if (before.get("info") or {}).get("title", "") == wanted:
        return {"changed": 0, "verified": 1}
    _stop_check()
    target_api.forms().batchUpdate(formId=tid, body={"requests": [{"updateFormInfo": {
        "info": {"title": wanted}, "updateMask": "title"}}]}).execute()
    after = target_api.forms().get(formId=tid).execute()
    fresh_source = source_api.forms().get(formId=sid).execute()
    if (after.get("info") or {}).get("title", "") != wanted:
        raise RuntimeError("Target Form title did not match the source after repair")
    if (fresh_source.get("info") or {}).get("title", "") != wanted:
        raise RuntimeError("Source Form title changed during repair")
    return {"changed": 1, "verified": 1}


def _sheet_protection_editors(auth, db, settings, user, target, sid, tid):
    """Remove only target-only protected-range editors, after proving other Sheet structure matches."""
    from form_relink import linked_forms
    from verify_sample import _stop_check
    from native_repair import canonical_sheet, without_form_tabs

    if db.get_target_id(user, sid, "file") != tid or sid == tid:
        raise RuntimeError("Sheet mapping changed before structure repair")
    source_api = auth.api("source", "sheets", user)
    target_api = auth.api("target", "sheets", target)
    fields = ("sheets(properties(sheetId,title),protectedRanges(protectedRangeId,range,description,"
              "warningOnly,unprotectedRanges,editors(users,groups,domainUsersCanEdit)))")
    source = source_api.spreadsheets().get(spreadsheetId=sid, fields=fields).execute()
    before = target_api.spreadsheets().get(spreadsheetId=tid, fields=fields).execute()
    if linked_forms(auth, db, sid, tid):      # its Form's own tab stands in front (infinexcreation.com, lessons 117, 219)
        before = without_form_tabs(source, before)
    source_sheets, target_sheets = source.get("sheets") or [], before.get("sheets") or []
    if not source_sheets or len(source_sheets) != len(target_sheets):
        raise RuntimeError("Sheet tabs differ; protected-range editors cannot be paired safely")

    def without_editors(document):
        from copy import deepcopy
        clean = deepcopy(document)
        for sheet in clean.get("sheets", []):
            for protected in sheet.get("protectedRanges", []):
                protected.pop("editors", None)
        return clean

    if canonical_sheet(without_editors(source), db.target_for_source_id) != canonical_sheet(without_editors(before)):
        raise RuntimeError("Other native Sheet structure differs; protected-range editor repair is not sufficient")

    translate = lambda address: (db.resolve_identity(address)
        or db.target_for_source_id(address.lower(), ("group",)) or address)
    requests, expected_by_target, removed_count = [], {}, 0
    for source_sheet, target_sheet in zip(source_sheets, target_sheets):
        s_ranges = source_sheet.get("protectedRanges") or []
        t_ranges = target_sheet.get("protectedRanges") or []
        if len(s_ranges) != len(t_ranges):
            raise RuntimeError("Protected ranges differ; editor repair cannot pair them safely")
        for source_range, target_range in zip(s_ranges, t_ranges):
            if not target_range.get("protectedRangeId"):
                raise RuntimeError("Target protected range has no ID for a safe update")
            source_editors = source_range.get("editors") or {}
            target_editors = target_range.get("editors") or {}
            wanted_users = {translate(a).lower() for a in source_editors.get("users") or []}
            wanted_groups = {translate(a).lower() for a in source_editors.get("groups") or []}
            current_users = set(target_editors.get("users") or [])
            current_groups = set(target_editors.get("groups") or [])
            keep_users = sorted(a for a in current_users if a.lower() in wanted_users)
            keep_groups = sorted(a for a in current_groups if a.lower() in wanted_groups)
            if len(keep_users) == len(current_users) and len(keep_groups) == len(current_groups):
                continue
            removed_count += (len(current_users) - len(keep_users)) + (len(current_groups) - len(keep_groups))
            _stop_check()
            requests.append({"updateProtectedRange": {
                "protectedRange": {"protectedRangeId": target_range["protectedRangeId"],
                                   "editors": {"users": keep_users, "groups": keep_groups}},
                "fields": "editors.users,editors.groups"}})
            expected_by_target[target_range["protectedRangeId"]] = (keep_users, keep_groups)
    if requests and not settings.dry_run:
        target_api.spreadsheets().batchUpdate(spreadsheetId=tid, body={"requests": requests}).execute()
    after = target_api.spreadsheets().get(spreadsheetId=tid, fields=fields).execute()
    after_ranges = {p.get("protectedRangeId"): p for s in after.get("sheets", [])
                    for p in s.get("protectedRanges", [])}
    for range_id, (users, groups) in expected_by_target.items():
        got = after_ranges.get(range_id)
        if not got or sorted(got.get("editors", {}).get("users") or []) != users \
                or sorted(got.get("editors", {}).get("groups") or []) != groups:
            raise RuntimeError("Target-only protected-range editors remain after repair")
    return {"changed": len(requests) if not settings.dry_run else 0,
            "verified": 1, "removedEditors": removed_count}


def _read_drive_pages(svc):
    token, seen, rows = None, set(), []
    while True:
        page = svc.files().list(q="trashed=false and 'me' in owners", spaces="drive", pageSize=1000,
                                pageToken=token, supportsAllDrives=True,
                                fields="nextPageToken,files(id,name,mimeType,parents,createdTime,md5Checksum,size,"
                                       "version,trashed,ownedByMe,owners(emailAddress))").execute()
        rows.extend(page.get("files") or [])
        token = page.get("nextPageToken")
        if not token:
            return rows
        if token in seen:
            raise RuntimeError("Target Drive candidate inventory repeated a page token")
        seen.add(token)


def _content_equal_for_adoption(auth, db, user, target, sid, tid, source, candidate):
    mime = source.get("mimeType") or ""
    if candidate.get("mimeType") != mime:
        return False
    if mime.startswith("application/vnd.google-apps."):
        if mime.endswith(".spreadsheet"):
            from native_repair import compare_sheets_streamed
            differences = compare_sheets_streamed(auth.api("source", "sheets", user),
                auth.api("target", "sheets", target), sid, tid, db.target_for_source_id)
            return not differences
        if mime.endswith(".form"):
            from native_fidelity import compare_form
            return not compare_form(auth.api("source", "forms", user), auth.api("target", "forms", target), sid, tid)
        if mime.endswith((".document", ".presentation")):
            from native_fidelity import compare_native
            return not compare_native(auth, user, target, sid, tid, mime, db.target_for_source_id)[0]
        return False
    if (source.get("md5Checksum") and source.get("md5Checksum") == candidate.get("md5Checksum")
            and source.get("size") is not None and str(source.get("size")) == str(candidate.get("size"))):
        return True
    from verify_sample import MAX_COMPARE_BYTES
    if int(source.get("size") or 0) > MAX_COMPARE_BYTES:
        return False
    source_bytes = auth.source_drive(user).files().get_media(fileId=sid, supportsAllDrives=True).execute()
    target_bytes = auth.target_drive(target).files().get_media(fileId=tid, supportsAllDrives=True).execute()
    return source_bytes == target_bytes


def repair_unrecorded_copies(auth, db, settings, user, result, apply=False):
    """Adopt one exact-content target copy for a queued unmapped Drive item."""
    out = {"candidates": 0, "changed": 0, "verified": 0, "errors": [], "needsPerson": []}
    target = _target(db, settings, user)
    src, tgt = auth.source_drive(user), auth.target_drive(target)
    for item in result.get("notCopied", []):
        if not isinstance(item, dict) or not item.get("copyResolution"):
            continue
        sid = item.get("source") or item.get("id")
        kind = {"folder": "folder", "shortcut": "shortcut"}.get(item.get("type"), "file")
        if not sid or item.get("status") not in (None, "UNMAPPED_SOURCE", "OWNER_ACTION_REQUIRED"):
            continue
        out["candidates"] += 1
        try:
            existing = db.get_target_id(user, sid, kind)
            if existing:
                out["verified"] += 1
                continue
            source, _ = _meta(src, sid)
            if source.get("trashed") or source.get("mimeType") in (
                    "application/vnd.google-apps.folder", "application/vnd.google-apps.shortcut"):
                raise RuntimeError("Only a live content file with a supported type can be adopted")
            source_parents = source.get("parents") or []
            source_root = src.files().get(fileId="root", fields="id").execute()["id"]
            target_root = tgt.files().get(fileId="root", fields="id").execute()["id"]
            if not source_parents or source_parents == [source_root]:
                wanted_parent = target_root
            elif len(source_parents) == 1:
                wanted_parent = db.get_target_id(user, source_parents[0], "folder")
                if not wanted_parent:
                    raise RuntimeError("Source parent has no target folder mapping; copy placement is not proven")
            else:
                raise RuntimeError("Source has ambiguous parent folders; copy placement is not proven")
            explicit = []
            if item.get("target"):
                explicit.append(item["target"])
            proof = item.get("copyResolution")
            if isinstance(proof, dict):
                for key in ("target", "targetId", "candidate", "candidateId"):
                    if isinstance(proof.get(key), str):
                        explicit.append(proof[key])
                if isinstance(proof.get("candidates"), list):
                    explicit.extend(x for x in proof["candidates"] if isinstance(x, str))
                explicit.extend(k for k in proof if isinstance(k, str) and k not in {
                    "checkedAt", "contentScope", "contentState", "state", "targetVersion", "sharingResolved",
                    "authorizationResolved", "label", "note"})
            by_id = {f["id"]: f for f in _read_drive_pages(tgt)}
            for tid in explicit:
                if tid not in by_id:
                    try:
                        by_id[tid], _ = _meta(tgt, tid)
                    except Exception:
                        continue
            structural = [f for f in by_id.values() if f.get("id") != sid and not f.get("trashed")
                          and f.get("mimeType") == source.get("mimeType") and f.get("name") == source.get("name")
                          and f.get("parents") == [wanted_parent]
                          and (not source.get("createdTime") or f.get("createdTime") == source.get("createdTime"))]
            candidates = {f["id"]: f for f in structural}
            for tid in explicit:
                f = by_id.get(tid)
                if (f and f.get("id") != sid and not f.get("trashed") and f.get("mimeType") == source.get("mimeType")
                        and f.get("name") == source.get("name") and f.get("parents") == [wanted_parent]):
                    candidates[tid] = f
            matching = []
            for tid, candidate in candidates.items():
                if candidate.get("ownedByMe") is False or candidate.get("driveId"):
                    continue
                if _content_equal_for_adoption(auth, db, user, target, sid, tid, source, candidate):
                    matching.append((tid, candidate))
            if len(matching) != 1:
                reason = ("No target copy with proven content equality was found" if not matching else
                          f"{len(matching)} target copies match; choose one manually")
                out["needsPerson"].append({"source": sid, "reason": reason})
                record(db, user, "drive-copy", sid, "NEEDS_ATTENTION", {"reason": reason})
                continue
            tid, candidate = matching[0]
            if settings.dry_run or not apply:
                continue
            if db.get_target_id(user, sid, kind):
                raise RuntimeError("A mapping was recorded by another repair; recheck before adopting")
            fresh, _ = _meta(tgt, tid)
            if fresh.get("trashed") or fresh.get("parents") != [wanted_parent] \
                    or not _content_equal_for_adoption(auth, db, user, target, sid, tid, source, fresh):
                raise RuntimeError("Target candidate changed before adoption")
            fresh_source, _ = _meta(src, sid)
            if (fresh_source.get("version") != source.get("version")
                    or fresh_source.get("md5Checksum") != source.get("md5Checksum")
                    or fresh_source.get("size") != source.get("size")):
                raise RuntimeError("Source content changed during copy adoption")
            db.record_mapping(user, sid, tid, kind, parent_target_id=wanted_parent,
                              source_name=source.get("name"))
            db.log_audit(user, sid, kind, "SUCCESS", "adopted the uniquely matching target copy")
            record(db, user, "drive-copy", sid, "ADOPTED", {"target": tid,
                "proof": "fresh source and target content comparison", "scope": "content and exact mapped parent"})
            out["changed"] += 1
            out["verified"] += 1
        except Exception as exc:
            message = error_detail(exc)
            out["errors"].append(f"{sid or 'unknown'}: {message}")
            if sid:
                record(db, user, "drive-copy", sid, "NEEDS_ATTENTION", {"error": message})
    if out["changed"]:
        import verification_repairs
        verification_repairs.reconcile_mapped(db, user)
    return out


def _content_repair(auth, db, settings, user, target, sid, tid, sm, tm, etag):
    from googleapiclient.http import MediaIoBaseUpload
    from verify_sample import MAX_COMPARE_BYTES

    src, tgt = auth.source_drive(user), auth.target_drive(target)
    mime = sm.get("mimeType", "")
    if mime == "application/vnd.google-apps.spreadsheet":
        from native_repair import repair_sheet_cells

        return repair_sheet_cells(
            auth,
            db,
            settings,
            user,
            target,
            sid,
            tid,
            sm,
            tm,
            lambda: _backup(auth, target, db, user, sid, tid, tm),
        )
    if mime == "application/vnd.google-apps.document":
        from native_repair import repair_empty_doc

        return repair_empty_doc(
            auth,
            db,
            settings,
            user,
            target,
            sid,
            tid,
            sm,
            tm,
            lambda: _backup(auth, target, db, user, sid, tid, tm),
        )
    if mime.startswith("application/vnd.google-apps."):
        raise RuntimeError(
            "Native content requires a lossless typed repair; automatic Office export/import is refused"
        )
    if int(sm.get("size") or 0) > MAX_COMPARE_BYTES:
        raise RuntimeError(
            "Binary repair exceeds bounded readback size; needs streaming repair"
        )
    if not etag:
        raise RuntimeError("Target ETag unavailable; content replacement blocked")
    data = src.files().get_media(fileId=sid, supportsAllDrives=True).execute()
    if not sm.get("md5Checksum") or hashlib.md5(data).hexdigest() != sm["md5Checksum"]:
        raise RuntimeError("Source bytes do not match its checksum")
    _backup(auth, target, db, user, sid, tid, tm)
    fresh, _ = _meta(src, sid)
    if fresh.get("version") != sm.get("version"):
        raise RuntimeError("Source changed before content repair")
    req = tgt.files().update(
        fileId=tid,
        supportsAllDrives=True,
        body={"modifiedTime": sm.get("modifiedTime")},
        media_body=MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False),
        fields="id",
    )
    _conditional(req, etag)
    after = tgt.files().get_media(fileId=tid, supportsAllDrives=True).execute()
    if after != data:
        raise RuntimeError("Binary content readback differs; backup retained")
    return {"changed": 1, "verified": 1, "scope": "full binary bytes"}


def _rewrite_once(auth, db, settings, user, target, sid, tid, sm, tm, etag, migrator):
    """_content_repair at most once per file, source version and release. A rewrite whose own check still failed was
    tried again on every pass: the time the write moved was in the finding, so each pass read a new finding and made a
    new backup in the person's Drive and a new rewrite (infinexcreation.com, 27 Dec 2026: two in three minutes, lesson
    151). Whatever the outcome, a native file the rewrite wrote gets the source's modified time back, watched late."""
    from verification_repairs import REPAIR_CAPABILITY_VERSION
    seen = [REPAIR_CAPABILITY_VERSION, sm.get("version")]
    try:
        last = db.conn.execute("SELECT detail FROM finding_repair_actions WHERE source_user=? AND service='drive-rewrite' "
                               "AND item_id=?", (user, sid)).fetchone()
    except sqlite3.OperationalError:     # no repair recorded yet: no table
        last = None
    if last and json.loads(last[0]).get("seen") == seen:
        raise RuntimeError("rewritten once by this release from this source version and it still differs: its backup is "
                           "kept, and a person or a new fix decides (lesson 151)")
    done = False
    try:
        out = _content_repair(auth, db, settings, user, target, sid, tid, sm, tm, etag)
        done = True
        try:
            if out.get("changed"):
                _one_backup(auth.target_drive(target), db, user, sid, tid)
        except Exception as exc:      # noqa: BLE001 - the repair stands; one backup too many is only clutter
            log.warning("[%s] could not tidy the repair backups of %s: %s", user, sid, str(exc)[:160])
        return out
    finally:
        if _meta(auth.target_drive(target), tid)[0].get("version") != tm.get("version"):      # it wrote
            content_written(db, user, sid, old_side=done)
            if sm.get("mimeType", "").startswith("application/vnd.google-apps.") and sm.get("modifiedTime"):
                migrator()._restore_modified_time(tid, {"id": sid, "modifiedTime": sm["modifiedTime"]}, 1, late_bump=True)
            if not done:
                record(db, user, "drive-rewrite", sid, "STILL_DIFFERS", {"target": tid, "seen": seen})


def _repair_grants(auth, db, settings, user, target, sid, tid) -> tuple[int, str]:
    """Give a copy the shares it lacks, those the engine gives one: whom its folder or its shared drive lets in, the copied
    folder and drive let in too, and each file was given them again (lesson 267). Takes none away and writes nothing to the
    old side. Returns how many it wrote, and what is left to say."""
    from domain_guard import require_not_source
    from drive_engine import DriveMigrator, _covers, _grantee, _own_role, _until, put_share

    require_not_source(target.rsplit("@", 1)[-1], settings.source_domain)
    src, tgt = auth.source_drive(user), auth.target_drive(target)
    read = lambda svc, fid: [p for p in _pages(svc.permissions(), fileId=fid, supportsAllDrives=True, fields=(      # noqa: E731
        "nextPageToken,permissions(id,type,role,emailAddress,domain,allowFileDiscovery,deleted,permissionDetails,"
        "expirationTime,view)")) if not p.get("deleted")]
    source, now = read(src, sid), read(tgt, tid)
    engine = DriveMigrator(auth, db, settings, user, target, None)
    left = _find_groups(auth, db, settings, engine._own_shares(sid, source))
    there = {_grantee(p): p for p in now}
    held = {_grantee(p): {**p, "role": role} for p in now if (role := _own_role(p))}
    asked, changed = [], 0
    for body, key in engine._translate_grants(sid, source):
        who = _grantee(body)
        mine = held.get(who)
        if (mine["role"], _until(mine)) == (body["role"], _until(body)) if mine else _covers(there.get(who), body):
            continue
        asked.append(body)
        if put_share(tgt, lambda fn: fn(), tid, body, mine):
            # On record as Bitport's own, like every other grant: a catch-up changes and ends only those (lesson 229).
            db.log_audit(user, key, "acl", "SUCCESS", f"role={body['role']}")
            changed += 1
    # Never assert that a create response alone proves sharing parity.
    now = {_grantee(p): p for p in read(tgt, tid)} if asked else {}
    if any(not _covers(now.get(_grantee(b)), b) for b in asked):
        left = "Sharing readback still has missing grants"
    elif any(_until(now[_grantee(b)]) != _until(b) for b in asked):
        left = ("Google takes no end date for a share of this file in the new Workspace, so it was given without one: "
                "somebody has to end it by hand on that day")
    return changed, left


def _find_groups(auth, db, settings, shares) -> str:
    """A group nobody migrated may be in the new Workspace all the same: one of its name, with the same members, is taken for
    it. Guessing one, creating an empty one or letting the old one in would misrepresent who has access after the switch.
    Returns what is left to say."""
    from groups_engine import GroupMigrator
    left, groups = "", GroupMigrator(auth, db, settings)

    def members(side, address):
        rows = groups.read_members(side, address)
        if any(not m.get("email") for m in rows):
            raise RuntimeError("Group member has no resolvable email")
        return {(m["email"].lower(), m.get("role", "MEMBER")) for m in rows}
    for address in {(p.get("emailAddress") or "").lower() for p in shares if p.get("type") == "group"}:
        name, _, domain = address.rpartition("@")
        if domain != settings.source_domain.lower() or db.resolve_identity(address) or db.target_for_source_id(address, ("group",)):
            continue
        desired = name + "@" + settings.target_domain
        try:
            there = auth.directory("target").groups().get(groupKey=desired).execute().get("email", "")
            old = {((db.resolve_identity(e) or e).lower(), role) for e, role in members("source", address)}
            if there.lower() != desired.lower() or old != members("target", desired):
                raise RuntimeError("its members there are not the same")
            db.record_mapping("groups", address, desired, "group")
        except Exception as exc:      # noqa: BLE001 - the other shares are given all the same
            left = f"Group {address} needs complete member/role migration before its grant can be repaired ({error_detail(exc)})"
    return left


def repair_parent_folders(auth, db, settings, user, result, apply=False):
    """Move a file into the target folder its source folder maps to, when it sits in a DIFFERENT
    folder with the same name (a duplicate the target already had). Live (account 3, 5 Nov 2026):
    35 files sat in the second of two identical "for website" folders, created 16 Dec 2025 before
    this migration, while the ledger mapped the first. Only a same-name duplicate is moved; a file
    whose folder has another name is left and reported. Nothing is deleted; the move is verified
    by reading the file back, and recorded per file."""
    out = {"candidates": 0, "changed": 0, "verified": 0, "errors": [], "left": []}
    target = _target(db, settings, user)
    src, tgt = auth.source_drive(user), auth.target_drive(target)
    for item in result.get("differences", []):
        if not any(d == "mapped parent folder IDs differ" for d in item.get("diffs", [])):
            continue
        sid, tid = item.get("source"), item.get("target")
        if not sid or not tid or sid == tid:
            continue
        out["candidates"] += 1
        try:
            sf = src.files().get(fileId=sid, supportsAllDrives=True, fields="parents").execute()
            tf = tgt.files().get(fileId=tid, supportsAllDrives=True,
                                 fields="id,name,parents,ownedByMe,trashed,mimeType,driveId").execute()
            parents = sf.get("parents") or []
            if len(parents) != 1 or tf.get("trashed"):
                out["left"].append({"target": tid, "why": "source has no single parent, or the copy is trashed"})
                continue
            expected = db.copy_for(user, parents[0], ("folder",))
            current = tf.get("parents") or []
            if not expected or current == [expected]:
                out["verified"] += 1
                continue
            want = tgt.files().get(fileId=expected, supportsAllDrives=True, fields="id,name,trashed").execute()
            # Orphan: the copy has no parent at all (a past clean-up unlinked it; lesson 20/22).
            # Adding the mapped folder cannot displace anything the user placed, so re-home it --
            # but only when opted in, so an automatic run never rearranges a live Drive on its own.
            if not current and not want.get("trashed") and getattr(settings, "reparent_orphans", False):
                # Only a file the user OWNS in their My Drive can be re-homed by a lone addParents.
                # An orphan owned by an outsider (a carried-in copy) or living in a shared drive cannot
                # -- the add silently has no effect (live, designzgenius info@ 16 Dec: 37 such attempts
                # each left the file exactly where it was). Leave those for a person instead of erroring.
                if not tf.get("ownedByMe") or tf.get("driveId"):
                    out["left"].append({"target": tid, "name": tf.get("name"),
                                        "why": "orphan not owned in the user's My Drive; cannot re-home"})
                    record(db, user, "drive-parent", tid, "NEEDS_ATTENTION",
                           {"expected": expected, "current": current, "why": "orphan not owned in My Drive"})
                    continue
                if apply and not settings.dry_run:
                    tgt.files().update(fileId=tid, addParents=expected, supportsAllDrives=True,
                                       fields="id").execute()
                    after = tgt.files().get(fileId=tid, supportsAllDrives=True, fields="parents").execute()
                    # Membership, not equality: a true orphan gains exactly [expected], but accept any
                    # result that put it in its mapped folder. If the add had no effect, leave it, do not raise.
                    if expected not in (after.get("parents") or []):
                        out["left"].append({"target": tid, "name": tf.get("name"),
                                            "why": "re-home had no effect (addParents did not take)"})
                        record(db, user, "drive-parent", tid, "NEEDS_ATTENTION",
                               {"expected": expected, "after": after.get("parents") or []})
                        continue
                    record(db, user, "drive-parent", tid, "REHOMED",
                           {"to": expected, "name": tf.get("name"), "was": "orphan"})
                    out["changed"] += 1
                    out["verified"] += 1
                continue
            here = [tgt.files().get(fileId=p, supportsAllDrives=True, fields="id,name").execute() for p in current]
            if want.get("trashed") or not here or any(h.get("name") != want.get("name") for h in here):
                out["left"].append({"target": tid, "name": tf.get("name"),
                                    "why": "not a same-name duplicate of the mapped folder"})
                record(db, user, "drive-parent", tid, "NEEDS_ATTENTION",
                       {"expected": expected, "current": current})
                continue
            if not apply or settings.dry_run:
                continue
            tgt.files().update(fileId=tid, addParents=expected, removeParents=",".join(current),
                               supportsAllDrives=True, fields="id").execute()
            after = tgt.files().get(fileId=tid, supportsAllDrives=True, fields="parents").execute()
            if (after.get("parents") or []) != [expected]:
                raise RuntimeError("move did not leave the file in its mapped folder")
            record(db, user, "drive-parent", tid, "MOVED",
                   {"from": current, "to": expected, "name": tf.get("name")})
            out["changed"] += 1
            out["verified"] += 1
        except Exception as exc:      # noqa: BLE001 - one file failing must not stop the rest
            out["errors"].append(f"{tid}: {error_detail(exc)}")
    return out


def recopy_missing_drive(auth, db, settings, user, result, apply=False) -> dict:
    """Migrate again what was deleted or binned in the new Workspace (the check's "missing"), with what lay in a lost folder.
    Forget the stale mapping and run ONE delta, which copies again what is now unmapped; of what outsiders shared it takes
    only what there is room for. What lay in a colleague's folder goes back into it, as after a run, and a shared drive has
    a delta of its own (lesson 267)."""
    out = {"candidates": 0, "changed": 0, "errors": [], "recopied": 0}
    missing = [dict(m) for m in result.get("missing", []) if m.get("source") and m.get("target")]
    # A shortcut cannot be pointed at something else: one whose item was made again, or has another current copy by now
    # (handed to a colleague: lesson 295), is made again itself.
    astray = {i.get("target") for i in result.get("differences", []) if "shortcut target differs" in i.get("diffs", [])}
    out["candidates"] = len(missing) + len(astray)
    if not apply or settings.dry_run or not out["candidates"]:
        return out
    from drive_engine import DriveMigrator
    from migration_acceptance import pages
    from migration_checks import is_gone, reopen_missing_mappings
    from resilience import DailyQuotaGuard
    import repair
    import shared_drives
    target = _target(db, settings, user)
    tgt, inside = auth.target_drive(target), shared_drives.Inside(auth, db, settings, user, target)
    may = functools.cache(lambda did: not did or shared_drives.repairable(      # None: in a My Drive
        auth, db, settings, user, db.target_for_source_id(did, ("shared_drive",)), not getattr(settings, "unasked", False)))
    lost, drives = set(), set()

    def forget(items, bin_first=False):
        """Only mappings whose target copy is CONFIRMED gone (404 or trashed); a mapped item merely absent from a listing may
        be owned by someone else on the target and must not be forgotten."""
        while items:
            m = items.pop()
            at = m.get("at") or inside(m["source"])
            if "drive" not in m:
                m["drive"] = at.source_drive(user).files().get(
                    fileId=m["source"], supportsAllDrives=True, fields="driveId").execute().get("driveId")
            if not may(m["drive"]):
                continue
            if bin_first:
                at.target_drive(target).files().update(fileId=m["target"], supportsAllDrives=True, body={"trashed": True}, fields="id").execute()
            if reopen_missing_mappings(db, at.target_drive(target), user, [m]):
                lost.add(m["target"])
                drives.add(m["drive"])
                items += [{"source": r[0], "target": r[1], "type": r[2], "drive": m["drive"], "at": at} for r in db.conn.execute(
                    "SELECT source_id, target_id, type FROM id_mapping WHERE source_user=? AND parent_target_id=? "
                    "AND type IN ('file','folder','shortcut')", (user, m["target"]))]
    try:
        forget(missing)
        if lost or astray:
            shortcuts = pages(lambda token: tgt.files().list(
                q="mimeType='application/vnd.google-apps.shortcut' and trashed=false", pageSize=1000, pageToken=token,
                supportsAllDrives=True, includeItemsFromAllDrives=True,
                fields="nextPageToken,files(id,shortcutDetails(targetId))"), "files")
            to = {s["id"]: s["shortcutDetails"]["targetId"] for s in shortcuts}
            forget([{"source": ours[0], "target": sid, "type": ours[1]} for sid, tid in to.items()
                    if (tid in lost or sid in astray and is_gone(tgt, tid)) and (ours := db.source_for_target(user, sid))], True)
        if astray:
            drives.add(None)      # one that opens an outdated copy a catch-up makes anew itself (_opens_an_outdated_copy)
        out["recopied"] = len(lost)
        if drives - {None}:
            out["changed"] += _new_items(shared_drives.follow(auth, db, settings, drives - {None}))
        if None in drives:
            quota = DailyQuotaGuard(db, target, settings.effective_upload_cap())
            out["changed"] += _new_items(DriveMigrator(auth, db, settings, user, target, quota).run(delta=True) or {})
            out["errors"] += repair.place_unreached(auth, db, settings, apply=True)["errors"]
    except Exception as exc:      # noqa: BLE001 - the forgotten rows stand; the next repair retries
        out["errors"].append(error_detail(exc))
    return out


def _new_items(stats: dict) -> int:
    return sum(int(stats.get(k, 0) or 0) for k in ("files", "folders"))


IN_A_USED_DRIVE = ("People may already be working in this shared drive, so what differs may be their own change. Nothing was "
                   "changed. A check on the One-to-one page with its repair box ticked puts it as it is in the old one.")


def repair_drive(auth, db, settings, user, result, apply=False):
    import shared_drives
    from drive_engine import lost_settings
    from verify_sample import _stop_check

    target = _target(db, settings, user)
    out = {"candidates": 0, "changed": 0, "verified": 0, "errors": [], "needsPerson": []}
    repaired_structures = set()
    unasked = getattr(settings, "unasked", False)      # the repair after a check, not one a person ordered
    still_theirs = ("grant missing on the target:", "setting not carried: ")      # put on a copy beside what somebody wrote in it
    # Nobody owns what is in a shared drive: asked for an owner, the repair refused all of it (lesson 267).
    in_drive = functools.cache(lambda did: shared_drives.repairable(auth, db, settings, user, did, not unasked))
    inside, at = shared_drives.Inside(auth, db, settings, user, target), auth      # `at`: opens the item at hand
    dms = {}      # one Drive migrator for every repair in one place, so the late modifiedTime check runs once at the end

    def migrator():
        from drive_engine import DriveMigrator
        from resilience import DailyQuotaGuard
        if id(at) not in dms:
            dms[id(at)] = DriveMigrator(at, db, settings, user, target, DailyQuotaGuard(db, target, settings.effective_upload_cap()))
        return dms[id(at)]

    def at_work(sid, tid):
        out["needsPerson"].append({"source": sid, "reason": IN_A_USED_DRIVE})
        record(db, user, "drive", sid, "NEEDS_ATTENTION", {"target": tid, "reason": IN_A_USED_DRIVE})
    for item in result.get("differences", []):
        sid, tid = item.get("source"), item.get("target")
        diffs = item.get("diffs", [])
        if diffs and diffs[0].startswith((BOTH, TWICE, NO_WAY)):
            continue      # its newer version is the next catch-up's to copy (lesson 144), or a person's to choose: no repair's
        comments = item.get("scope")=="drive-comments"
        script_project = any("script project differs:" in d.lower() for d in diffs)
        upload_question = any("file-upload question" in d.lower() and "not carried" in d.lower()
                              for d in diffs)
        form_title = any("form title differs" in d.lower() for d in diffs)
        sheet_structure = any("native sheet structures differ" in d.lower()
                              or "protectedranges" in d.lower() and "editors" in d.lower()
                              for d in diffs)
        # "cell content/style differs" is the shard-by-shard check's wording for the same thing: a re-import's lost cell
        # formats on infinexcreation.com's Sheet read it once its structure was put back, and nothing repaired it (lesson 149).
        sheet_cells = any(d.lower().startswith(("content differs", "native sheet entered values",
                                                "native sheet cell content/style differs")) for d in diffs)
        doc_layout = any(re.match(r"page \d+ renders differently", d) for d in diffs)      # only a Doc has pages
        if script_project or upload_question:
            if sid:
                reason = ("Compare the Apps Script source files and reconcile them on the target; automatic repair "
                          "needs an Apps Script project-write scope." if script_project else
                          "Recreate and verify the file-upload question in the target Form; the Forms API cannot create it.")
                out["needsPerson"].append({"source": sid, "reason": reason})
                record(db, user, "drive", sid, "NEEDS_ATTENTION", {"target": tid, "reason": reason})
            continue
        wanted = comments or any(
            d.startswith(
                ("content differs", "native Sheet ", *still_theirs)
            )
            for d in diffs
        ) or form_title or doc_layout
        if not sid or not tid or not wanted:
            continue
        _stop_check()
        out["candidates"] += 1
        try:
            if item.get("scope") == "shared-drive":      # who is in the drive, not what is in it
                if apply and not settings.dry_run and in_drive(tid):
                    out["changed"] += shared_drives.let_in(auth, db, settings, user, sid)
                    out["verified"] += 1
                    record(db, user, "drive", sid, "RECHECK_REQUIRED", {"target": tid, "scope": "members of a shared drive"})
                elif apply and not settings.dry_run:
                    at_work(sid, tid)
                continue
            if item.get("scope") == "marks":      # this person's star or colour on what is not theirs: nothing of the item's own
                if apply and not settings.dry_run:
                    import repair
                    left = repair.carry_marks(auth, db, settings, [user])["errors"]      # all of theirs at once
                    if left:
                        raise RuntimeError(left[0])
                    out["changed"] += 1
                    out["verified"] += 1
                    record(db, user, "drive", sid, "RECHECK_REQUIRED", {"target": tid, "scope": "star and colour"})
                continue
            at = inside(sid)
            src, tgt = at.source_drive(user), at.target_drive(target)
            kind = next((k for k in ("file", "folder") if db.get_target_id(user, sid, k)), "shortcut")
            if sid == tid or db.get_target_id(user, sid, kind) != tid:
                raise RuntimeError(
                    "Drive identity changed or still names a source file"
                )
            if not apply or settings.dry_run:
                continue
            if comments:
                rest = {"id": sid, "modifiedTime": db.last_synced_modified_time(user, sid, "file")}
                migrator()._their_edit(rest, tid)      # an edit made in the new Workspace keeps its time
                n = migrator()._sync_comments(sid, tid, standing=unasked)
                if n:
                    # A comment moves the file's modifiedTime (at once, and again minutes later): put the source's
                    # back and have the late check watch it. Left out, F-suspend's acceptance repair wrote 5 comments
                    # and its own re-check then failed the user on 5 moved times (VM, 28 Nov 2026).
                    migrator()._restore_modified_time(tid, rest, n, late_bump=True)
                out["changed"]+=n
                out["verified"]+=1
                record(db,user,"drive",sid,"RECHECK_REQUIRED",{"scope":"comment threads"})
                continue
            sm, _ = _meta(src, sid)
            tm, etag = _meta(tgt, tid)
            if tm.get("trashed") or not (tm.get("ownedByMe") or tm.get("driveId")):
                raise RuntimeError(
                    "Target file is unavailable or not owned by the mapped target user"
                )
            if tm.get("driveId") and not in_drive(tm["driveId"]):
                at_work(sid, tid)
                continue
            if sm.get("mimeType") != tm.get("mimeType"):
                raise RuntimeError("Source and target types differ")
            content = form_title or doc_layout or sheet_structure or sheet_cells or any(
                d.startswith("content differs") for d in diffs)
            theirs = migrator()._their_edit({"id": sid, "mimeType": sm.get("mimeType")}, tid)
            if unasked and theirs and content:
                # A colleague can work in a copy whose owner has not signed in yet, and that owner is all account_in_use
                # looks at: the repair wrote the old side's content over their edit (lesson 229).
                reason = ("Somebody edited this file in the new Workspace after it was migrated, so what differs is their "
                          "work. Nothing was changed. A check on the One-to-one page with its repair box ticked puts the "
                          "old version back.")
                out["needsPerson"].append({"source": sid, "reason": reason})
                record(db, user, "drive", sid, "NEEDS_ATTENTION", {"target": tid, "reason": reason})
                content = form_title = doc_layout = sheet_structure = sheet_cells = False
                diffs = [d for d in diffs if d.startswith(still_theirs)]
                if not diffs:
                    continue
            if form_title:
                if sm.get("mimeType") != "application/vnd.google-apps.form":
                    raise RuntimeError("Form title finding does not map to a Form")
                title = _form_title(at, db, settings, user, target, sid, tid)
                out["changed"] += title["changed"]
                out["verified"] += title["verified"]
                record(db, user, "drive-form-title", sid, "VERIFIED", {"target": tid,
                       "scope": "Form info.title only"})
            if doc_layout:
                # What a catch-up's re-import loses and the Docs API writes back: spacing, tables' padding and row
                # heights (lesson 213). Styles only, so no backup; the check says what is still different.
                import native_styles
                styled = native_styles.realign("docs", at.api("source", "docs", user),
                                               at.api("target", "docs", target), sid, tid)
                if not styled:
                    reason = "The Doc looks different and nothing Bitport can put back is missing: compare the two."
                    out["needsPerson"].append({"source": sid, "reason": reason})
                    record(db, user, "drive", sid, "NEEDS_ATTENTION", {"target": tid, "reason": reason})
                    continue
                content_written(db, user, sid)
                migrator()._restore_modified_time(tid, {"id": sid, "modifiedTime": sm.get("modifiedTime")}, styled,
                                                  late_bump=True)
                out["changed"] += 1
                out["verified"] += 1
            if sheet_structure:
                if sm.get("mimeType") != "application/vnd.google-apps.spreadsheet":
                    raise RuntimeError("Protected-range structure finding does not map to a Sheet")
                # First what an export and re-import loses and Sheets can write back -- the grid, merges, frozen rows,
                # time zone, padding (a catch-up's in-place update of an edited Sheet: infinexcreation.com, lesson
                # 149); then target-only protected-range editors, which refuse while any other structure differs.
                import native_styles
                realigned = native_styles.realign("sheets", at.api("source", "sheets", user),
                                                  at.api("target", "sheets", target), sid, tid)
                if realigned and sm.get("modifiedTime"):
                    # Google moves the time again minutes after a batchUpdate: the late check watches it, as a comment's.
                    migrator()._restore_modified_time(tid, {"id": sid, "modifiedTime": sm["modifiedTime"]}, realigned,
                                                      late_bump=True)
                structure = _sheet_protection_editors(at, db, settings, user, target, sid, tid)
                if realigned or structure["changed"]:
                    content_written(db, user, sid)
                out["changed"] += realigned + structure["changed"]
                out["verified"] += structure["verified"]
                repaired_structures.add(sid)
                record(db, user, "drive-native-structure", sid, "VERIFIED", {"target": tid,
                       "scope": "target-only protected-range editors"})
            if sheet_cells or any(d.startswith("content differs") for d in diffs):
                changes = _rewrite_once(at, db, settings, user, target, sid, tid, sm, tm, etag, migrator)
                out["changed"] += changes.get("changed", 0)
                out["verified"] += changes.get("verified", 0)
            lost, left = lost_settings(sm, tm) if any(d.startswith("setting not carried: ") for d in diffs) else {}, ""
            out["changed"] += bool(lost)
            rest, lock = {**sm, "_theirs": None if content else theirs}, lost.pop("lock", None)
            limited = lost.pop("inheritedPermissionsDisabled", None)
            if limited is not None:      # before the shares: whom the folder above it lets in needs none
                if not limited:      # closed there: put back like one Bitport had closed
                    db.setting_carried(user, f"limited:{tid}", True)
                migrator()._limit(rest, tid, not limited)
            if any(d.startswith("grant missing on the target:") for d in diffs):
                granted, left = _repair_grants(at, db, settings, user, target, sid, tid)
                out["changed"] += granted
                if granted and sm.get("modifiedTime"):
                    # A grant moves the file's modifiedTime at once: put the source's back, as every other granting
                    # path does. Left out, each grant this repair added read "modified time not preserved" on the very
                    # next check (a. -> b., 8 Dec 2026: 6 files of the share_add tests).
                    tgt.files().update(fileId=tid, supportsAllDrives=True, fields="id", body={
                        "modifiedTime": theirs if theirs and not content else sm["modifiedTime"]}).execute()
            if lost:
                migrator()._restore_modified_time(tid, rest, 1, also=lost)
            if lock:      # last, as on a first copy
                migrator()._apply_lock(tid, rest, lock)
            if left:
                raise RuntimeError(left)
            out["verified"] += sum(any(d.startswith(k) for d in diffs) for k in still_theirs)
            record(
                db,
                user,
                "drive",
                sid,
                "RECHECK_REQUIRED",
                {"target": tid, "scope": "content and sharing"},
            )
        except Exception as exc:
            message = error_detail(exc)
            out["errors"].append(f"{sid}: {message}")
            record(
                db,
                user,
                "drive",
                sid,
                "NEEDS_ATTENTION",
                {"target": tid, "error": message},
            )
    for dm in dms.values():
        dm._verify_modified_times()
    # Previous automatic attempts surfaced the Sheet blocker as a saved error, without a
    # current differences row. Re-read the exact mapped Sheet and repair only if the sole
    # structural drift is target-only protected-range editors.
    for error in result.get("errors", []):
        text = str(error)
        match = re.match(r"Repair remains incomplete:\s*([^:]+):\s*(.*)", text, re.IGNORECASE)
        if match and "sheet tabs differ; lossless tab repair must preserve existing gid references" in match.group(2).lower():
            sid = match.group(1).strip()
            reason = "Compare the tabs and preserve existing gid references while reconciling them."
            out["needsPerson"].append({"source": sid, "reason": reason})
            record(db, user, "drive", sid, "NEEDS_ATTENTION", {"reason": reason})
            continue
        if not match or "non-cell native sheet features differ" not in match.group(2).lower():
            continue
        if not apply or settings.dry_run:
            continue
        sid = match.group(1).strip()
        tid = db.get_target_id(user, sid, "file")
        if not tid or sid in repaired_structures:
            continue
        out["candidates"] += 1
        try:
            at = inside(sid)
            sm, _ = _meta(at.source_drive(user), sid)
            tm, _ = _meta(at.target_drive(target), tid)
            if (sm.get("mimeType") != "application/vnd.google-apps.spreadsheet"
                    or tm.get("mimeType") != sm.get("mimeType") or tm.get("trashed")
                    or not (in_drive(tm["driveId"]) if tm.get("driveId") else tm.get("ownedByMe"))):
                raise RuntimeError("Mapped Sheet is unavailable or not target-owned")
            structure = _sheet_protection_editors(at, db, settings, user, target, sid, tid)
            out["changed"] += structure["changed"]
            out["verified"] += structure["verified"]
            repaired_structures.add(sid)
            record(db, user, "drive-native-structure", sid, "VERIFIED", {"target": tid,
                   "scope": "target-only protected-range editors"})
        except Exception as exc:
            message = error_detail(exc)
            out["errors"].append(f"{sid}: {message}")
            record(db, user, "drive-native-structure", sid, "NEEDS_ATTENTION", {"target": tid, "error": message})
    adopted = repair_unrecorded_copies(auth, db, settings, user, result, apply=apply)
    out["unrecorded_copies"] = adopted
    out["candidates"] += adopted["candidates"]
    out["changed"] += adopted["changed"]
    out["verified"] += adopted["verified"]
    out["errors"].extend(adopted["errors"])
    out["parent_folders"] = repair_parent_folders(auth, db, settings, user, result, apply)
    recopied = recopy_missing_drive(auth, db, settings, user, result, apply)
    out["recopy_missing"] = recopied
    out["candidates"] += recopied["candidates"]
    out["changed"] += recopied["changed"]
    out["errors"].extend(recopied["errors"])
    duplicates = quarantine_duplicates(auth, db, settings, user, result, apply)
    out["duplicates"] = duplicates
    out["candidates"] += duplicates["candidates"]
    out["changed"] += duplicates["changed"]
    out["errors"].extend(duplicates["errors"])
    return out


# Operator policy (6 Nov 2026): a duplicate on the target is QUARANTINED, never deleted, and the
# person who uses the file keeps access to it at all times. In code that means:
#   - a rename only: same folder, same owner, same sharing -- nothing is moved, trashed or unshared;
#   - the original (the copy the ledger maps) is never touched;
#   - sharing is read before and after, and a rename that left it different is undone at once;
#   - the original name and location are recorded, so the rename can be reversed exactly.
QUARANTINE_POLICY = ("rename-only", "same-parent", "sharing-unchanged", "original-untouched", "reversible")


def _access(tgt, fid) -> list:
    """Who can open the file, as a comparable list: the policy's proof that access did not change."""
    rows = _pages(tgt.permissions(), fileId=fid, supportsAllDrives=True, pageSize=100,
                  fields="nextPageToken,permissions(id,type,role,emailAddress,domain,deleted,view)")
    return sorted((r.get("id"), r.get("type"), r.get("role"), r.get("emailAddress") or r.get("domain") or "")
                  for r in rows if not r.get("deleted"))


def _same_named_parents(tgt, a, b) -> bool:
    """The two copies sit in different folders with the SAME name: the target already had a folder twice
    (account 3: 163 of environment@'s duplicates sit in the second copy of a folder). The rename keeps
    the file in its own folder, so this only decides whether the two really are the same item."""
    pa, pb = a.get("parents") or [], b.get("parents") or []
    if len(pa) != 1 or len(pb) != 1:
        return False
    name = lambda fid: tgt.files().get(fileId=fid, supportsAllDrives=True, fields="name").execute().get("name")
    return name(pa[0]) == name(pb[0])


def recopy_gone_items(auth, db, settings, user, per) -> dict:
    """Copy again what the check found GONE from the target: a task list, a contact, a draft the ledger
    still maps. Only a migration pass did this (audit@, account 3: 2 task lists, 1 contact, 23 drafts
    stayed missing through every repair). The engines confirm each one is gone (a 404 for that very
    item) before forgetting its mapping, and write only to the target. The same pass brings in step a contact,
    its labels, and a list's name and order, whatever was noted of them before (lesson 265)."""
    out = {"candidates": 0, "changed": 0, "errors": [], "recopied": []}
    if settings.dry_run:
        return out
    target = _target(db, settings, user)
    tasks = per.get("tasks") or {}
    contacts = per.get("contacts") or {}
    drafts = [{"source": m["source"], "target": m["target"], "type": "draft"}
              for m in (per.get("gmail") or {}).get("missing", [])
              if "draft not on the target" in str(m.get("why"))]
    jobs = []
    lists = {i["source"] for i in tasks.get("differences", []) if i.get("scope") == "list"}
    labels = [i["source"] for i in contacts.get("differences", []) if i.get("scope") == "label"]
    people = {i["source"] for i in contacts.get("differences", []) if i.get("scope") != "label"}
    for key in (*(f"tasks:list:{i}" for i in lists), *(f"contacts:group:{i}" for i in labels)):
        db.setting_forgotten(user, key)
    if (tasks.get("differences") or tasks.get("missing")
            or any("task list" in str(e) and status_of(e) == 404 for e in tasks.get("errors", []))
            or any(i.get("status") == "UNMAPPED_SOURCE" for i in tasks.get("notCopied", []))):
        jobs.append(("tasks", lambda: __import__("tasks_engine").TasksMigrator(auth, db, settings, user, target).run()))
    # A contact deleted on the target, or one added on the source after the run (unmappedSource: the check cannot
    # match it, so it reads INCOMPLETE and no gate lists it -- err:contacts.unmapped_source, VM, 29 Nov 2026): the
    # contacts pass copies what is missing and adopts any earlier copy by its marker, never a second one.
    if (labels or people or any("not on the target" in str(m.get("why")) for m in contacts.get("missing", []))
            or contacts.get("unmappedSource")):
        def run_contacts():
            engine = __import__("contacts_engine").ContactsMigrator(auth, db, settings, user, target)
            engine.again = people
            return engine.run()
        jobs.append(("contacts", run_contacts))
    if drafts:
        def run_drafts():
            from migration_checks import reopen_missing_messages
            if reopen_missing_messages(db, auth.target_gmail(target), user, drafts):
                # The drafts only: the whole mail pass also copied whatever mail was unmapped, the import's too (166).
                gm = __import__("gmail_engine").GmailMigrator(auth, db, settings, user, target)
                gm._migrate_drafts()
                return dict(gm.stats)
            return {}
        jobs.append(("drafts", run_drafts))
    for name, job in jobs:
        out["candidates"] += 1
        try:
            stats = job() or {}
            out["recopied"].append(name)
            out["changed"] += sum(int(stats.get(k, 0) or 0) for k in (
                "recopied_missing", "drafts_inserted", "tasks", "contacts", "updated", "labelled", "lists_followed", "reordered"))
        except Exception as exc:      # noqa: BLE001 - one service failing must not stop the others
            out["errors"].append(f"{name}: {error_detail(exc)}")
    return out


def quarantine_duplicates(auth, db, settings, user, result, apply=False):
    """Quarantine confirmed extras by a reversible rename in their current parent.

    Keeping the parent preserves inherited access and existing URLs. Legacy
    candidates require complete source mapping coverage plus content evidence.
    """
    target = _target(db, settings, user)
    tgt = auth.target_drive(target)
    out = {"candidates": 0, "changed": 0, "errors": []}
    legacy_inventory_checked = False
    for item in result.get("duplicates", []):
        extra, canonical = item.get("target"), item.get("duplicateOf")
        out["candidates"] += 1
        try:
            if not apply or settings.dry_run:
                continue
            if not extra or not canonical or extra == canonical:
                raise RuntimeError("No distinct canonical duplicate identity")
            mapped = db.conn.execute(
                "SELECT 1 FROM id_mapping WHERE target_id=? LIMIT 1", (extra,)
            ).fetchone()
            owner = db.conn.execute(
                "SELECT source_id FROM id_mapping WHERE source_user=? AND target_id=? AND type='file'",
                (user, canonical),
            ).fetchone()
            if mapped or not owner:
                raise RuntimeError(
                    "Candidate is mapped, or canonical file has no source pairing"
                )
            em, etag = _meta(tgt, extra)
            cm, _ = _meta(tgt, canonical)
            proof = em.get("appProperties", {})
            if not em.get("ownedByMe") or not cm.get("ownedByMe"):
                raise RuntimeError("Both copies must be owned by the target user")
            provenance = (
                proof.get("bitportSourceId") == owner["source_id"]
                and proof.get("bitportSourceUser") == user
            )
            if not provenance and not legacy_inventory_checked:
                _source_drive_fully_paired(auth, db, user)
                legacy_inventory_checked = True
            if em.get("mimeType") != cm.get("mimeType") or em.get("name") != cm.get("name"):
                raise RuntimeError("Candidate name or type differs from the canonical copy")
            if em.get("parents") != cm.get("parents") and not _same_named_parents(tgt, em, cm):
                raise RuntimeError(
                    "Candidate location differs from the canonical copy and is not a same-name folder"
                )
            if em.get("mimeType", "").startswith("application/vnd.google-apps."):
                try:
                    equal = _native_duplicate_equal(
                        auth, target, extra, canonical, em["mimeType"]
                    )
                except RuntimeError as exc:
                    # Too big to snapshot (17 on account 3). Both copies carrying Bitport's tag for
                    # the SAME source file is the proof instead: Bitport made them both from it.
                    cprov = cm.get("appProperties", {})
                    if ("exceeds the bounded comparison size" not in str(exc)
                            or cprov.get("bitportSourceId") != owner["source_id"]
                            or cprov.get("bitportSourceUser") != user
                            or not provenance):
                        raise
                    equal = True
                if not equal:
                    raise RuntimeError(
                        "Native snapshots differ or cannot establish duplicate equivalence"
                    )
            else:
                if not em.get("md5Checksum") or em.get("md5Checksum") != cm.get(
                    "md5Checksum"
                ):
                    raise RuntimeError("Duplicate binary checksums differ")
                from verify_sample import MAX_COMPARE_BYTES

                if (
                    max(int(em.get("size") or 0), int(cm.get("size") or 0))
                    > MAX_COMPARE_BYTES
                ):
                    # Too big to hold in memory: Drive's own content checksum (equal above) plus an
                    # equal size is the proof, the same one the one-to-one check trusts.
                    if not em.get("size") or em.get("size") != cm.get("size"):
                        raise RuntimeError("Large duplicate binaries differ in size")
                else:
                    a = (
                        tgt.files()
                        .get_media(fileId=extra, supportsAllDrives=True)
                        .execute()
                    )
                    b = (
                        tgt.files()
                        .get_media(fileId=canonical, supportsAllDrives=True)
                        .execute()
                    )
                    if hashlib.sha256(a).digest() != hashlib.sha256(b).digest():
                        raise RuntimeError("Duplicate binary SHA256 values differ")
            access_before = _access(tgt, extra)
            quarantine_name = (
                ".Quarantined duplicate " + extra[:8] + " - " + em.get("name", extra)
            )
            record(
                db,
                user,
                "drive-duplicate",
                extra,
                "APPLYING",
                {
                    "canonical": canonical,
                    "originalParents": em.get("parents", []),
                    "quarantinedName": quarantine_name,
                    "originalName": em.get("name"),
                    "native": em.get("mimeType", "").startswith(
                        "application/vnd.google-apps."
                    ),
                },
            )
            props = {**proof, "bitportQuarantinedDuplicateOf": canonical}
            req = tgt.files().update(
                fileId=extra,
                supportsAllDrives=True,
                body={"name": quarantine_name, "appProperties": props},
                fields="id,parents",
            )
            if etag:
                _conditional(req, etag)
            else:
                # Some files (native Docs) come back with no ETag. The same guard, by version: the
                # file must be exactly as it was read a moment ago, or it is left alone.
                now, _ = _meta(tgt, extra)
                if (now.get("version"), now.get("modifiedTime")) != (em.get("version"), em.get("modifiedTime")):
                    raise RuntimeError("Duplicate changed while it was being checked; left alone")
                req.execute()
            after, _ = _meta(tgt, extra)
            if (
                after.get("parents") != em.get("parents")
                or after.get("name") != quarantine_name
                or after.get("md5Checksum") != em.get("md5Checksum")
            ):
                raise RuntimeError("Quarantine readback failed")
            if _access(tgt, extra) != access_before:
                tgt.files().update(fileId=extra, supportsAllDrives=True,
                                   body={"name": em.get("name"), "appProperties": proof},
                                   fields="id").execute()
                raise RuntimeError("Quarantine changed who can open the file; the rename was undone")
            record(
                db,
                user,
                "drive-duplicate",
                extra,
                "QUARANTINED",
                {
                    "canonical": canonical,
                    "originalParents": em.get("parents", []),
                    "quarantinedName": quarantine_name,
                    "originalName": em.get("name"),
                    "native": em.get("mimeType", "").startswith(
                        "application/vnd.google-apps."
                    ),
                },
            )
            out["changed"] += 1
        except Exception as exc:
            message = error_detail(exc)
            out["errors"].append(f"{extra}: {message}")
            record(
                db,
                user,
                "drive-duplicate",
                extra or "unknown",
                "NEEDS_ATTENTION",
                {"error": message},
            )
    return out


def _source_drive_fully_paired(auth, db, user):
    """Legacy duplicate recovery requires a fresh, complete owned-source inventory."""
    from verify_sample import _stop_check

    svc = auth.source_drive(user)
    token, seen = None, set()
    targets = set()
    while True:
        _stop_check()
        page = (
            svc.files()
            .list(
                q="trashed=false and 'me' in owners",
                spaces="drive",
                pageSize=1000,
                pageToken=token,
                supportsAllDrives=True,
                fields="nextPageToken,files(id,mimeType)",
            )
            .execute()
        )
        for item in page.get("files", []):
            kind = {
                "application/vnd.google-apps.folder": "folder",
                "application/vnd.google-apps.shortcut": "shortcut",
            }.get(item.get("mimeType"), "file")
            paired = db.get_target_id(user, item["id"], kind)
            if not paired or paired == item["id"] or paired in targets:
                raise RuntimeError(
                    "Legacy duplicate inspection requires complete, distinct source-to-target Drive mappings"
                )
            targets.add(paired)
        token = page.get("nextPageToken")
        if not token:
            return
        if token in seen:
            raise RuntimeError("Source inventory repeated a page token")
        seen.add(token)


def _native_duplicate_equal(auth, user, extra, canonical, mime):
    """Exact readable native API snapshot equality, never text-export equality.

    Any unknown generated IDs remain in the comparison and conservatively block
    quarantine. This proves equality of the API-visible snapshot only; originals
    and their URLs remain intact in quarantine.
    """
    import copy

    kinds = {
        "application/vnd.google-apps.document": "docs",
        "application/vnd.google-apps.spreadsheet": "sheets",
        "application/vnd.google-apps.presentation": "slides",
        "application/vnd.google-apps.form": "forms",
    }
    kind = kinds.get(mime)
    if not kind:
        return False
    svc = auth.api("target", kind, user)

    def read(fid):
        if kind == "docs":
            value = svc.documents().get(documentId=fid).execute()
        elif kind == "sheets":
            value = (
                svc.spreadsheets()
                .get(spreadsheetId=fid, includeGridData=True)
                .execute()
            )
        elif kind == "slides":
            value = svc.presentations().get(presentationId=fid).execute()
        else:
            value = svc.forms().get(formId=fid).execute()
            if (
                svc.forms()
                .responses()
                .list(formId=fid, pageSize=1)
                .execute()
                .get("responses")
            ):
                raise RuntimeError(
                    "Form has submission history; keep it for explicit response reconciliation"
                )
        if len(json.dumps(value)) > 25 * 1024 * 1024:
            raise RuntimeError(
                "Native duplicate snapshot exceeds the bounded comparison size"
            )
        value = copy.deepcopy(value)
        for key in (
            "documentId",
            "spreadsheetId",
            "presentationId",
            "formId",
            "revisionId",
            "spreadsheetUrl",
            "responderUri",
            # The Drive name, not content: the quarantine renames the copy, so with the title in the snapshot no
            # quarantined copy ever matched its original again, and every such user's Drive read INCOMPLETE for
            # good (education@, shiv@: 8 Nov 2026). A Form's own title (info.title) is content and stays.
            "title",
        ):
            value.pop(key, None)
        (value.get("properties") or {}).pop("title", None)          # a Sheet's name
        (value.get("info") or {}).pop("documentTitle", None)        # a Form's Drive name
        return value

    return read(extra) == read(canonical)


GUEST_CANCELLED = "status: 'confirmed' -> 'cancelled'"


def readd_cancelled_guests(auth, db, settings, user, result, apply=False) -> dict:
    """A guest's copy that is live on the source and cancelled on the target (lessons 46, 67: a twin reset deleted
    the guest's copy, Google recorded a decline on the organiser's copy, and the re-migrated copy landed cancelled;
    re-accepting or patching it did nothing). Removing the guest from the ORGANISER's copy and adding them back with
    the reply they gave on the source restores it. sendUpdates none: nobody is emailed. Only for an organiser on the
    target; the person's own events are left alone."""
    from verify_sample import _stop_check
    out = {"candidates": 0, "readded": 0, "errors": []}
    items = [i for i in result.get("differences", []) if GUEST_CANCELLED in (i.get("diffs") or [])]
    out["candidates"] = len(items)
    if not items or not apply or settings.dry_run:
        return out
    target = _target(db, settings, user)
    mine, src = auth.target_calendar(target), auth.source_calendar(user)
    domain = settings.target_domain.lower()
    for item in items:
        _stop_check()
        try:
            copy = mine.events().get(calendarId="primary", eventId=item["target"]).execute()
            organiser = ((copy.get("organizer") or {}).get("email") or "").lower()
            if not organiser or organiser == target.lower() or organiser.rsplit("@", 1)[-1] != domain:
                raise ValueError(f"its organiser ({organiser or 'unknown'}) is not another person on the target")
            source = src.events().get(calendarId="primary", eventId=item["source"]).execute()
            reply = next((a.get("responseStatus") for a in source.get("attendees") or []
                          if a.get("self") or (a.get("email") or "").lower() == user.lower()), "needsAction")
            theirs = auth.target_calendar(organiser).events()
            found = theirs.list(calendarId="primary", iCalUID=copy["iCalUID"], showDeleted=False).execute().get("items", [])
            if not found:
                raise ValueError("the organiser's copy is not on the target")
            event = found[0]
            others = [a for a in event.get("attendees") or [] if (a.get("email") or "").lower() != target.lower()]
            theirs.patch(calendarId="primary", eventId=event["id"], sendUpdates="none",
                         body={"attendees": others}).execute()
            theirs.patch(calendarId="primary", eventId=event["id"], sendUpdates="none",
                         body={"attendees": others + [{"email": target, "responseStatus": reply}]}).execute()
            if mine.events().get(calendarId="primary", eventId=item["target"]).execute().get("status") != "cancelled":
                out["readded"] += 1
            else:
                out["errors"].append(f"{item.get('item') or item['target']}: still cancelled after the re-add")
        except Exception as exc:      # noqa: BLE001 - one event's failure is reported, the rest go on
            out["errors"].append(f"{item.get('item') or item.get('target')}: {str(exc)[:160]}")
    return out


def repair_calendar(auth, db, settings, user, result, apply=False):
    """Repair exact calendar mappings, subscriptions, settings and missing ACLs."""
    from calendar_engine import CalendarMigrator, googles_own, list_settings, whom
    from link_rewrite import OLD_LINK
    from verification_coverage import pages
    from types import SimpleNamespace
    from verify_sample import _stop_check

    target = _target(db, settings, user)
    out = {"candidates": 0, "changed": 0, "errors": []}
    work = [
        i
        for i in result.get("differences", [])
        if i.get("scope") in ("calendar-acl", "calendar-settings", "subscription")
    ]
    missing = [
        i for i in result.get("notCopied", []) if i.get("type") in ("calendar", "event")
    ]
    gone = result.get("missing", [])
    # A copy that says something else than its event (its files left out before lesson 167, its colour or repeat before
    # lesson 244): the engine's own update brings it in step, a catch-up does not once the event reads as carried. What
    # became of a cancelled event stays a person's, a guest's cancelled copy is added again below.
    behind = [i for i in result.get("differences", []) if not i.get("scope")
              and not any(str(d).startswith("status:") and "cancelled" in str(d) for d in i.get("diffs", []))]
    out["candidates"] = len(work) + len(missing) + len(behind) + len(gone)
    guests = readd_cancelled_guests(auth, db, settings, user, result, apply)
    if guests["candidates"]:
        out["guests"] = guests
        out["changed"] += guests["readded"]
        out["errors"] += guests["errors"]
    if not out["candidates"] or not apply or settings.dry_run:
        return out
    gm = CalendarMigrator(auth, db, settings, user, target)
    reader = SimpleNamespace(_x=lambda fn: gm._retry(fn))
    for item in behind:
        _stop_check()
        try:
            row = db.conn.execute("SELECT source_id FROM id_mapping WHERE source_user=? AND type='event' AND target_id=? "
                                  "AND source_id LIKE '%::%'", (user, item["target"])).fetchone()
            if not row:
                raise RuntimeError("Event mapping changed before its copy was repaired")
            cal, _, eid = row[0].partition("::")
            before = gm.stats["updated"]
            there = "primary" if cal == "primary" else db.get_target_id(user, cal, "calendar")
            if all(OLD_LINK in str(d) for d in item["diffs"]):
                gm.relink(item["target"], there)
            else:
                (gm.let_guest_in if keeps(settings) else gm._patch_existing)(eid, item["target"], gm._retry(
                    lambda: gm.src.events().get(calendarId=cal, eventId=eid).execute()), there, cal)
            out["changed"] += gm.stats["updated"] - before
        except Exception as exc:      # noqa: BLE001 - one event failing never stops the rest
            out["errors"].append(error_detail(exc))
    # Gone from the new account: a calendar is made again with its events, an event on its own.
    if any(db.get_target_id(user, i["source"], "calendar") for i in gone):
        try:
            gm._migrate_secondary_calendars(None)
            out["changed"] += gm.stats.get("recopied_missing", 0)
        except Exception as exc:      # noqa: BLE001 - the rest of the calendar is repaired without it
            out["errors"].append(error_detail(exc))
    lost = {(i["source"], i["target"]) for i in gone}
    for key, copy in db.mapped_ids(user, ("event",)).items() if lost else ():
        cal, _, eid = key.partition("::")
        there = "primary" if cal == "primary" else db.get_target_id(user, cal, "calendar")
        if (eid, copy) not in lost or not there:
            continue
        _stop_check()
        try:
            if not gm._event_on(gm.tgt, there, copy):
                event = gm._retry(lambda c=cal, e=eid: gm.src.events().get(calendarId=c, eventId=e).execute())
                db.forget_mapping(user, key, "event")
                gm.migrate_event(event, there, cal)
                out["changed"] += 1
        except Exception as exc:      # noqa: BLE001 - one event failing never stops the rest
            out["errors"].append(error_detail(exc))
    for item in missing:
        _stop_check()
        try:
            if item["type"] == "calendar":
                # Existing engine creates only missing owned calendars and
                # preserves normal import deduplication and source read guards.
                gm._migrate_secondary_calendars(None)
                out["changed"] += int(
                    bool(db.get_target_id(user, item["id"], "calendar"))
                )
            else:
                cal, separator, eid = item["id"].partition("::")
                if not separator:
                    raise RuntimeError("Unmapped event has no source calendar identity")
                destination = (
                    "primary"
                    if cal == "primary"
                    else db.get_target_id(user, cal, "calendar")
                )
                if not destination:
                    raise RuntimeError(
                        "Owned calendar must be mapped before its events"
                    )
                event = gm._retry(
                    lambda: gm.src.events().get(calendarId=cal, eventId=eid).execute()
                )
                gm.migrate_event(event, destination, cal)
                if not db.get_target_id(user, item["id"], "event"):
                    raise RuntimeError(
                        "Event import did not establish a target mapping"
                    )
                out["changed"] += 1
        except Exception as exc:
            out["errors"].append(error_detail(exc))
    done = set()
    for item in work:
        _stop_check()
        sid, tid, scope = item.get("source"), item.get("target"), item["scope"]
        if (sid, scope) in done:
            continue
        done.add((sid, scope))
        try:
            if not sid or not tid:
                raise RuntimeError(
                    "Calendar finding has no exact source/target identity"
                )
            if scope == "calendar-acl":
                if tid != (
                    "primary"
                    if sid == "primary"
                    else db.get_target_id(user, sid, "calendar")
                ):
                    raise RuntimeError("Calendar mapping changed before ACL repair")
                source_rules = pages(
                    reader,
                    lambda token: gm.src.acl().list(calendarId=sid, pageToken=token),
                    "items",
                )
                target_rules = pages(
                    reader,
                    lambda token: gm.tgt.acl().list(calendarId=tid, pageToken=token),
                    "items",
                )
                have = {whom(r): r for r in target_rules}
                for rule in source_rules:
                    if googles_own(rule, user):
                        continue
                    body = {"scope": dict(rule.get("scope", {})), "role": rule["role"]}
                    kind, value = (
                        body["scope"].get("type"),
                        body["scope"].get("value", ""),
                    )
                    if kind in ("user", "group"):
                        mapped = db.resolve_identity(value) or db.target_for_source_id(
                            value.lower(), ("group",)
                        )
                        if (
                            value.rsplit("@", 1)[-1].lower()
                            == settings.source_domain.lower()
                            and not mapped
                        ):
                            continue      # no account there to give it to
                        if (mapped or value).lower() == target.lower():
                            continue
                        body["scope"]["value"] = mapped or value
                    elif (
                        kind == "domain"
                        and value.lower() == settings.source_domain.lower()
                    ):
                        body["scope"]["value"] = settings.target_domain
                    key = (kind, body["scope"].get("value", "").lower())
                    existing = have.get(key)
                    if existing and existing.get("role") == body["role"]:
                        continue
                    if existing:
                        req = gm.tgt.acl().patch(
                            calendarId=tid,
                            ruleId=existing["id"],
                            body={"role": body["role"]},
                            sendNotifications=False,
                        )
                        _conditional(req, existing.get("etag"))
                    else:
                        gm._retry(
                            lambda: (
                                gm.tgt.acl()
                                .insert(
                                    calendarId=tid, body=body, sendNotifications=False
                                )
                                .execute()
                            )
                        )
                    # As the engine records what it gave: a share that ends in the old account ends here too.
                    db.log_audit(user, f"{sid}:{rule['scope'].get('value')}", "calendar_acl", "SUCCESS", f"role={body['role']}")
                    out["changed"] += 1
                # Extra target rules require explicit access reconciliation;
                # this handler does not revoke unrelated access silently.
            elif scope == "calendar-settings":
                source_entry = gm._retry(
                    lambda: gm.src.calendarList().get(calendarId=sid).execute()
                )
                here = target if tid == "primary" else tid      # as the engine: a patch through the alias is refused
                body, rgb = list_settings(source_entry, gm._retry(
                    lambda: gm.tgt.calendarList().get(calendarId=here).execute()))
                gm._retry(
                    lambda: (
                        gm.tgt.calendarList()
                        .patch(calendarId=here, body=body, colorRgbFormat=rgb)
                        .execute()
                    )
                )
                if sid != "primary":
                    metadata = gm._retry(
                        lambda: gm.src.calendars().get(calendarId=sid).execute()
                    )
                    gm._retry(
                        lambda: (
                            gm.tgt.calendars()
                            .patch(
                                calendarId=tid,
                                body={"description": "", **{      # Google leaves out an empty one
                                    k: metadata[k]
                                    for k in ("summary", "description", "timeZone")
                                    if k in metadata
                                }},
                            )
                            .execute()
                        )
                    )
                out["changed"] += 1
            elif scope == "subscription":
                if tid.rsplit("@", 1)[-1].lower() == settings.source_domain.lower():
                    raise RuntimeError(
                        "Shared calendar needs a mapped target identity before subscription repair"
                    )
                expected = (
                    db.get_target_id(user, sid, "calendar")
                    or db.target_for_source_id(sid.lower(), ("calendar",))
                    or db.resolve_identity(sid)
                    or sid
                )
                if tid.lower() != expected.lower():
                    raise RuntimeError(
                        "Shared calendar mapping changed before subscription repair"
                    )
                source_entry = gm._retry(
                    lambda: gm.src.calendarList().get(calendarId=sid).execute()
                )
                body, rgb = list_settings(source_entry)
                try:
                    body = list_settings(source_entry, gm._retry(
                        lambda: gm.tgt.calendarList().get(calendarId=tid).execute()
                    ))[0]
                except Exception as exc:

                    if status_of(exc) != 404:
                        raise
                    gm._retry(
                        lambda: (
                            gm.tgt.calendarList()
                            .insert(body={"id": tid, **body}, colorRgbFormat=rgb)
                            .execute()
                        )
                    )
                else:
                    gm._retry(
                        lambda: (
                            gm.tgt.calendarList()
                            .patch(calendarId=tid, body=body, colorRgbFormat=rgb)
                            .execute()
                        )
                    )
                out["changed"] += 1
            record(
                db,
                user,
                "calendar",
                sid,
                "RECHECK_REQUIRED",
                {"target": tid, "scope": scope},
            )
        except Exception as exc:
            out["errors"].append(error_detail(exc))
            record(
                db,
                user,
                "calendar",
                sid or "unknown",
                "NEEDS_ATTENTION",
                {"error": error_detail(exc)},
            )
    return out


def repair_directory(auth, db, settings, user, result, *, apply=False):
    """Reconcile only the exact mapped destination profile, then recheck it."""
    out = {"candidates": len(result.get("differences", [])), "changed": 0, "errors": []}
    if not out["candidates"] or not apply or settings.dry_run:
        return out
    try:
        import user_profiles

        target = _target(db, settings, user)
        report = user_profiles.sync_profiles(
            auth,
            db,
            settings,
            [(user, target)],
            apply=True,
            create_missing=False,
            catch_up=True,      # the check does not count what they changed there, so the repair of the rest leaves it
            progress=lambda message: None,
        )
        for row in report["profiles"]:
            if row.get("status") in ("UPDATED", "MATCHED"):
                out["changed"] += int(bool(row.get("changedFields")))
            else:
                out["errors"].append(
                    row.get("error") or "Profile reconciliation remains incomplete"
                )
        record(
            db,
            user,
            "directory",
            user,
            "NEEDS_ATTENTION" if out["errors"] else "RECHECK_REQUIRED",
            report,
        )
    except Exception as exc:
        out["errors"].append(error_detail(exc))
    return out
