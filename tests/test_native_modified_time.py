"""A native Doc/Sheet copied server-side keeps its own modifiedTime.

Found by the item-by-item tally on a real 300-user run: a quarter of files --
native, unshared, uncommented -- carried the moment they were copied, because
Drive keeps the copy's time through the copy and the move whatever they ask
for, and nothing after the move ever restored it. The move already reports
what Drive kept; a mismatch now forces the restore. Files migrated before this
are put right by repair's modifiedTime family.
"""
from __future__ import annotations

from tests.conftest import SRC_USER, TGT_USER
from tests.fakes import NATIVE_IMPORT_TIME


def test_a_native_file_copied_server_side_keeps_its_time(auth, db, settings, identity, quota):
    import drive_engine

    settings.transfer_mode = "server_side"
    src = auth.source_drive(SRC_USER)
    src.add_native("Plan", mtime="2023-02-03T04:05:06Z")
    drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run()
    tgt = auth.target_drive(TGT_USER)
    assert tgt.by_name("Plan")[0]["modifiedTime"] == "2023-02-03T04:05:06Z"


def test_a_binary_file_needs_no_extra_restore(auth, db, settings, identity, quota):
    import drive_engine

    settings.transfer_mode = "server_side"
    src = auth.source_drive(SRC_USER)
    src.add_binary("a.pdf", mtime="2023-02-03T04:05:06Z")
    drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota).run()
    tgt = auth.target_drive(TGT_USER)
    restores = [c for c in tgt.calls_to("files.update")
                if not c.get("removeParents") and set((c.get("body") or {})) == {"modifiedTime"}]
    assert restores == [] and tgt.by_name("a.pdf")[0]["modifiedTime"] == "2023-02-03T04:05:06Z"


def test_a_native_files_storage_size_is_not_a_difference():
    import tally
    doc = "application/vnd.google-apps.document"
    src = {"s": {"name": "N", "mimeType": doc, "size": "1024", "modifiedTime": "2024"}}
    tgt = {"t": {"name": "N", "mimeType": doc, "size": "1053", "modifiedTime": "2024"}}
    assert tally.compare_drive(src, tgt, {"s": "t"})["matched"] == 1
    binsrc = {"s": {"name": "b", "mimeType": "x", "size": "1", "md5Checksum": "a", "modifiedTime": "2024"}}
    bintgt = {"t": {"name": "b", "mimeType": "x", "size": "2", "md5Checksum": "a", "modifiedTime": "2024"}}
    assert tally.compare_drive(binsrc, bintgt, {"s": "t"})["differ"] == 1


class TestRepairPutsDriftedTimesBack:
    def _world(self, auth, db):
        from db import bulk_seed_identities
        src = auth.source_drive(SRC_USER)
        tgt = auth.target_drive(TGT_USER)
        a = src.add_native("Drifted", mtime="2023-01-01T00:00:00Z")
        b = src.add_native("Fine", mtime="2023-01-02T00:00:00Z")
        ta = tgt.add_native("Drifted", mtime=NATIVE_IMPORT_TIME)
        tb = tgt.add_native("Fine", mtime="2023-01-02T00:00:00Z")
        db.record_mapping(SRC_USER, a, ta, "file")
        db.record_mapping(SRC_USER, b, tb, "file")
        db.set_identity_status(SRC_USER, "DONE")
        return tgt, ta, tb

    def test_only_the_drifted_item_is_written(self, auth, db, settings, identity):
        import repair
        tgt, ta, tb = self._world(auth, db)
        out = repair.fix_modified_times(auth, db, settings, apply=True)
        assert (out["drifted"], out["fixed"]) == (1, 1)
        assert tgt.store[ta]["modifiedTime"] == "2023-01-01T00:00:00Z"
        assert [c["fileId"] for c in tgt.calls_to("files.update")] == [ta]

    def test_a_file_edited_on_the_source_after_its_copy_is_left_for_the_delta(self, auth, db, settings, identity):
        """Putting the source's newer time on a stale copy would hide that it is stale."""
        import repair
        tgt, ta, _ = self._world(auth, db)
        src = auth.source_drive(SRC_USER)
        a = next(i for i, f in src.store.items() if f.get("name") == "Drifted")
        src.store[a]["modifiedTime"] = "2099-01-01T00:00:00Z"        # edited after it was copied
        out = repair.fix_modified_times(auth, db, settings, apply=True)
        assert (out["drifted"], out["fixed"]) == (0, 0)
        assert tgt.store[ta]["modifiedTime"] == NATIVE_IMPORT_TIME
        assert tgt.call_count("files.update") == 0

    def test_a_survey_writes_nothing(self, auth, db, settings, identity):
        import repair
        tgt, ta, _ = self._world(auth, db)
        out = repair.fix_modified_times(auth, db, settings, apply=False)
        assert out["drifted"] == 1 and tgt.call_count("files.update") == 0

    def test_it_runs_even_when_no_failure_is_recorded(self, auth, db, settings, identity):
        import repair
        tgt, ta, _ = self._world(auth, db)
        out = repair.run_all(db, auth, settings, apply=True)
        assert out["mtimes"]["fixed"] == 1
        assert "1 of 1 drifted modified time(s) put back" in repair.summarise(out)


