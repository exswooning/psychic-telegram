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
