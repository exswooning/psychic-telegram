"""A Sheet's structure finding is realigned before its protected-range editors (lesson 149): infinexcreation.com's
repair never converged (#968) because the editor step refuses while any other structure differs, and the cut merge
the catch-up's re-import left was nothing it could fix."""
import finding_repairs as F
import native_styles
from tests.conftest import SRC_USER, TGT_USER


def test_the_round_trip_losses_are_put_back_then_the_editors_and_the_time_kept(auth, db, settings, identity,
                                                                              monkeypatch):
    settings.source_read_only = True
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tid = tgt.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T08:23:14Z")
    tgt.store[tid]["ownedByMe"] = True          # the fake works this out on a listing only
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="Infinex Sales&Cost")
    order = []
    monkeypatch.setattr(native_styles, "realign", lambda kind, s, t, a, b, *x: order.append(("realign", kind, a, b)) or 3)
    monkeypatch.setattr(F, "_sheet_protection_editors", lambda *a: order.append(("editors",)) or {"changed": 0, "verified": 1})
    monkeypatch.setattr(auth, "api", lambda side, kind, user: (side, kind, user), raising=False)
    result = {"differences": [{"source": sid, "target": tid, "diffs": [
        "native Sheet structures differ", "sheets[1].merges[0].endColumnIndex: differs"]}]}
    out = F.repair_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert order == [("realign", "sheets", sid, tid), ("editors",)]
    assert out["changed"] == 3 and not out["errors"]
    assert tgt.store[tid]["modifiedTime"] == "2026-12-27T05:52:49Z"              # the write moved it; put back


def test_a_sheets_cell_difference_is_classified_and_sent_to_the_cell_repair(auth, db, settings, identity, monkeypatch):
    """Once the structure was put back, infinexcreation.com's Sheet read "native Sheet cell content/style differs" (the
    re-import's lost cell formats): unclassified, and no branch of the repair took it (lesson 149)."""
    import known_issues
    diff = "native Sheet cell content/style differs in 'Operation Cost '!A1:Z384"
    assert known_issues.classify("drive", {"diffs": [diff]}) == "drive.native_structure"
    settings.source_read_only = True
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tid = tgt.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tgt.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="Infinex Sales&Cost")
    called = []
    monkeypatch.setattr(F, "_content_repair", lambda *a: called.append(a[5:7]) or {"changed": 12, "verified": 1})
    out = F.repair_drive(auth, db, settings, SRC_USER, {"differences": [{"source": sid, "target": tid, "diffs": [diff]}]},
                         apply=True)
    assert called == [(sid, tid)] and out["changed"] == 12 and not out["errors"]


def test_the_cell_repair_puts_the_padding_back_after_its_rewrite(auth, db, settings, identity, monkeypatch):
    """The cell repair cleared every cell format and wrote the source's, which carry no padding (a native Sheet's
    default has it): on infinexcreation.com's imported copy every cell then read 2 px lower, and the repair's own
    check failed on every tab (lesson 151). Google leaves the first tab's id 0 out of its properties."""
    import copy
    from types import SimpleNamespace
    import native_repair
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tid = tgt.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    native = {"top": 2, "right": 3, "bottom": 2, "left": 3}

    def doc(pad, fmt):
        return {"properties": {"title": "Infinex Sales&Cost", "defaultFormat": {"padding": pad}},
                "sheets": [{"properties": {"title": "Operation Cost ", "gridProperties": {"rowCount": 2, "columnCount": 1}},
                            "data": [{"rowData": [{"values": [{"userEnteredValue": {"stringValue": "Total"},
                                                               "userEnteredFormat": fmt}]}]}]}]}
    sheets = {sid: doc(native, {"textFormat": {"bold": True}}),
              tid: doc({"left": 3, "right": 3}, {})}           # the import's default; the bold lost
    sent = []

    class Sheets:
        def spreadsheets(self):
            return self

        def batchUpdate(self, spreadsheetId, body):
            def run():
                tab = sheets[spreadsheetId]["sheets"][0]
                for r in body["requests"]:
                    sent.append(r)
                    (kind, req), = r.items()
                    assert req.get("range", req.get("start"))["sheetId"] == 0
                    if kind == "updateCells" and "rows" not in req:
                        tab["data"] = []
                    elif kind == "updateCells":
                        tab["data"].append({"rowData": copy.deepcopy(req["rows"])})
                    else:
                        for row in (row for block in tab["data"] for row in block["rowData"]):
                            for value in row.get("values", []):
                                value.setdefault("userEnteredFormat", {}).update(req["cell"]["userEnteredFormat"])
            return SimpleNamespace(execute=run)
    monkeypatch.setattr(auth, "api", lambda side, kind, user: Sheets(), raising=False)
    monkeypatch.setattr(native_repair, "read_sheet", lambda svc, fid, *a, **k: copy.deepcopy(sheets[fid]))
    sm, tm = F._meta(src, sid)[0], F._meta(tgt, tid)[0]
    out = native_repair.repair_sheet_cells(auth, db, settings, SRC_USER, TGT_USER, sid, tid, sm, tm, lambda: "backup")
    assert out["changed"] == 1 and any("repeatCell" in r for r in sent)
    assert sheets[tid]["sheets"][0]["data"][0]["rowData"][0]["values"][0]["userEnteredFormat"] == {
        "textFormat": {"bold": True}, "padding": native}


