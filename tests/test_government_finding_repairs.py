"""Live account 7 Drive finding families, exercised only against the isolated API fakes."""
from copy import deepcopy
from types import SimpleNamespace

import finding_repairs as F
import verification_repairs as Q
from external_access import marker
from tests.conftest import SRC_USER, TGT_USER


def _drive_result(**values):
    return {"differences": [], "notCopied": [], "errors": [], **values}


def _finish_clean_recheck(db, user):
    Q.enqueue_findings(db, user, {"drive": _drive_result(checked=1)})
    row = db.conn.execute("SELECT state FROM verification_repair_queue WHERE source_user=? AND service='drive'",
                          (user,)).fetchone()
    assert row["state"] == "RESOLVED"


def test_unique_matching_unrecorded_copy_is_adopted_and_queue_row_closes(auth, db, settings, identity):
    settings.source_read_only = True
    source = auth._get("source", "drive", SRC_USER)
    target = auth.target_drive(TGT_USER)
    sid = source.add_binary("record.pdf", data=b"same content")
    tid = target.add_binary("record.pdf", data=b"same content")
    source.store[sid]["createdTime"] = target.store[tid]["createdTime"] = "2026-11-20T10:00:00Z"
    item = {"type": "file", "id": sid, "status": "UNMAPPED_SOURCE",
            "copyResolution": {tid: False, "checkedAt": "2026-11-27T00:00:00Z",
                               "contentScope": "Size and MD5 matched; the file was not downloaded."}}
    Q.enqueue_findings(db, SRC_USER, {"drive": _drive_result(notCopied=[item])})

    got = F.repair_drive(auth, db, settings, SRC_USER, _drive_result(notCopied=[item]), apply=True)

    assert got["unrecorded_copies"]["changed"] == 1
    assert db.get_target_id(SRC_USER, sid, "file") == tid
    row = db.conn.execute("SELECT state FROM verification_repair_queue WHERE item_id=?", (sid,)).fetchone()
    assert row["state"] == "RESOLVED"


def test_ambiguous_matching_unrecorded_copies_are_listed_for_a_person(auth, db, settings, identity):
    settings.source_read_only = True
    source = auth._get("source", "drive", SRC_USER)
    target = auth.target_drive(TGT_USER)
    sid = source.add_binary("record.pdf", data=b"same content")
    a = target.add_binary("record.pdf", data=b"same content")
    b = target.add_binary("record.pdf", data=b"same content")
    for fid in (sid, a, b):
        (source if fid == sid else target).store[fid]["createdTime"] = "2026-11-20T10:00:00Z"
    item = {"type": "file", "id": sid, "status": "UNMAPPED_SOURCE", "copyResolution": {"contentScope": "Size and MD5 matched"}}
    Q.enqueue_findings(db, SRC_USER, {"drive": _drive_result(notCopied=[item])})

    got = F.repair_drive(auth, db, settings, SRC_USER, _drive_result(notCopied=[item]), apply=True)

    assert not db.get_target_id(SRC_USER, sid, "file")
    assert got["unrecorded_copies"]["needsPerson"] == [{
        "source": sid, "reason": "2 target copies match; choose one manually"}]
    row = db.conn.execute("SELECT state FROM verification_repair_queue WHERE item_id=?", (sid,)).fetchone()
    assert row["state"] == "QUEUED"


class _Call:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class _Sheets:
    def __init__(self, document):
        self.document = deepcopy(document)
        self.reads = 0
        self.writes = []

    def spreadsheets(self):
        return self

    def get(self, spreadsheetId, **_):
        self.reads += 1
        return _Call(lambda: deepcopy(self.document))

    def batchUpdate(self, spreadsheetId, body):
        self.writes.append(deepcopy(body))

        def apply():
            for request in body["requests"]:
                update = request["updateProtectedRange"]
                wanted = update["protectedRange"]
                for sheet in self.document["sheets"]:
                    for protected in sheet.get("protectedRanges", []):
                        if protected["protectedRangeId"] == wanted["protectedRangeId"]:
                            editors = protected.setdefault("editors", {})
                            editors.update(deepcopy(wanted["editors"]))
            return {}
        return _Call(apply)


def _sheet_doc(sheet_id, editors):
    return {"sheets": [{"properties": {"sheetId": sheet_id, "title": "Data"},
        "protectedRanges": [{"protectedRangeId": sheet_id + 10,
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 2},
            "description": "locked rows", "warningOnly": False,
            "editors": deepcopy(editors)}]}]}