def test_a_user_is_rechecked_only_after_their_own_drive_moved(auth, db, settings, identity):
    """Every run ends with a repair; re-listing every user after a run that touched five
    was ~20 minutes that found nothing. Per user, so a repair that skipped someone never
    counts as having checked them."""
    import repair
    from db import bulk_seed_identities

    bulk_seed_identities(db, [("bob@tenanta.com", "bob@tenantb.com")])
    db.record_mapping(SRC_USER, "a1", "t1", "file")
    db.record_mapping("bob@tenanta.com", "b1", "t2", "file")
    assert repair.fix_modified_times(auth, db, settings, apply=True)["users"] == 2   # all with copies
    assert repair.fix_modified_times(auth, db, settings, apply=True)["users"] == 0   # nothing moved
    db.log_audit(SRC_USER, "f-new", "acl", "SUCCESS")                                # a grant moves a time
    assert repair.fix_modified_times(auth, db, settings, apply=True)["users"] == 1


def test_a_user_a_stopped_run_left_part_way_is_checked_too(auth, db, settings, identity):
    """Only DONE users were checked, so the users a stopped run left part-way -- exactly
    the ones whose end-of-pass time check never ran -- kept their drifted times: 7,850
    files on the sandbox, 62 of the 65 users INTERRUPTED."""
    import repair

    tgt, ta, _ = TestRepairPutsDriftedTimesBack()._world(auth, db)
    db.set_identity_status(SRC_USER, "INTERRUPTED")
    out = repair.fix_modified_times(auth, db, settings, apply=True)
    assert (out["users"], out["fixed"]) == (1, 1)
    assert tgt.store[ta]["modifiedTime"] == "2023-01-01T00:00:00Z"


def test_a_shared_in_copy_the_owners_listing_never_names_is_put_back_too(auth, db, settings, identity, monkeypatch):
    """Live, dharan.gov.np: two Sheets shared INTO users kept the copy's time through every
    repair -- the user's own listing never names someone else's file."""
    import repair
    import tally
    from db import bulk_seed_identities  # noqa: F401
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    s = src.add_native("Shared in", mtime="2026-06-03T08:21:27Z")
    t = tgt.add_native("Shared in", mtime="2026-10-19T04:58:25Z")
    db.record_mapping(SRC_USER, s, t, "file")
    real = tally.count_drive

    seen = {"popped": False}

    def listing(svc, st, keep=None, **kw):
        out = real(svc, st, keep=keep, **kw)
        if keep is not None and s in keep:
            keep.pop(s, None)                        # the source listing: not the user's own file
            seen["popped"] = True
        return out
    monkeypatch.setattr(tally, "count_drive", listing)
    out = repair.fix_modified_times(auth, db, settings, apply=True)
    assert seen["popped"] and out["fixed"] == 1 and tgt.store[t]["modifiedTime"] == "2026-06-03T08:21:27Z"


