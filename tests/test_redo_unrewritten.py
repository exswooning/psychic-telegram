"""Repairing mail migrated before rewriting was switched on.

A migrated message cannot be edited -- Gmail has no API for it -- so the
only repair is to trash the target copy, forget the mapping, and insert a
corrected one. Destructive, so it is opt-in and narrow: only messages a
rewrite would actually change are touched.
"""
import base64

import pytest

import gmail_engine


RAW = base64.urlsafe_b64encode(
    b"From: a@x.test\r\nSubject: s\r\n\r\n"
    b"see https://drive.google.com/file/d/1SOURCEsourceSOURCEsource/view\r\n"
).decode()
PLAIN = base64.urlsafe_b64encode(
    b"From: a@x.test\r\nSubject: s\r\n\r\nno links here\r\n").decode()


class _Msgs:
    def __init__(self, raw): self.raw, self.trashed = raw, []
    def get(self, userId=None, id=None, format=None):
        return _Exec({"raw": self.raw, "labelIds": ["INBOX"]})
    def trash(self, userId=None, id=None):
        self.trashed.append(id); return _Exec({})


class _Exec:
    def __init__(self, v): self.v = v
    def execute(self): return self.v


class _Users:
    def __init__(self, m): self._m = m
    def messages(self): return self._m


class _Svc:
    def __init__(self, m): self._m = m
    def users(self): return _Users(self._m)


class _DB:
    def __init__(self): self.forgot, self.audit = [], []
    def get_target_id(self, u, i, t): return "TGT1"
    def get_audit(self, u, i, t): return None
    def already_repaired(self, u, i): return False
    def forget_mapping(self, u, i, t): self.forgot.append((u, i, t))
    def log_audit(self, *a, **k): self.audit.append(a)
    def target_for_source_id(self, sid):
        return "1TARGETtargetTARGETtarget" if "SOURCE" in sid else None


def _m(settings, raw):
    g = object.__new__(gmail_engine.GmailMigrator)
    g.settings = settings
    g.db = _DB()
    g.src = _Svc(_Msgs(raw))
    g.tgt = _Svc(_Msgs(raw))
    g.source_user = "u@src.test"
    g._link_map = {}
    g._counts = {}
    g._retry = lambda fn, label=None: fn()
    g._bump = lambda k, n=1: g._counts.__setitem__(k, g._counts.get(k, 0) + n)
    return g


class TestRedo:
    def test_off_by_default_a_migrated_message_is_skipped(self, settings):
        settings.rewrite_drive_links = True
        settings.redo_unrewritten_links = False
        g = _m(settings, RAW)
        g._migrate_one_message({"id": "m1"})
        assert g._counts.get("skipped") == 1
        assert g.db.forgot == []

    def test_it_repairs_a_message_whose_link_would_change(self, settings):
        settings.rewrite_drive_links = True
        settings.redo_unrewritten_links = True
        g = _m(settings, RAW)
        with pytest.raises(Exception):        # falls through to the insert path
            g._migrate_one_message({"id": "m1"})
        assert g.tgt.users().messages().trashed == ["TGT1"], "old copy trashed"
        assert g.db.forgot == [("u@src.test", "m1", "message")]

    def test_it_leaves_a_message_with_nothing_to_fix_alone(self, settings):
        """A redo pass over a healthy mailbox must move nothing."""
        settings.rewrite_drive_links = True
        settings.redo_unrewritten_links = True
        g = _m(settings, PLAIN)
        g._migrate_one_message({"id": "m1"})
        assert g._counts.get("skipped") == 1
        assert g.tgt.users().messages().trashed == []
        assert g.db.forgot == []

    def test_it_does_nothing_with_rewriting_off(self, settings):
        """Otherwise it trashes the target copy and inserts an identical one:
        destruction with no repair attached."""
        settings.rewrite_drive_links = False
        settings.redo_unrewritten_links = True
        g = _m(settings, RAW)
        g._migrate_one_message({"id": "m1"})
        assert g._counts.get("skipped") == 1
        assert g.tgt.users().messages().trashed == []


class TestTheToggleRefusesTheUselessCombination:
    def test_webui_will_not_turn_redo_on_without_rewriting(self):
        import webui
        before = dict(webui._RUN_STATE)
        try:
            webui.set_toggles({"rewrite_drive_links": False})
            t = webui.set_toggles({"redo_unrewritten_links": True})["toggles"]
            assert t["redo_unrewritten_links"] is False
            assert "rewriting" in webui._RUN_STATE.get("last_note", "").lower()
        finally:
            webui._RUN_STATE.clear(); webui._RUN_STATE.update(before)