def test_sheet_structure_repair_removes_only_extra_target_editors(auth, db, settings, identity, monkeypatch):
    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_native("Protected", kind="spreadsheet")
    tid = target_drive.add_native("Protected", kind="spreadsheet")
    target_drive.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file")
    source_sheet = _Sheets(_sheet_doc(1, {"users": [SRC_USER], "groups": []}))
    target_sheet = _Sheets(_sheet_doc(9, {"users": [TGT_USER, "extra@tenantb.com"], "groups": []}))
    monkeypatch.setattr(auth, "api", lambda side, name, user: source_sheet if side == "source" else target_sheet)
    report = _drive_result(differences=[{"source": sid, "target": tid, "diffs": [
        "native Sheet structures differ",
        "sheets[0].protectedRanges[0].editors: extra on target"]}])
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)

    assert got["changed"] == 1, got
    assert source_sheet.writes == []
    assert len(target_sheet.writes) == 1
    assert target_sheet.document["sheets"][0]["protectedRanges"][0]["editors"]["users"] == [TGT_USER]
    _finish_clean_recheck(db, SRC_USER)


def test_prior_non_cell_sheet_failure_runs_the_same_target_only_repair(auth, db, settings, identity, monkeypatch):
    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_native("Protected", kind="spreadsheet")
    tid = target_drive.add_native("Protected", kind="spreadsheet")
    target_drive.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file")
    source_sheet = _Sheets(_sheet_doc(1, {"users": [SRC_USER], "groups": []}))
    target_sheet = _Sheets(_sheet_doc(9, {"users": [TGT_USER, "extra@tenantb.com"], "groups": []}))
    monkeypatch.setattr(auth, "api", lambda side, name, user: source_sheet if side == "source" else target_sheet)
    report = _drive_result(errors=[f"Repair remains incomplete: {sid}: Non-cell native Sheet features differ; a lossless structure repair is required"])
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)

    assert got["candidates"] == 1 and got["changed"] == 1, got
    assert source_sheet.writes == [] and len(target_sheet.writes) == 1
    _finish_clean_recheck(db, SRC_USER)


class _Forms:
    def __init__(self, title):
        self.form = {"formId": "form", "info": {"title": title}}
        self.writes = []

    def forms(self):
        return self

    def get(self, formId):
        return _Call(lambda: deepcopy(self.form))

    def batchUpdate(self, formId, body):
        self.writes.append(deepcopy(body))

        def apply():
            for request in body["requests"]:
                self.form["info"].update(request["updateFormInfo"]["info"])
            return {}
        return _Call(apply)


def test_form_title_is_repaired_on_target_only(auth, db, settings, identity, monkeypatch):
    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_native("Untitled form", kind="form")
    tid = target_drive.add_native("Untitled form", kind="form")
    target_drive.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file")
    source_form, target_form = _Forms("Source title"), _Forms("Untitled form")
    monkeypatch.setattr(auth, "api", lambda side, name, user: source_form if side == "source" else target_form)
    report = _drive_result(differences=[{"source": sid, "target": tid, "diffs": ["Form title differs"]}])
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)

    assert got["changed"] == 1, got
    assert source_form.writes == []
    assert target_form.form["info"]["title"] == "Source title"
    assert target_form.writes == [{"requests": [{"updateFormInfo": {
        "info": {"title": "Source title"}, "updateMask": "title"}}]}]
    _finish_clean_recheck(db, SRC_USER)


