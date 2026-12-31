"""The answer Sheet of a relinked Form (lesson 219). Linking a copied Form to its copied Sheet makes Google put the Form's
own tab in front. The check accepted such a Sheet without comparing a cell (infinexcreation.com, 30 Dec 2026: the headings
black on purple in the new account, white in the old one), and a catch-up would have imported the old Sheet over it as soon
as someone answered the old Form, the tab with the new Form's answers with it."""
import copy
from types import SimpleNamespace

import pytest

import drive_engine
import finding_repairs as F
import known_issues
import native_repair as nr
import native_styles as ns
import verify_sample as V
from tests.conftest import SRC_USER, TGT_USER

SHEET = "application/vnd.google-apps.spreadsheet"
NATIVE = {"top": 2, "right": 3, "bottom": 2, "left": 3}
OLD_FILE, NEW_FILE = "s" * 33, "t" * 33
URL = "https://drive.google.com/open?id="


def _cell(value, imported=False):
    fmt = {"textFormat": {"link": {"uri": value}}} if value.startswith("http") else {}
    if imported:       # what the import writes on every cell: it hides the look the table gives them
        fmt = {**fmt, "padding": NATIVE, "horizontalAlignment": "LEFT",
               "textFormat": {**fmt.get("textFormat", {}), "foregroundColorStyle": {"themeColor": "TEXT"}, "fontFamily": "Roboto"}}
    return {"userEnteredValue": {"stringValue": value}, **({"userEnteredFormat": fmt} if fmt else {})}


def _tab(gid, title, rows, index=0, imported=False, height=6):
    span = {"sheetId": gid, "startRowIndex": 0, "endRowIndex": len(rows), "startColumnIndex": 0, "endColumnIndex": 3}
    return {"properties": {"sheetId": gid, "title": title, "index": index, "sheetType": "GRID",
                           "gridProperties": {"rowCount": height, "columnCount": 3, "frozenRowCount": 1}},
            "tables": [{"tableId": f"table{gid}", "range": dict(span)}],
            "bandedRanges": [{"bandedRangeId": gid + 1, "range": dict(span), "rowProperties": {"headerColor": {"red": 0.35}}}],
            "data": [{"rowData": [{"values": [_cell(v, imported) for v in row]} for row in rows]}]}


HEAD, FIRST = ["Timestamp", "Name", "Plan"], ["12/8/2025", "Asha", URL + OLD_FILE]
LATER = ["12/30/2026", "Bikash", "-"]


def _old(*rows, height=6):
    return {"properties": {"title": "Requirement (Responses)", "timeZone": "Asia/Kathmandu", "defaultFormat": {"padding": NATIVE}},
            "sheets": [_tab(11, "Form Responses 1", rows, height=height)]}


def _new(*rows, answers=(), imported=False):
    return {"properties": {"title": "Requirement (Responses)", "timeZone": "Asia/Kathmandu",
                           "defaultFormat": {"padding": {"left": 3, "right": 3}}},
            "sheets": [_tab(50, "Form Responses 2", [HEAD, *answers]),
                       _tab(15, "Form Responses 1", rows, index=1, imported=imported)]}


