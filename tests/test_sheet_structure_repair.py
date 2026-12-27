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