def test_external_shortcut_is_created_even_when_fallback_needs_person_review(auth, db, settings, identity, monkeypatch):
    import external_access

    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_binary("outside.pdf", data=b"source")
    fallback = target_drive.add_binary("outside.pdf", data=b"source")
    db.record_mapping(SRC_USER, sid, fallback, "file")
    target_root = target_drive.root_id

    def inspect(_auth, _db, _settings, _user, _target, source_id, copy_id):
        shortcuts = [f for f in target_drive.store.values()
                     if f.get("mimeType") == "application/vnd.google-apps.shortcut"
                     and (f.get("shortcutDetails") or {}).get("targetId") == source_id]
        return {"source": source_id, "target": copy_id, "name": "outside.pdf",
                "accessState": "MATCHED", "shortcutState": "MATCHED" if shortcuts else "REQUIRED",
                "fallbackState": "REVIEW_SHARED_FALLBACK", "originalAccessVerified": bool(shortcuts),
                "expectedParent": target_root, "owners": ["owner@outside.test"]}

    monkeypatch.setattr(external_access, "inspect_one", inspect)
    report = {"differences": [{"source": sid, "target": fallback, "item": "outside.pdf",
                               "scope": "external-original-access",
                               "diffs": ["external original shortcut missing or placement differs",
                                         "external fallback has unreviewed sharing"]}]}
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = external_access.repair(auth, db, settings, SRC_USER, report)

    shortcuts = [f for f in target_drive.store.values()
                 if f.get("mimeType") == "application/vnd.google-apps.shortcut"
                 and (f.get("shortcutDetails") or {}).get("targetId") == sid]
    assert len(shortcuts) == 1 and shortcuts[0]["parents"] == [target_root]
    row = db.conn.execute("SELECT issue,state FROM verification_repair_queue WHERE item_id=?", (sid,)).fetchone()
    assert row["issue"] == "drive.external_copy" and row["state"] == "QUEUED"
    assert got["changed"] == 1
    assert got["needsPerson"] == [{"source": sid,
        "reason": "Retained fallback has other grants; review is required before accepting original-reference mode"}]
    assert "Retained fallback has other grants" in got["errors"][0]


def test_external_shortcut_in_wrong_target_folder_is_moved(auth, db, settings, identity, monkeypatch):
    import external_access

    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_binary("outside.pdf", data=b"source")
    fallback = target_drive.add_binary("outside.pdf", data=b"source")
    old_folder = target_drive.add_folder("Old")
    db.record_mapping(SRC_USER, sid, fallback, "file")
    shortcut = target_drive.add_shortcut("old name", sid, old_folder)
    m = marker(SRC_USER, TGT_USER, sid)
    target_drive.store[shortcut]["appProperties"] = {"bitportExternalOriginal": m}
    target_root = target_drive.root_id

    def inspect(_auth, _db, _settings, _user, _target, source_id, copy_id):
        current = target_drive.store[shortcut]
        matched = current.get("parents") == [target_root] and current.get("name") == "outside.pdf"
        return {"source": source_id, "target": copy_id, "name": "outside.pdf",
                "accessState": "MATCHED", "shortcutState": "MATCHED" if matched else "NEEDS_REVIEW",
                "shortcutId": shortcut, "fallbackState": "PRIVATE_COPY_RETAINED",
                "originalAccessVerified": matched, "expectedParent": target_root,
                "owners": ["owner@outside.test"]}

    monkeypatch.setattr(external_access, "inspect_one", inspect)
    report = {"sharing": {"external": {"items": [{"source": sid, "target": fallback, "status": "DIFFERENCES"}]}}}

    got = external_access.repair(auth, db, settings, SRC_USER, report)

    assert target_drive.store[shortcut]["parents"] == [target_root]
    assert target_drive.store[shortcut]["name"] == "outside.pdf"
    assert got["changed"] == 1 and got["verified"] == 1
    assert db.get_target_id(SRC_USER, sid, "external_shortcut") == shortcut


def test_script_upload_question_and_sheet_tab_findings_are_named_for_a_person(auth, db, settings, identity):
    settings.source_read_only = True
    source = auth._get("source", "drive", SRC_USER)
    target = auth.target_drive(TGT_USER)
    script_s = source.add_native("Project", kind="script")
    script_t = target.add_native("Project", kind="script")
    form_s = source.add_native("Survey", kind="form")
    form_t = target.add_native("Survey", kind="form")
    sheet_s = source.add_native("Linked sheet", kind="spreadsheet")
    sheet_t = target.add_native("Linked sheet", kind="spreadsheet")
    for sid, tid in ((script_s, script_t), (form_s, form_t), (sheet_s, sheet_t)):
        db.record_mapping(SRC_USER, sid, tid, "file")
    report = _drive_result(
        differences=[
            {"source": script_s, "target": script_t, "diffs": ["script project differs: 2 file(s) -> 3, or their code"]},
            {"source": form_s, "target": form_t, "diffs": ["2 file-upload question(s) not carried: no API can create one"]},
        ],
        errors=[f"Repair remains incomplete: {sheet_s}: Sheet tabs differ; lossless tab repair must preserve existing gid references"],
    )
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)

    assert {row["issue"] for row in db.conn.execute(
        "SELECT issue FROM verification_repair_queue WHERE source_user=?", (SRC_USER,))} >= {
            "drive.script_project", "drive.form_upload_question", "drive.sheet_tabs"}
    reasons = {row["source"]: row["reason"] for row in got["needsPerson"]}
    assert "Apps Script project-write scope" in reasons[script_s]
    assert "Forms API cannot create it" in reasons[form_s]
    assert "gid references" in reasons[sheet_s]