class Sheets:
    """spreadsheets.get and batchUpdate over whole documents. A batch is applied as Google does: whole or not at all."""

    def __init__(self, **docs):
        self.docs, self.writes = docs, []

    def spreadsheets(self):
        return self

    def get(self, spreadsheetId, ranges=None, includeGridData=False, fields=""):
        def read():
            doc = copy.deepcopy(self.docs[spreadsheetId])
            if ranges:
                doc["sheets"] = [s for s in doc["sheets"] if ranges[0].startswith(f"'{s['properties']['title']}'!")]
            for s in doc["sheets"] if not includeGridData else ():
                del s["data"]
            return doc
        return SimpleNamespace(execute=read)

    def batchUpdate(self, spreadsheetId, body):
        def run():
            doc = copy.deepcopy(self.docs[spreadsheetId])
            tabs = {s["properties"]["sheetId"]: s for s in doc["sheets"]}
            for request in body["requests"]:
                (verb, req), = request.items()
                if verb == "updateSheetProperties":
                    tabs[req["properties"]["sheetId"]]["properties"]["gridProperties"].update(req["properties"]["gridProperties"])
                elif verb == "updateTable":
                    assert req["fields"] == "range"
                    tab = tabs[req["table"]["range"]["sheetId"]]
                    assert req["table"]["range"]["endRowIndex"] <= tab["properties"]["gridProperties"]["rowCount"]
                    assert tab["tables"][0]["tableId"] == req["table"]["tableId"]
                    tab["tables"][0]["range"] = tab["bandedRanges"][0]["range"] = req["table"]["range"]      # its bands go with it
                elif verb == "updateCells" and "textFormatRuns" in req["fields"]:
                    assert set(req["range"]) == {"sheetId"} and "start" not in req      # the whole tab
                    rows = copy.deepcopy(req["rows"])
                    for cell in (c for row in rows for c in row.get("values", [])):
                        own = cell.get("userEnteredFormat") or {}
                        if (own.get("textFormat") or {}).pop("link", None) and not own["textFormat"]:
                            del own["textFormat"]      # the runs win, even none (measured 31 Dec 2026, lesson 223)
                    tabs[req["range"]["sheetId"]]["data"] = [{"rowData": rows}]
                elif verb == "updateCells":      # one cell's own link, then its look
                    at, own = req["range"], req["rows"][0]["values"][0]["userEnteredFormat"]["textFormat"]
                    assert (at["endRowIndex"] - at["startRowIndex"], at["endColumnIndex"] - at["startColumnIndex"]) == (1, 1)
                    cell = tabs[at["sheetId"]]["data"][0]["rowData"][at["startRowIndex"]]["values"][at["startColumnIndex"]]
                    text = cell.setdefault("userEnteredFormat", {}).setdefault("textFormat", {})
                    for field in (f.rpartition(".")[2] for f in req["fields"].split(",")):
                        text.pop(field, None)
                    text.update(own)
                    if "link" in own:      # Google does these by itself
                        text.update(underline=True, foregroundColorStyle={"themeColor": "LINK"})
                        cell["userEnteredFormat"]["hyperlinkDisplayType"] = "LINKED"
                elif verb == "repeatCell":
                    tab = tabs[req["range"]["sheetId"]]
                    grid, rows = tab["properties"]["gridProperties"], tab["data"][0]["rowData"]
                    rows += [{} for _ in range(grid["rowCount"] - len(rows))]
                    for row in rows:
                        cells = row.setdefault("values", [])
                        cells += [{} for _ in range(grid["columnCount"] - len(cells))]
                        for cell in cells:
                            cell.setdefault("userEnteredFormat", {}).update(copy.deepcopy(req["cell"]["userEnteredFormat"]))
                else:
                    raise AssertionError(f"not expected here: {verb}")
            self.docs[spreadsheetId] = doc
            self.writes.append(body["requests"])
        return SimpleNamespace(execute=run)