def test_a_rewrite_that_still_differs_keeps_its_time_and_is_not_tried_again(auth, db, settings, identity, monkeypatch):
    """Each pass rewrote infinexcreation.com's Sheet again: the write moved its modified time, the time was in the
    finding, so every pass read a new finding, made a new backup in the person's Drive and rewrote it (lesson 151)."""
    settings.source_read_only = True
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tid = tgt.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tgt.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="Infinex Sales&Cost")
    rewrites = []

    def rewrite(*a):
        rewrites.append(1)
        tgt.store[tid]["modifiedTime"] = "2026-12-27T10:19:01Z"
        tgt._mark(tid)
        raise RuntimeError("native Sheet entered values, formatting, or structures differ; original target backup retained")
    monkeypatch.setattr(F, "_content_repair", rewrite)
    result = {"differences": [{"source": sid, "target": tid,
                               "diffs": ["native Sheet cell content/style differs in 'Operation Cost '!A1:Z384"]}]}
    out = F.repair_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert rewrites == [1] and out["errors"]
    assert tgt.store[tid]["modifiedTime"] == "2026-12-27T05:52:49Z"          # the rewrite moved it; put back
    out = F.repair_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert rewrites == [1] and "lesson 151" in str(out["errors"][0])           # no second backup and rewrite
    src._mark(sid)                                                              # a new source version may be tried
    F.repair_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert rewrites == [1, 1]


def test_a_doc_whose_pages_look_different_gets_its_layout_back_or_goes_to_a_person(auth, db, settings, identity, monkeypatch):
    """infinexcreation.com's "Quotation Format" stayed different: no repair knew a Doc's pages (lesson 213)."""
    import native_styles
    settings.source_read_only = True
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Quotation Format", kind="document", mtime="2026-12-30T06:09:46Z")
    tid = tgt.add_native("Quotation Format", kind="document", mtime="2026-12-30T06:09:46Z")
    tgt.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="Quotation Format")
    monkeypatch.setattr(auth, "api", lambda side, kind, user: side, raising=False)
    found = {"differences": [{"source": sid, "target": tid, "diffs": ["page 1 renders differently"]}]}

    def realign(kind, s, t, a, b):
        assert (kind, s, t, a, b) == ("docs", "source", "target", sid, tid)
        tgt.store[tid]["modifiedTime"] = "2026-12-30T08:30:00Z"      # a write moves the file's time
        return 7
    monkeypatch.setattr(native_styles, "realign", realign)
    out = F.repair_drive(auth, db, settings, SRC_USER, found, apply=True)
    assert out["changed"] == 1 and not out["errors"] and not out["needsPerson"]
    assert tgt.store[tid]["modifiedTime"] == "2026-12-30T06:09:46Z"
    monkeypatch.setattr(native_styles, "realign", lambda *a: 0)
    out = F.repair_drive(auth, db, settings, SRC_USER, found, apply=True)
    assert out["changed"] == 0 and not out["errors"] and [p["source"] for p in out["needsPerson"]] == [sid]


def test_a_file_repaired_again_keeps_its_first_backup_only(auth, db, settings, identity, monkeypatch):
    """Each catch-up of an edited Sheet left another ".Repair backup" in chirag@infinexcreation.com's Drive (lesson 213)."""
    settings.source_read_only = True
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tid = tgt.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T05:52:49Z")
    tgt.store[tid]["ownedByMe"] = True
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="Infinex Sales&Cost")
    made, ok = [], [True]

    def rewrite(*a):
        bid = tgt.add_native(".Repair backup - Infinex Sales&Cost", kind="spreadsheet")
        tgt.store[bid]["appProperties"] = {"bitportRepairBackupOf": tid}
        made.append(bid)
        F.record(db, SRC_USER, "drive-backup", f"{sid}:{bid}", "RETAINED", {"target": tid, "backup": bid})
        if not ok[0]:
            raise RuntimeError("still differs; backup retained")
        return {"changed": 1, "verified": 1}
    monkeypatch.setattr(F, "_content_repair", rewrite)
    found = {"differences": [{"source": sid, "target": tid,
                              "diffs": ["native Sheet cell content/style differs in 'Expense Sheet'!A1:AA185"]}]}
    for _ in range(2):
        F.repair_drive(auth, db, settings, SRC_USER, found, apply=True)
        src._mark(sid)
    assert [bool(tgt.store[b].get("trashed")) for b in made] == [False, True]
    ok[0] = False                                    # a repair that did not check out keeps its backup
    F.repair_drive(auth, db, settings, SRC_USER, found, apply=True)
    assert [bool(tgt.store[b].get("trashed")) for b in made] == [False, True, False]