def test_external_parent_mapping_failure_is_named_and_kept_for_a_person(auth, db, settings, identity, monkeypatch):
    import external_access

    settings.source_read_only = True
    source = auth._get("source", "drive", SRC_USER)
    target = auth.target_drive(TGT_USER)
    sid = source.add_binary("outside.pdf", data=b"source")
    copy_id = target.add_binary("outside.pdf", data=b"source")
    db.record_mapping(SRC_USER, sid, copy_id, "file")

    def no_parent(*_args, **_kwargs):
        raise RuntimeError("Visible source parent has no mapped target folder")

    monkeypatch.setattr(external_access, "inspect_one", no_parent)
    report = _drive_result(errors=[f"Repair remains incomplete: {sid}: Visible source parent has no mapped target folder"])

    got = Q.scoped_repair(auth, db, settings, SRC_USER, {"drive": report}, progress=lambda *_: None)

    assert got["external_access"]["needsPerson"] == [{"source": sid,
        "reason": "Map the visible source parent folder to the target, then rerun shortcut placement."}]
    assert not [f for f in target.store.values() if f.get("mimeType") == "application/vnd.google-apps.shortcut"]


def test_a_comment_repair_puts_the_modified_time_back_and_checks_it_late(auth, db, settings, identity, monkeypatch):
    """F-suspend (VM, 28 Nov 2026): the acceptance repair wrote the comments a suspension had refused, moved five
    files' times, and its own re-check then failed the user -- holding their mail and calendar."""
    import drive_engine
    settings.source_read_only = True
    calls = []
    monkeypatch.setattr(drive_engine.DriveMigrator, "_sync_comments", lambda self, s, t: 2)
    monkeypatch.setattr(drive_engine.DriveMigrator, "_restore_modified_time",
                        lambda self, t, item, n, late_bump=False: calls.append(("restore", t, item["modifiedTime"], late_bump)))
    monkeypatch.setattr(drive_engine.DriveMigrator, "_verify_modified_times", lambda self: calls.append(("late",)))
    source, target = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    pairs = []
    for name in ("a", "b"):
        sid, tid = source.add_native(name, kind="document"), target.add_native(name, kind="document")
        db.record_mapping(SRC_USER, sid, tid, "file")
        pairs.append((sid, tid))
    diffs = [{"source": s, "target": t, "scope": "drive-comments", "diffs": ["comment thread missing"]} for s, t in pairs]
    got = F.repair_drive(auth, db, settings, SRC_USER, _drive_result(differences=diffs), apply=True)
    assert got["changed"] == 4
    assert [c[0] for c in calls] == ["restore", "restore", "late"]       # one late check, after every write
    assert all(c[3] is True for c in calls if c[0] == "restore")


def test_the_pass_retry_incident_uses_a_severity_the_table_accepts(settings, monkeypatch):
    import pass_retry
    import run_watch
    seen = {}
    monkeypatch.setattr(run_watch, "open_incident", lambda **k: seen.update(k) or (1, True))
    pass_retry._incident(settings, "pass_unexplained", "t", "s", "f")
    assert seen["severity"] in ("info", "warn", "error")


def test_a_contact_added_on_the_source_after_the_run_is_copied_by_the_repair(auth, db, settings, identity, monkeypatch):
    """err:contacts.unmapped_source (VM, 29 Nov 2026): the check read INCOMPLETE (an unmapped source contact cannot be
    matched safely) and nothing copied it; the contacts pass copies it and adopts any earlier copy by its marker."""
    import contacts_engine
    settings.source_read_only = True
    ran = []
    monkeypatch.setattr(contacts_engine.ContactsMigrator, "run", lambda self: ran.append(self.source_user) or {"contacts": 1})
    per = {"contacts": {"unmappedSource": 1, "errors": ["1 source contact(s) have no ledger mapping"], "missing": []}}
    out = F.recopy_gone_items(auth, db, settings, SRC_USER, per)
    assert ran == [SRC_USER] and out["recopied"] == ["contacts"] and out["changed"] == 1