def test_an_edit_re_imported_into_a_native_file_keeps_the_sources_time(auth, db, settings, identity, quota):
    """dharan's delta (25 Nov 2026) left two edited Sheets at the time of their update."""
    import drive_engine
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Register", mtime="2026-11-25T05:26:47Z")
    tid = tgt.add_native("Register", mtime="2026-11-23T06:38:42Z")
    m = drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota)
    assert m._replace_content(src.store[sid] | {"id": sid}, tid, is_native=True)
    assert tgt.store[tid]["modifiedTime"] == "2026-11-25T05:26:47Z"


def test_a_re_imported_edit_gets_the_round_trip_styles_put_back_and_keeps_its_time(auth, db, settings, identity, quota,
                                                                                   monkeypatch):
    """a. -> b. P5.7 (13 Dec 2026): a Delta re-imported 4 edited Docs and never ran native_styles, so each paragraph lost
    COLLAPSE_LISTS and the Docs read 0.5 pt tighter per line -- the last differences at the parity gate."""
    import drive_engine
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Notes", mtime="2026-12-12T10:00:00Z")
    tid = tgt.add_native("Notes", mtime="2026-12-12T10:00:00Z")
    m = drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota)
    called = []

    def restyle(item, target_id):
        called.append(target_id)
        tgt.store[target_id]["modifiedTime"] = "2026-12-13T15:00:00Z"        # the style write moves the time
        return True
    monkeypatch.setattr(m, "_after_round_trip", restyle)
    item = src.store[sid] | {"id": sid}
    if item.get("mimeType") not in drive_engine._NATIVE_KIND:
        item["mimeType"] = "application/vnd.google-apps.document"
    assert m._replace_content(item, tid, is_native=True)
    assert called == [tid] and tgt.store[tid]["modifiedTime"] == "2026-12-12T10:00:00Z"


def test_an_edit_a_delta_already_carried_is_put_back_not_left_for_the_delta(auth, db, settings, identity):
    """The ledger's carried source version, not the first copy's time, says whether the copy is stale."""
    import repair
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Register", mtime="2099-01-01T00:00:00Z")      # edited after the first copy ...
    tid = tgt.add_native("Register", mtime=NATIVE_IMPORT_TIME)
    db.record_mapping(SRC_USER, sid, tid, "file")
    db.log_audit(SRC_USER, sid, "file", "SUCCESS", modified_time="2099-01-01T00:00:00Z")   # ... and carried
    db.set_identity_status(SRC_USER, "DONE")
    out = repair.fix_modified_times(auth, db, settings, apply=True)
    assert (out["drifted"], out["fixed"], out["editedOnSource"]) == (1, 1, 0)
    assert tgt.store[tid]["modifiedTime"] == "2099-01-01T00:00:00Z"


def test_a_restyled_re_import_has_its_time_watched_for_googles_late_move(auth, db, settings, identity, quota,
                                                                        monkeypatch):
    """infinexcreation.com (27 Dec 2026, lesson 149): after the catch-up's re-import and its restyle (a batchUpdate),
    Google moved the Sheet's time again minutes later, over the restore -- "modified time not preserved"."""
    import drive_engine
    src, tgt = auth.source_drive(SRC_USER), auth.target_drive(TGT_USER)
    sid = src.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-27T04:06:34Z")
    tid = tgt.add_native("Infinex Sales&Cost", kind="spreadsheet", mtime="2026-12-26T10:00:00Z")
    m = drive_engine.DriveMigrator(auth, db, settings, SRC_USER, TGT_USER, quota)
    monkeypatch.setattr(m, "_after_round_trip", lambda item, target_id: True)
    assert m._replace_content(src.store[sid] | {"id": sid}, tid, is_native=True)
    assert [c[:2] for c in m._mtime_checks] == [(tid, "2026-12-27T04:06:34Z")]
    tgt.store[tid]["modifiedTime"] = "2026-12-27T04:23:08Z"                   # Google's late move
    m._verify_modified_times()
    assert tgt.store[tid]["modifiedTime"] == "2026-12-27T04:06:34Z"
