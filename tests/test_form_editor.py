"""form_editor: what the Forms editor must change on a copied Form, and that it leaves the target as it found it
but for those changes (infinexcreation.com, 26 Dec 2026, lesson 133)."""
import copy
import json

import form_editor as FE
from db import bulk_seed_identities
from tests.conftest import SRC_USER, TGT_USER


def _q(title, kind, **extra):
    return {"title": title, "questionItem": {"question": {kind: extra.get("body", {}), **({"required": True}
                                                                                          if extra.get("required") else {})}}}


UPLOAD = _q("Upload your Logos and Brand Assets", "fileUploadQuestion", required=True,
            body={"folderId": "src-folder", "types": ["ANY"], "maxFiles": 5, "maxFileSize": "104857600"})
SOURCE = {"info": {"title": ""}, "items": [
    _q("Priority platforms", "choiceQuestion"), UPLOAD, _q("Top 3-5 Priority Products", "textQuestion"),
    _q("Pricing, Packages & Promotional Offers\nAre there specific combo deals? ", "textQuestion")]}
COPY = {"info": {"title": "Requirement Collection Form"}, "items": [   # what the API rebuild leaves
    _q("Priority platforms", "choiceQuestion"), _q("Top 3-5 Priority Products", "textQuestion"),
    _q("Pricing, Packages & Promotional Offers Are there specific combo deals?", "textQuestion")]}


def test_the_plan_names_the_upload_question_the_line_break_and_the_empty_title():
    p = FE.plan(SOURCE, COPY)
    assert p["uploads"] == [{"after": "Priority platforms", "title": "Upload your Logos and Brand Assets",
                             "required": True, "types": ["ANY"], "maxFiles": 5, "maxFileSize": "104857600"}]
    assert p["breaks"] == [{"flat": "Pricing, Packages & Promotional Offers Are there specific combo deals?",
                            "lines": ["Pricing, Packages & Promotional Offers", "Are there specific combo deals? "]}]
    assert p["clear_title"] is True


def test_a_form_the_editor_already_fixed_needs_nothing():
    fixed = copy.deepcopy(SOURCE)
    fixed["items"][1]["questionItem"]["question"]["fileUploadQuestion"]["folderId"] = "its-own-folder"
    fixed["info"] = {}
    assert FE.plan(SOURCE, fixed) == {"uploads": [], "breaks": [], "clear_title": False}


class _Forms:
    def __init__(self, forms):
        self.forms_by_id = forms

    def forms(self):
        return self

    def get(self, formId):
        return type("C", (), {"execute": lambda s: copy.deepcopy(self.forms_by_id[formId])})()


def _ledger(db, auth):
    import verification_repairs
    bulk_seed_identities(db, [(SRC_USER, TGT_USER)])
    tgt = auth.target_drive(TGT_USER)
    form = tgt.add_binary("Requirement Collection Form")
    db.record_mapping(SRC_USER, "srcForm", form, "file")
    verification_repairs.ensure(db)
    with db.write() as conn:
        conn.execute("INSERT INTO verification_repair_queue (source_user,service,finding_key,category,item_id,state,"
                     "detail,first_seen,last_seen,issue) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (SRC_USER, "drive", "k", "differences", "srcForm", "QUEUED",
                      json.dumps({"diffs": ["1 file-upload question(s) not carried: no API can create one"]}),
                      "t", "t", "drive.form_upload_question"))
    return tgt, form


def test_an_edit_leaves_no_access_and_no_moved_time_behind(monkeypatch, auth, db, settings):
    tgt, form = _ledger(db, auth)
    before = tgt.store[form]["modifiedTime"]
    monkeypatch.setattr("scope_guard._console_login", lambda st, side: {"DWD_EMAIL": "admin@tenantb.com", "DWD_PASSWORD": "x"})
    forms = {"srcForm": SOURCE, form: copy.deepcopy(COPY)}
    monkeypatch.setattr(auth, "api", lambda tenant, name, user: _Forms(forms))
    seen = {}

    def run_script(admin, todo):
        seen.update(admin=admin, plans=[f["plan"] for f in todo],
                    perms=[p.get("emailAddress") for p in tgt.perms.get(form, [])])
        forms[form] = copy.deepcopy(SOURCE)          # what the editor leaves
        tgt.store[form]["modifiedTime"] = "2026-12-26T15:26:47Z"
        return [form]

    out = FE.edit(auth, db, settings, apply=True, run_script=run_script)

    assert out["edited"] == [form] and not out["errors"], out["errors"]
    assert "admin@tenantb.com" in seen["perms"] and seen["plans"][0]["clear_title"]
    assert "admin@tenantb.com" not in [p.get("emailAddress") for p in tgt.perms.get(form, [])]
    assert tgt.store[form]["modifiedTime"] == before
    assert db.get_audit(SRC_USER, "srcForm", "form_editor")["status"] == FE.STATUS


def test_an_edit_that_did_not_take_is_an_error_not_a_success(monkeypatch, auth, db, settings):
    tgt, form = _ledger(db, auth)
    monkeypatch.setattr("scope_guard._console_login", lambda st, side: {"DWD_EMAIL": "admin@tenantb.com", "DWD_PASSWORD": "x"})
    monkeypatch.setattr(auth, "api", lambda tenant, name, user: _Forms({"srcForm": SOURCE, form: COPY}))
    out = FE.edit(auth, db, settings, apply=True, run_script=lambda admin, todo: [form])
    assert out["edited"] == [] and "still to change after the editor" in out["errors"][0]
    assert "admin@tenantb.com" not in [p.get("emailAddress") for p in tgt.perms.get(form, [])]


def test_a_dry_run_lists_without_a_browser(monkeypatch, auth, db, settings):
    tgt, form = _ledger(db, auth)
    monkeypatch.setattr(auth, "api", lambda tenant, name, user: _Forms({"srcForm": SOURCE, form: COPY}))
    out = FE.edit(auth, db, settings, apply=False, run_script=lambda *a: (_ for _ in ()).throw(AssertionError("ran")))
    assert [f["targetForm"] for f in out["forms"]] == [form]


def test_repair_edits_only_with_a_kept_admin_login(monkeypatch, auth, db, settings):
    import repair
    import subprocess
    _ledger(db, auth)
    settings.account_id = 13
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("launched")))
    monkeypatch.setattr("scope_guard._console_login", lambda st, side: {})
    out = repair.edit_forms(db, settings, apply=True)
    assert out["pending"] == 1 and "no kept admin login" in out["errors"][0]