def test_a_repaired_grant_puts_the_source_modified_time_back(auth, db, settings, identity):
    """Drive moves a file's modifiedTime the moment a grant lands; the repair's own grant must not leave it moved."""
    import os
    settings.source_read_only = True
    source = auth._get("source", "drive", SRC_USER)
    target = auth.target_drive(TGT_USER)
    sid = source.add_binary("shared.pdf", data=b"x")
    tid = target.add_binary("shared.pdf", data=b"x")
    target.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file")
    source.store[sid]["modifiedTime"] = "2026-12-08T03:33:25.139Z"
    target.store[tid]["modifiedTime"] = "2026-12-08T03:33:25.139Z"
    source.add_permission(sid, "domain", "reader", domain=os.getenv("SOURCE_DOMAIN"))
    real_create = type(target.permissions()).create

    def create_and_bump(self, **kw):          # what Drive does to the file's time on a grant
        target.store[kw["fileId"]]["modifiedTime"] = "2026-12-08T22:25:11.993Z"
        return real_create(self, **kw)
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(type(target.permissions()), "create", create_and_bump)
    try:
        report = _drive_result(differences=[{"source": sid, "target": tid,
                                             "diffs": ["grant missing on the target: ['domain', 'x', 'reader']"]}])
        got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)
    finally:
        mp.undo()
    assert got["changed"] == 1, got
    assert target.store[tid]["modifiedTime"] == "2026-12-08T03:33:25.139Z"


def test_a_source_form_with_no_title_is_a_named_google_limit(auth, db, settings, identity, monkeypatch):
    """infinexcreation.com, 26 Dec 2026: a Form with only a file name has no title, and Google leaves it out of
    the answer. Read as "Source Form title is unavailable"; it is a named Google limit now: the Forms API refuses
    an empty title (lesson 117)."""
    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_native("Brief", kind="form")
    tid = target_drive.add_native("Brief", kind="form")
    target_drive.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file")
    source_form, target_form = _Forms("ignored"), _Forms("Brief")
    source_form.form["info"] = {"documentTitle": "Brief"}            # no title key at all
    monkeypatch.setattr(auth, "api", lambda side, name, user: source_form if side == "source" else target_form)
    report = _drive_result(differences=[{"source": sid, "target": tid, "diffs": ["Form title differs"]}])
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)

    assert got["changed"] == 0 and target_form.writes == [] and source_form.writes == [], got
    assert any("has no title" in str(e) for e in got.get("errors") or []), got
    import known_issues
    assert known_issues.classify("drive", "Repair remains incomplete: X: the source Form has no title, and "
                                 "Google's Forms API requires one") == "drive.form_untitled"


def test_a_relinked_responses_sheets_extra_tab_is_named_the_accepted_relink(auth, db, settings, identity, monkeypatch):
    """infinexcreation.com, 26 Dec 2026: relinking the copied Form added "Form Responses 2" as the target's first tab,
    and the protected-range repair stopped "Sheet tabs differ", an unnamed failure. It is the accepted relink tab
    (drive.form_relinked), said so, and nothing is written (lesson 117)."""
    import known_issues
    settings.source_read_only = True
    source_drive = auth._get("source", "drive", SRC_USER)
    target_drive = auth.target_drive(TGT_USER)
    sid = source_drive.add_native("Form (Responses)", kind="spreadsheet")
    tid = target_drive.add_native("Form (Responses)", kind="spreadsheet")
    target_drive.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file")
    db.log_audit(SRC_USER, "form-src", "form_link", "RELINKED", f"RELINKED: target form form-tgt -> sheet {tid}")
    source_sheet = _Sheets(_sheet_doc(1, {"users": [SRC_USER], "groups": []}))
    doc = _sheet_doc(9, {"users": [TGT_USER, "extra@tenantb.com"], "groups": []})
    doc["sheets"].insert(0, {"properties": {"sheetId": 50, "title": "Form Responses 2"}})
    target_sheet = _Sheets(doc)
    monkeypatch.setattr(auth, "api", lambda side, name, user: source_sheet if side == "source" else target_sheet)
    report = _drive_result(differences=[{"source": sid, "target": tid, "diffs": [
        "native Sheet structures differ", "sheets[0].protectedRanges: missing on target"]}])
    Q.enqueue_findings(db, SRC_USER, {"drive": report})

    got = F.repair_drive(auth, db, settings, SRC_USER, report, apply=True)

    assert got["changed"] == 0 and target_sheet.writes == [] and source_sheet.writes == [], got
    errors = [str(e) for e in got.get("errors") or []]
    assert errors and all(known_issues.classify("drive", "Repair remains incomplete: " + e) == "drive.form_relinked"
                          for e in errors), errors