class _ListSvc:
    """Target whose message list answers rfc822msgid queries."""
    def __init__(self, ids): self.ids, self.asked = ids, []
    def users(self): return self
    def messages(self): return self
    def list(self, userId=None, q=None, maxResults=None, includeSpamTrash=None):
        self.asked.append({"q": q, "maxResults": maxResults})
        return _Exec({"messages": [{"id": i} for i in self.ids[:maxResults or 1]]})
    def get(self, userId=None, id=None, format=None):
        return _Exec({"labelIds": ["TRASH" if "TRASHED" in id else "INBOX"]})


def _finder(ids):
    g = object.__new__(gmail_engine.GmailMigrator)
    g.settings = type("S", (), {"mail_only_with_links": False})()
    g.tgt = _ListSvc(ids)
    g.limiter = type("L", (), {"acquire": lambda self: None})()
    g._retry = lambda fn, label=None: fn()
    return g


class TestTheRepairDoesNotResumeOntoTheCopyItReplaced:
    """The adopt path exists to stop duplicate mail, and it searches with
    includeSpamTrash on purpose. A link repair trashes the old copy, which
    keeps the same Message-ID -- so without `ignore` the retry path adopts
    the broken message it was replacing.
    """

    def test_without_the_repair_it_still_adopts_a_real_delivery(self):
        g = _finder(["LIVE"])
        assert g._find_by_message_id("m@x") == "LIVE"

    def test_it_ignores_the_copy_just_trashed(self):
        g = _finder(["TRASHED"])
        assert g._find_by_message_id("m@x", ignore="TRASHED") is None, (
            "adopting this points the ledger at the broken copy in Trash")

    def test_it_ignores_what_an_earlier_repair_trashed(self):
        """An email whose files come one by one is replaced once for each: its second repair took the copy the first had
        put in the Trash for its own, and the email was gone from the inbox (lesson 317)."""
        assert _finder(["TRASHED", "TRASHED-BEFORE"])._find_by_message_id("m@x", ignore="TRASHED") is None

    def test_it_still_finds_a_corrected_copy_alongside_the_trashed_one(self):
        """The duplicate case: attempt 1 landed, the response was lost. Both
        copies carry the Message-ID, and only one of them is the repair."""
        g = _finder(["TRASHED", "CORRECTED"])
        assert g._find_by_message_id("m@x", ignore="TRASHED") == "CORRECTED"

    def test_it_widens_the_search_when_filtering(self):
        """maxResults=1 plus a filter is how "found only the trashed one"
        becomes "found nothing" and inserts a second corrected copy."""
        g = _finder(["TRASHED", "CORRECTED"])
        g._find_by_message_id("m@x", ignore="TRASHED")
        assert g.tgt.asked[0]["maxResults"] > 1

    def test_the_normal_path_is_unchanged(self):
        g = _finder(["LIVE"])
        g._find_by_message_id("m@x")
        assert g.tgt.asked[0]["maxResults"] == 1


@pytest.fixture
def unmapped_finder(tmp_path):
    from db import MigrationDB

    db = MigrationDB(str(tmp_path / "mail.db"))
    gm = _finder(["CLAIMED", "UNCLAIMED"])
    gm.db = db
    gm.source_user = "source@example.com"
    gm.recover_unmapped = True
    db.record_mapping(gm.source_user, "previous", "CLAIMED", "message")
    db.record_mapping("someone-else@example.com", "other", "UNCLAIMED", "message")
    db.record_mapping(gm.source_user, "other-kind", "UNCLAIMED", "draft")
    try:
        yield gm
    finally:
        db.close()


def test_missing_mail_recovery_excludes_only_this_mailbox_message_claims(unmapped_finder):
    assert unmapped_finder._find_by_message_id("m@x") == "UNCLAIMED"
    unmapped_finder.db.record_mapping(unmapped_finder.source_user, "fresh", "UNCLAIMED", "message")
    assert unmapped_finder._find_by_message_id("m@x") is None


def test_missing_mail_recovery_holds_multiple_candidates_and_incomplete_search(unmapped_finder):
    unmapped_finder.tgt.ids.append("ANOTHER")
    with pytest.raises(RuntimeError, match="Ambiguous unclaimed"):
        unmapped_finder._find_by_message_id("m@x")

    unmapped_finder.tgt.list = lambda **kwargs: _Exec({"messages": [], "nextPageToken": "more"})
    with pytest.raises(RuntimeError, match="Ambiguous unclaimed"):
        unmapped_finder._find_by_message_id("m@x")