@pytest.fixture
def world(auth, db, settings, identity, monkeypatch):
    """One old answer Sheet and its copy, with the copied Form linked to it."""
    settings.source_read_only = True
    src, tgt = auth._get("source", "drive", SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Requirement (Responses)", kind="spreadsheet", mtime="2026-12-30T08:00:00Z")
    tid = tgt.add_native("Requirement (Responses)", kind="spreadsheet", mtime="2026-12-07T17:38:48Z")
    tgt.store[tid]["ownedByMe"] = True          # the fake works this out on a listing only
    db.record_mapping(SRC_USER, sid, tid, "file", source_name="Requirement (Responses)")
    db.record_mapping(SRC_USER, OLD_FILE, NEW_FILE, "file")
    db.log_audit(SRC_USER, "form-src", "form_link", "RELINKED", f"RELINKED: target form form-tgt -> sheet {tid}")
    sheets, linked = Sheets(), {}
    forms = SimpleNamespace(forms=lambda: SimpleNamespace(
        get=lambda formId, fields: SimpleNamespace(execute=lambda: {"linkedSheetId": linked.get(formId)})))
    monkeypatch.setattr(auth, "api", lambda side, name, user: forms if name == "forms" else sheets, raising=False)

    def check():
        v = object.__new__(V.Verifier)
        v._x, v._native_pace, v.auth, v.db = (lambda fn: fn()), (lambda *a: None), auth, db
        v.src_user, v.tgt_user = SRC_USER, TGT_USER
        return v._content_unbounded(None, None, sid, tid, {"mimeType": SHEET}, {}, {})
    return SimpleNamespace(src=src, tgt=tgt, sid=sid, tid=tid, sheets=sheets, check=check, db=db, linked=linked,
                           own=lambda: sheets.docs[tid]["sheets"][0])


MAPPED = ["12/8/2025", "Asha", URL + NEW_FILE]


@pytest.mark.parametrize("copied", [_new(HEAD, MAPPED, imported=True), _new(HEAD)])
def test_the_check_names_what_differs_beside_the_forms_own_tab(world, copied):
    """A lost look, and an answer that never came: both read as the one accepted tab."""
    world.sheets.docs = {world.sid: _old(HEAD, FIRST), world.tid: copied}
    diffs = world.check()
    assert diffs and known_issues.classify("drive", {"diffs": diffs}) == "drive.native_structure", diffs


def test_the_forms_own_tab_alone_is_the_accepted_one(world):
    world.sheets.docs = {world.sid: _old(HEAD, FIRST), world.tid: _new(HEAD, MAPPED, answers=[LATER])}
    for tab in world.sheets.docs[world.tid]["sheets"]:       # the import's default lacks this padding: put on each cell
        for cell in (c for row in tab["data"][0]["rowData"] for c in row["values"]):
            cell.setdefault("userEnteredFormat", {})["padding"] = NATIVE
    diffs = world.check()
    assert len(diffs) == 1 and known_issues.classify("drive", {"diffs": diffs}) == "drive.form_relinked", diffs
    world.db.conn.execute("DELETE FROM audit_log WHERE item_type='form_link'")
    assert world.check()[0] == "native Sheet structures differ"       # one tab more and no relinked Form: a difference


def test_the_repair_gives_the_answers_their_look_back_and_leaves_the_forms_own_tab(world, auth, db, settings):
    world.sheets.docs = {world.sid: _old(HEAD, FIRST), world.tid: _new(HEAD, MAPPED, answers=[LATER], imported=True)}
    theirs = copy.deepcopy(world.own())
    out = F.repair_drive(auth, db, settings, SRC_USER,
                         {"differences": [{"source": world.sid, "target": world.tid, "diffs": world.check()}]}, apply=True)
    assert out["changed"] == 1 and not out["errors"], out
    assert world.own() == theirs and world.check() == [nr.FORM_TAB]
    head = world.sheets.docs[world.tid]["sheets"][1]["data"][0]["rowData"][0]["values"][0]
    assert head["userEnteredFormat"] == {"padding": NATIVE}          # the table's own colours show again
    upload = world.sheets.docs[world.tid]["sheets"][1]["data"][0]["rowData"][1]["values"][2]
    assert upload["userEnteredFormat"]["textFormat"] == {"link": {"uri": URL + NEW_FILE}}      # still opens (lesson 223)
    # An accepted tab alone is nothing to repair: it was realigned again at every check.
    writes = len(world.sheets.writes)
    out = F.repair_drive(auth, db, settings, SRC_USER,
                         {"differences": [{"source": world.sid, "target": world.tid, "diffs": [nr.FORM_TAB]}]}, apply=True)
    assert out["candidates"] == 0 and len(world.sheets.writes) == writes


def _catch_up(world, auth, db, settings, quota):
    m = drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota)
    return m._replace_content(world.src.store[world.sid] | {"id": world.sid}, world.tid, is_native=True)


def test_an_answer_to_the_old_form_arrives_and_the_new_forms_answers_stay(world, auth, db, settings, quota):
    """Google adds a row to the old Sheet and its table with every answer."""
    world.sheets.docs = {world.sid: _old(HEAD, FIRST, LATER, height=7),
                         world.tid: _new(HEAD, MAPPED, answers=[["1/2/2027", "Chandra", "x"]], imported=True)}
    theirs = copy.deepcopy(world.own())
    assert _catch_up(world, auth, db, settings, quota)
    assert not [c for c in world.tgt.calls_to("files.update") if c.get("media_body")]          # never imported over it
    assert world.own() == theirs
    copied = world.sheets.docs[world.tid]["sheets"][1]
    assert [[c.get("userEnteredValue", {}).get("stringValue") for c in row["values"]]
            for row in copied["data"][0]["rowData"][:4]] == [HEAD, MAPPED, LATER, [None] * 3]
    assert copied["tables"][0]["range"]["endRowIndex"] == 3 and copied["properties"]["gridProperties"]["rowCount"] == 7
    assert world.tgt.store[world.tid]["modifiedTime"] == "2026-12-30T08:00:00Z"
    assert db.get_audit(SRC_USER, world.sid, "file")["status"] == "SUCCESS" and world.check() == [nr.FORM_TAB]



