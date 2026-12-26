"""A mapped Drive file whose target copy was deleted is re-copied by the repair itself, through one
delta run. Live (designzgenius, 2026-12-16): 12 mapped files were gone from the target and the
one-to-one Drive repair left them -- recopy_gone_items only handled tasks/contacts/drafts, never
Drive. A delta is used on purpose: it walks only the user's owned My Drive and skips
_walk_shared_with_me, so the owed shared-in photos are never re-copied."""
import finding_repairs as F
from tests.conftest import SRC_USER, TGT_USER
import main


def _migrate_two(auth, db, settings):
    sd = auth.source_drive(SRC_USER)
    sd.add_binary("keep.pdf", data=b"keep")
    sd.add_binary("gone.pdf", data=b"gone")
    settings.user_workers = 1
    main.run_batch(auth, db, settings, {"drive"}, False, 0)
    td = auth.target_drive(TGT_USER)
    by_name = {f["name"]: fid for fid, f in td.store.items() if f.get("name", "").endswith(".pdf")}
    return sd, td, by_name


def test_a_gone_mapped_file_is_recopied(auth, db, settings, identity):
    sd, td, by_name = _migrate_two(auth, db, settings)
    assert set(by_name) == {"keep.pdf", "gone.pdf"}
    gone_sid = db.source_for_target_id(by_name["gone.pdf"]) if hasattr(db, "source_for_target_id") else None
    del td.store[by_name["gone.pdf"]]                     # the target copy vanishes behind the ledger
    # the source id of gone.pdf
    sgone = [fid for fid, f in sd.store.items() if f.get("name") == "gone.pdf"][0]
    result = {"missing": [{"source": sgone, "target": by_name["gone.pdf"], "type": "file",
                           "why": "not on the target (404)"}]}
    settings.source_read_only = True
    out = F.recopy_missing_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert out["recopied"] == 1 and not out["errors"], out
    names = sorted(f["name"] for f in td.store.values() if f.get("name", "").endswith(".pdf"))
    assert names == ["gone.pdf", "keep.pdf"], names       # gone.pdf back, keep.pdf untouched, no extras


def test_a_file_present_elsewhere_is_not_forgotten_or_duplicated(auth, db, settings, identity):
    sd, td, by_name = _migrate_two(auth, db, settings)
    skeep = [fid for fid, f in sd.store.items() if f.get("name") == "keep.pdf"][0]
    # keep.pdf is still on the target: reopen must confirm it is present and NOT forget it.
    result = {"missing": [{"source": skeep, "target": by_name["keep.pdf"], "type": "file",
                           "why": "not on the target"}]}
    settings.source_read_only = True
    out = F.recopy_missing_drive(auth, db, settings, SRC_USER, result, apply=True)
    assert out["recopied"] == 0                           # present, so never forgotten or re-copied
    names = sorted(f["name"] for f in td.store.values() if f.get("name", "").endswith(".pdf"))
    assert names == ["gone.pdf", "keep.pdf"], names       # no duplicate made


def test_dry_run_recopies_nothing(auth, db, settings, identity):
    sd, td, by_name = _migrate_two(auth, db, settings)
    sgone = [fid for fid, f in sd.store.items() if f.get("name") == "gone.pdf"][0]
    del td.store[by_name["gone.pdf"]]
    result = {"missing": [{"source": sgone, "target": by_name["gone.pdf"], "type": "file",
                           "why": "not on the target"}]}
    out = F.recopy_missing_drive(auth, db, settings, SRC_USER, result, apply=False)
    assert out["recopied"] == 0 and out["changed"] == 0