class TestARepairIgnoresTheDeltaWindow:
    """The mail needing repair is the OLD mail -- copied before rewriting was
    on. A delta window would scan the days where nothing is broken and report
    a clean run having repaired nothing. And delta is the only way in: migrate
    filters out users who are already done, which is all of them.
    """

    def _query_for(self, settings, delta, days):
        seen = {}
        g = object.__new__(gmail_engine.GmailMigrator)
        g.settings = settings
        g.source_user = "u@src.test"
        g.db = type("D", (), {"has_drive_mappings": lambda s: True,
                              "preload_mappings": lambda s, u: None})()
        g.sync_labels = lambda: None
        def _iter(q):
            seen["q"] = q
            raise _Stop2()
        g._iter_messages = _iter
        try:
            g.run(delta=delta, since_epoch_days=days)
        except _Stop2:
            pass
        return seen.get("q")


class _Stop2(Exception):
    pass


def test_the_window_is_dropped_when_repairing(settings):
    settings.rewrite_drive_links = True
    settings.redo_unrewritten_links = True
    assert TestARepairIgnoresTheDeltaWindow()._query_for(settings, True, 2) == ""


def test_a_normal_delta_still_uses_its_window(settings):
    settings.rewrite_drive_links = True
    settings.redo_unrewritten_links = False
    q = TestARepairIgnoresTheDeltaWindow()._query_for(settings, True, 2)
    assert q == "newer_than:2d"


def test_the_repair_row_is_not_overwritten_by_the_message_row():
    """audit_log upserts on (source_user, item_id, item_type). Filing the
    repair under "message" let the message's own SUCCESS row replace it, so
    38 repairs recorded none and the check that looks for them said the pass
    had never run."""
    import inspect
    src = inspect.getsource(gmail_engine)
    assert '"link_repair"' in src
    assert '"REDONE_FOR_LINKS"' not in src


class TestTheRepairRunsOnce:
    """Not idempotent, the repair is a mail shredder.

    The branch asks whether the SOURCE message needs rewriting. The source
    still names source files and always will, so the answer is yes on every
    pass -- and each pass trashed the current target copy and inserted
    another. Measured live on r2-george: the same 38 messages repaired on
    every run, copies accumulating.
    """

    def _prepared(self, settings, repaired):
        settings.rewrite_drive_links = True
        settings.redo_unrewritten_links = True
        g = _m(settings, RAW)
        g.db.already_repaired = lambda u, i: repaired
        return g

    def test_a_message_already_repaired_is_left_alone(self, settings):
        g = self._prepared(settings, repaired=True)
        g._migrate_one_message({"id": "m1"})
        assert g._counts.get("skipped") == 1
        assert g.tgt.users().messages().trashed == [], "trashed a second time"
        assert g.db.forgot == []

    def test_a_message_not_yet_repaired_is_still_repaired(self, settings):
        g = self._prepared(settings, repaired=False)
        with pytest.raises(Exception):        # falls through to the insert
            g._migrate_one_message({"id": "m1"})
        assert g.tgt.users().messages().trashed == ["TGT1"]

    def test_the_check_runs_before_the_rewrite_probe(self, settings):
        """Cheap first: a DB lookup, not a rewrite of the whole payload."""
        import inspect, gmail_engine
        src = inspect.getsource(gmail_engine.GmailMigrator._migrate_one_message)
        assert src.index("already_repaired") < src.index("_, would = rewrite_raw")


class TestTheLedgerAnswersIt:
    def test_already_repaired_reads_the_repair_row(self, tmp_path):
        import sqlite3
        from db import MigrationDB
        db = MigrationDB(str(tmp_path / "m.db"))
        db.log_audit("u@x.test", "m1", "link_repair", "SUCCESS", "1 link")
        assert db.already_repaired("u@x.test", "m1") is True
        assert db.already_repaired("u@x.test", "m2") is False

    def test_a_plain_message_row_does_not_count_as_a_repair(self, tmp_path):
        from db import MigrationDB
        db = MigrationDB(str(tmp_path / "m.db"))
        db.log_audit("u@x.test", "m1", "message", "SUCCESS")
        assert db.already_repaired("u@x.test", "m1") is False