def test_a_form_linked_by_hand_and_a_second_form_on_the_sheet_count_too(world, auth, db, settings, quota):
    """Each Form linked to a Sheet has a tab of its own there; Google says which are, whoever linked them."""
    db.conn.execute("DELETE FROM audit_log WHERE item_type='form_link'")
    for form in ("form-a", "form-b"):
        db.record_mapping(SRC_USER, form, f"{form}-copy", "file")
        db.log_audit(SRC_USER, form, "form_link", "RELINK_BY_HAND", f"sheet: {world.sid}")
    new = _new(HEAD, MAPPED, answers=[["1/2/2027", "Chandra", "x"]], imported=True)
    new["sheets"].insert(0, _tab(60, "Form Responses 3", [HEAD]))
    world.sheets.docs = {world.sid: _old(HEAD, FIRST, LATER, height=7), world.tid: new}
    world.linked["form-a-copy"] = world.tid
    assert world.check()[0] == "native Sheet structures differ"      # two tabs more, one Form linked
    world.linked["form-b-copy"] = world.tid
    theirs = copy.deepcopy(world.sheets.docs[world.tid]["sheets"][:2])
    assert _catch_up(world, auth, db, settings, quota)
    assert world.sheets.docs[world.tid]["sheets"][:2] == theirs and world.check() == [nr.FORM_TAB]
    assert not [c for c in world.tgt.calls_to("files.update") if c.get("media_body")]


def test_a_sheet_no_form_is_linked_to_is_imported_as_before(world, auth, db, settings, quota):
    db.conn.execute("DELETE FROM audit_log WHERE item_type='form_link'")
    db.record_mapping(SRC_USER, "form-a", "form-a-copy", "file")
    db.log_audit(SRC_USER, "form-a", "form_link", "RELINK_BY_HAND", f"sheet: {world.sid}")
    assert _catch_up(world, auth, db, settings, quota) and not world.sheets.writes
    assert [c for c in world.tgt.calls_to("files.update") if c.get("media_body")]


def test_a_tab_added_in_the_old_account_is_named_and_nothing_is_overwritten(world, auth, db, settings, quota):
    old = _old(HEAD, FIRST)
    old["sheets"].append(_tab(12, "Summary", [["a", "b", "c"]], index=1))
    world.sheets.docs = {world.sid: old, world.tid: _new(HEAD, MAPPED, answers=[LATER])}
    before = copy.deepcopy(world.sheets.docs[world.tid])
    assert not _catch_up(world, auth, db, settings, quota)
    row = db.get_audit(SRC_USER, world.sid, "file")
    assert row["status"] == "FAILED" and known_issues.classify("drive", row["error_message"]) == "drive.sheet_tabs"
    assert world.sheets.docs[world.tid] == before and not [c for c in world.tgt.calls_to("files.update") if c.get("media_body")]


def test_older_banded_answers_grow_too_and_a_tabs_settings_reach_its_own_copy():
    old, new = _old(HEAD, FIRST, LATER, height=7), _new(HEAD, MAPPED)
    for tab in old["sheets"] + new["sheets"]:
        del tab["tables"]
    copied = nr.without_form_tabs(old, new)
    assert nr._answer_rows(old, copied) == [{"updateBanding": {"bandedRange": {"bandedRangeId": 16, "range": {
        "sheetId": 15, "startRowIndex": 0, "endRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": 3}}, "fields": "range"}}]
    reqs = ns.sheet_requests(old, new)
    assert [r["updateSheetProperties"]["properties"] for r in reqs if "updateSheetProperties" in r] == [
        {"sheetId": 15, "gridProperties": {"rowCount": 7}}]
    assert {r["repeatCell"]["range"]["sheetId"] for r in reqs if "repeatCell" in r} == {15}
