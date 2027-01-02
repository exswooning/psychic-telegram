"""A finished run's failure count is not one number.

Live on 201 users it was 119,600, across three causes needing three
different responses, reported as a single red figure that made a migration
whose Drive data was intact look broken:

  55,807  ACL grants refused because the grantee had no account -- recorded
          in a 21-minute window when the target accounts had been deleted.
  27,597  ACL grants refused for quota. Most land anyway; a previous
          reconcile resolved 124,303 of 127,852 as already present.
  32,967  Gmail messages rejected as "Invalid label", from label_map
          pointing into a mailbox that had been recreated.
"""
import db as dbmod
import repair


def _db(tmp_path):
    d = dbmod.MigrationDB(str(tmp_path / "m.db"))
    d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                   "VALUES('u@src','u@tgt')")
    d.conn.commit()
    return d


class FakeDirectory:
    def __init__(self, existing):
        self.existing = existing
        self.calls = 0

    def users(self):
        return self

    def get(self, userKey, fields=None):
        self.calls += 1
        outer = self

        class _R:
            def execute(self):
                if userKey not in outer.existing:
                    raise RuntimeError("<HttpError 404 ... Resource Not Found>")
                return {"primaryEmail": userKey}
        return _R()


class TestSurveyNamesTheFamilies:
    def test_it_separates_the_three_causes(self, tmp_path):
        d = _db(tmp_path)
        d.log_audit("u@src", "f1:a@tgt", "acl", "FAILED",
                    "Bad Request ... no Google accounts associated with these "
                    "email addresses ...")
        d.log_audit("u@src", "f2:b@tgt", "acl", "FAILED",
                    "Quota exceeded for quota metric 'Queries'")
        d.log_audit("u@src", "m1", "message", "FAILED",
                    'HTTP 400 (invalidArgument): "Invalid label"')
        s = repair.survey(d)
        assert s["total"] == 3
        assert s["acl_no_account"] == 1
        assert s["acl_quota"] == 1
        assert s["gmail_invalid_label"] == 1
        d.close()

    def test_an_unclassified_failure_still_counts_in_the_total(self, tmp_path):
        """A survey that only counts what it recognises reports a smaller,
        friendlier number than the truth."""
        d = _db(tmp_path)
        d.log_audit("u@src", "x1", "file", "FAILED", "something new")
        s = repair.survey(d)
        assert s["total"] == 1
        assert s["acl_no_account"] == 0
        d.close()


class TestStaleGranteeDetection:
    def _seed(self, tmp_path, grantee):
        d = _db(tmp_path)
        d.log_audit("u@src", f"file1:{grantee}", "acl", "FAILED",
                    "Bad Request ... no Google accounts associated with these "
                    "email addresses ...")
        return d

    def test_a_grantee_that_exists_now_is_reported(self, tmp_path):
        d = self._seed(tmp_path, "dara@tgt")
        rows = repair.stale_grantee_failures(d, FakeDirectory({"dara@tgt"}))
        assert len(rows) == 1
        d.close()

    def test_a_grantee_that_still_does_not_exist_is_left_alone(self, tmp_path):
        """That failure is real and current -- resolving it would hide it."""
        d = self._seed(tmp_path, "ghost@tgt")
        assert repair.stale_grantee_failures(d, FakeDirectory(set())) == []
        d.close()

    def test_without_a_directory_it_claims_nothing(self, tmp_path):
        """"The mailbox exists today" is the whole claim. Guessing it is how
        a real failure gets hidden."""
        d = self._seed(tmp_path, "dara@tgt")
        assert repair.stale_grantee_failures(d, None) == []
        d.close()

    def test_each_grantee_is_asked_about_once(self, tmp_path):
        """55,807 rows across a few hundred grantees must not be 55,807
        Directory calls."""
        d = _db(tmp_path)
        for i in range(40):
            d.log_audit("u@src", f"file{i}:dara@tgt", "acl", "FAILED",
                        "no Google accounts associated with these email "
                        "addresses")
        api = FakeDirectory({"dara@tgt"})
        rows = repair.stale_grantee_failures(d, api)
        assert len(rows) == 40
        assert api.calls == 1
        d.close()


class TestResolvePreservesHistory:
    def _stale(self, tmp_path):
        d = _db(tmp_path)
        d.log_audit("u@src", "file1:dara@tgt", "acl", "FAILED",
                    "no Google accounts associated with these email addresses")
        return d, repair.stale_grantee_failures(d, FakeDirectory({"dara@tgt"}))

    def test_a_dry_run_changes_nothing(self, tmp_path):
        d, rows = self._stale(tmp_path)
        assert repair.resolve(d, rows, "X", "note", dry_run=True) == 1
        assert repair.survey(d)["acl_no_account"] == 1
        d.close()

    def test_applying_clears_the_failure(self, tmp_path):
        d, rows = self._stale(tmp_path)
        repair.resolve(d, rows, "SKIPPED_GRANTEE_RECREATED", "note",
                       dry_run=False)
        assert repair.survey(d)["total"] == 0
        d.close()

    def test_the_row_survives_with_its_new_status(self, tmp_path):
        """Not a delete: the audit row is the record that this was attempted,
        and a migration that erases its own history cannot explain itself."""
        d, rows = self._stale(tmp_path)
        repair.resolve(d, rows, "SKIPPED_GRANTEE_RECREATED", "why", False)
        row = d.conn.execute(
            "SELECT status, error_message FROM audit_log "
            "WHERE item_id='file1:dara@tgt'").fetchone()
        assert row["status"] == "SKIPPED_GRANTEE_RECREATED"
        assert "why" in (row["error_message"] or "")
        d.close()


class TestPatternsMatchWhatGoogleActuallySends:
    """Drive writes the grantee-missing 400 two ways: plural for several
    grantees, singular for one. A pattern written from a single observed
    message caught only the plural, leaving 2,900 rows of a known cause
    sitting in "unclassified" where they read as an unknown problem."""

    def _with(self, tmp_path, msg):
        d = _db(tmp_path)
        d.log_audit("u@src", "f1:a@tgt", "acl", "FAILED", msg)
        return d

    def test_the_plural_form_is_recognised(self, tmp_path):
        d = self._with(tmp_path,
                       'You are trying to invite a@t, b@t. Since there are no '
                       'Google accounts associated with these email addresses, '
                       'you must check the "Notify people" box')
        assert repair.survey(d)["acl_no_account"] == 1
        d.close()

    def test_the_singular_form_is_recognised(self, tmp_path):
        d = self._with(tmp_path,
                       'You are trying to invite a@t. Since there is no '
                       'Google account associated with this email address, '
                       'you must check the "Notify people" box')
        assert repair.survey(d)["acl_no_account"] == 1
        d.close()

    def test_an_unrelated_400_is_not_swept_in(self, tmp_path):
        d = self._with(tmp_path, "Bad Request. User message: something else")
        assert repair.survey(d)["acl_no_account"] == 0
        d.close()


class TestOnlyASuccessfulLookupConfirmsAnAccount:
    """The first version treated anything that was not a 404 as confirmation,
    turning a 403 -- an address this admin may not query -- into "the account
    is back", and would have marked a real failure resolved on a permission
    error. Live, the directory pass emitted exactly that 403."""

    def _seed(self, tmp_path):
        d = _db(tmp_path)
        d.log_audit("u@src", "file1:x@tgt", "acl", "FAILED",
                    "no Google account associated with this email address")
        return d

    def test_a_403_does_not_confirm_the_account(self, tmp_path):
        class Forbidden(FakeDirectory):
            def get(self, userKey, fields=None):
                class _R:
                    def execute(self):
                        raise RuntimeError("<HttpError 403 ... forbidden>")
                return _R()

        d = self._seed(tmp_path)
        assert repair.stale_grantee_failures(d, Forbidden(set())) == []
        d.close()

    def test_a_network_error_does_not_confirm_the_account(self, tmp_path):
        class Broken(FakeDirectory):
            def get(self, userKey, fields=None):
                class _R:
                    def execute(self):
                        raise RuntimeError("connection reset")
                return _R()

        d = self._seed(tmp_path)
        assert repair.stale_grantee_failures(d, Broken(set())) == []
        d.close()

    def test_a_real_lookup_still_confirms(self, tmp_path):
        d = self._seed(tmp_path)
        assert len(repair.stale_grantee_failures(
            d, FakeDirectory({"x@tgt"}))) == 1
        d.close()


class TestRunAllFixesOnlyWhatItCanConfirm:
    """Runs at the end of every migration, so the count an operator reads is
    the residue that needs them. Live those differed by about 91,000."""

    class _Auth:
        def __init__(self, existing=()):
            self._d = FakeDirectory(set(existing))

        def directory(self, tenant):
            return self._d

    def _db_with(self, tmp_path, **kinds):
        d = _db(tmp_path)
        for i in range(kinds.get("no_account", 0)):
            d.log_audit("u@src", f"f{i}:dara@tgt", "acl", "FAILED",
                        "no Google account associated with this email address")
        for i in range(kinds.get("label", 0)):
            d.log_audit("u@src", f"m{i}", "message", "FAILED",
                        'HTTP 400 (invalidArgument): "Invalid label"')
        return d

    def test_it_resolves_confirmed_stale_grantees(self, tmp_path):
        d = self._db_with(tmp_path, no_account=3)
        out = repair.run_all(d, self._Auth({"dara@tgt"}), None, apply=True)
        assert out["resolved"] == 3
        assert repair.survey(d)["acl_no_account"] == 0
        d.close()

    def test_it_leaves_gmail_label_failures_alone(self, tmp_path):
        """They are repaired at their source and re-inserted by the next
        pass. Rewriting their audit rows here would report them fixed before
        the data had moved."""
        d = self._db_with(tmp_path, label=4)
        repair.run_all(d, self._Auth(), None, apply=True)
        assert repair.survey(d)["gmail_invalid_label"] == 4
        d.close()

    def test_a_dry_run_changes_nothing(self, tmp_path):
        d = self._db_with(tmp_path, no_account=2)
        repair.run_all(d, self._Auth({"dara@tgt"}), None, apply=False)
        assert repair.survey(d)["acl_no_account"] == 2
        d.close()

    def test_a_broken_directory_does_not_raise(self, tmp_path):
        """A repair pass that can break the migration it follows is worse
        than no repair pass."""
        class Broken:
            def directory(self, tenant):
                raise RuntimeError("network down")

        d = self._db_with(tmp_path, no_account=2)
        out = repair.run_all(d, Broken(), None, apply=True)
        assert out["errors"]
        assert repair.survey(d)["acl_no_account"] == 2
        d.close()

    def test_a_clean_ledger_does_no_work(self, tmp_path):
        d = _db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert out["resolved"] == 0 and not out["errors"]
        d.close()


class TestSummaryLine:
    def test_it_names_what_happened(self):
        line = repair.summarise({
            "survey": {"total": 119600, "gmail_invalid_label": 32967},
            "resolved": 58080, "reconciled": 24000, "errors": []})
        assert "119,600" in line and "58,080" in line and "24,000" in line

    def test_a_clean_run_says_so(self):
        assert "no failed items" in repair.summarise({"survey": {"total": 0}})

    def test_errors_are_surfaced_not_swallowed(self):
        line = repair.summarise({"survey": {"total": 5}, "errors": ["boom"]})
        assert "boom" in line


class TestStaleUserFailures:
    """A per-user failure is recorded when the whole user could not be
    started -- almost always a failed impersonation. Live, 175 read
    "invalid_grant: Invalid email or User ID", every one written while that
    target account was deleted. The users migrated fine on a later pass and
    are DONE now, but the rows stayed and kept them in the report's
    did-not-migrate list."""

    def _db_with_user(self, tmp_path, status):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email,"
                       "status) VALUES('u@src','u@tgt',?)", (status,))
        d.conn.commit()
        # Mappings matter: a DONE user with a failure and NOTHING migrated is
        # a false-DONE, which is a different finding and gets demoted rather
        # than resolved. This fixture is the other case -- the user really did
        # migrate, on a later pass, and an old failure row survived.
        d.record_mapping("u@src", "s1", "t1", "file")
        d.log_audit("u@src", "u@src", "user", "FAILED",
                    "('invalid_grant: Invalid email or User ID', ...)")
        return d

    def test_a_user_that_later_migrated_is_resolvable(self, tmp_path):
        d = self._db_with_user(tmp_path, "DONE")
        assert len(repair.stale_user_failures(d)) == 1
        assert repair.survey(d)["user_stale"] == 1
        d.close()

    def test_a_user_that_never_migrated_is_left_alone(self, tmp_path):
        """That failure is the current, true state of the user."""
        d = self._db_with_user(tmp_path, "FAILED")
        assert repair.stale_user_failures(d) == []
        d.close()

    def test_a_still_running_user_is_left_alone(self, tmp_path):
        d = self._db_with_user(tmp_path, "RUNNING")
        assert repair.stale_user_failures(d) == []
        d.close()

    def test_resolving_clears_it_and_keeps_the_row(self, tmp_path):
        d = self._db_with_user(tmp_path, "DONE")
        repair.resolve_users(d, repair.stale_user_failures(d), dry_run=False)
        row = d.conn.execute(
            "SELECT status FROM audit_log WHERE item_type='user'").fetchone()
        assert row["status"] == "SKIPPED_USER_LATER_MIGRATED"
        assert repair.survey(d)["user_stale"] == 0
        d.close()

    def test_a_dry_run_changes_nothing(self, tmp_path):
        d = self._db_with_user(tmp_path, "DONE")
        assert repair.resolve_users(d, repair.stale_user_failures(d),
                                    dry_run=True) == 1
        assert repair.survey(d)["user_stale"] == 1
        d.close()

    def test_it_needs_no_network(self, tmp_path):
        """identity_map.status is what the engine itself writes when a user
        finishes, so it already answers this."""
        d = self._db_with_user(tmp_path, "DONE")
        out = repair.run_all(d, None, None, apply=True)
        assert out["users_resolved"] == 1
        d.close()


class TestUsersMarkedDoneThatMigratedNothing:
    """"Done" has to mean the work happened.

    Live, seeduser382 finished with zero id_mapping rows, zero SUCCESS rows
    and one HTTP 401 -- and the report read "201 done, 0 users failed". A
    user whose every attempt failed was counted as a success, in the one
    number an operator trusts to decide a migration is finished.
    """

    def _user(self, tmp_path, status="DONE", mappings=0, failures=1):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email,"
                       "status) VALUES('u@src','u@tgt',?)", (status,))
        d.conn.commit()
        for i in range(mappings):
            d.record_mapping("u@src", f"s{i}", f"t{i}", "file")
        for i in range(failures):
            d.log_audit("u@src", f"x{i}", "user", "FAILED", "HTTP 401 authError")
        return d

    def test_nothing_migrated_plus_a_failure_is_not_done(self, tmp_path):
        d = self._user(tmp_path)
        assert len(repair.false_done_users(d)) == 1
        assert repair.survey(d)["false_done"] == 1
        d.close()

    def test_an_empty_mailbox_with_no_failures_stays_done(self, tmp_path):
        """A genuinely empty mailbox migrates nothing and that is a correct
        DONE. What makes it wrong is nothing migrated AND something failed."""
        d = self._user(tmp_path, mappings=0, failures=0)
        assert repair.false_done_users(d) == []
        d.close()

    def test_a_user_that_migrated_something_stays_done(self, tmp_path):
        """Partial failure is normal -- most runs have some."""
        d = self._user(tmp_path, mappings=5, failures=3)
        assert repair.false_done_users(d) == []
        d.close()

    def test_demoting_carries_the_real_reason(self, tmp_path):
        d = self._user(tmp_path)
        repair.demote_false_done(d, repair.false_done_users(d), dry_run=False)
        row = d.conn.execute(
            "SELECT status, notes FROM identity_map").fetchone()
        assert row["status"] == "FAILED"
        assert "migrated nothing" in row["notes"]
        assert "401" in row["notes"], "the cause must survive the demotion"
        d.close()

    def test_a_dry_run_changes_nothing(self, tmp_path):
        d = self._user(tmp_path)
        assert repair.demote_false_done(
            d, repair.false_done_users(d), dry_run=True) == 1
        assert d.conn.execute(
            "SELECT status FROM identity_map").fetchone()["status"] == "DONE"
        d.close()

    def test_demotion_runs_before_the_stale_user_pass(self, tmp_path):
        """stale_user_failures keys off status == DONE. Demoting second would
        let a user that migrated nothing have its own failure row resolved as
        "migrated on a later pass" -- erasing the evidence."""
        d = self._user(tmp_path)
        out = repair.run_all(d, None, None, apply=True)
        assert out.get("demoted") == 1
        assert d.conn.execute(
            "SELECT status FROM audit_log WHERE item_type='user'"
        ).fetchone()["status"] == "FAILED"
        d.close()


class TestManualAndAutomaticRepairAgree:
    """cmd_repair once had its own copy of the fix-up sequence, and the copies
    drifted immediately: the false-DONE demotion was added to run_all, and
    `repair --apply` kept reporting the finding on every run without ever
    applying it. The finding was printed, the fix never happened, and the
    output gave no hint of the difference."""

    def test_the_cli_applies_every_repair_run_all_does(self):
        """Asserted against the source, because the failure mode is a second
        implementation that looks right and does less."""
        import inspect

        import main
        src = inspect.getsource(main.cmd_repair)
        assert "run_all" in src, (
            "cmd_repair must delegate to repair.run_all, not reimplement it")
        for own in ("resolve_users(", "demote_false_done(",
                    "stale_grantee_failures("):
            assert f"repair.{own}" not in src, (
                f"cmd_repair calls repair.{own} directly, which is how the "
                f"two paths drifted before")


class TestBrokenFolderShares:
    """A folder's share is what everything inside inherits, so a failed
    folder grant takes every file in that folder with it -- where the old
    per-file recreation left each file holding its own copy. The raw failure
    count says nothing about that difference: live, 265 folder-grant failures
    across 147 folders sat in the same total as 142 file-grant failures,
    while gating 1,050 files against those files' own 142."""

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                       "VALUES('u@src','u@tgt')")
        d.conn.commit()
        return d

    def test_it_counts_the_files_behind_a_failed_folder(self, tmp_path):
        d = self._db(tmp_path)
        d.record_mapping("u@src", "dir1", "tD", "folder")
        for i in range(4):
            d.record_mapping("u@src", f"f{i}", f"t{i}", "file",
                             parent_target_id="tD")
        d.log_audit("u@src", "dir1:g@x", "acl", "FAILED", "Quota")
        out = repair.broken_folder_grants(d)
        assert out["folders"] == 1
        assert out["files_behind"] == 4
        d.close()

    def test_a_failed_file_grant_is_not_counted_as_a_door(self, tmp_path):
        """A file's own failed grant costs that one file, not a folder's
        worth -- conflating them is what hid the difference."""
        d = self._db(tmp_path)
        d.record_mapping("u@src", "f1", "t1", "file")
        d.log_audit("u@src", "f1:g@x", "acl", "FAILED", "Quota")
        assert repair.broken_folder_grants(d)["folders"] == 0
        d.close()

    def test_a_clean_ledger_reports_none(self, tmp_path):
        d = self._db(tmp_path)
        assert repair.broken_folder_grants(d) == {
            "folders": 0, "grants": 0, "files_behind": 0}
        d.close()

    def test_run_all_reports_them(self, tmp_path):
        d = self._db(tmp_path)
        d.record_mapping("u@src", "dir1", "tD", "folder")
        d.record_mapping("u@src", "f1", "t1", "file", parent_target_id="tD")
        d.log_audit("u@src", "dir1:g@x", "acl", "FAILED", "Quota")
        out = repair.run_all(d, None, None, apply=False)
        assert out["doors"]["folders"] == 1
        assert "folder share" in repair.summarise(out)
        d.close()


class TestStaleFolderFailuresDoNotRaiseAnAlarm:
    """audit_log survives a wipe on purpose, so old FAILED rows persist. As a
    re-run re-creates folders, those stale rows start finding a matching
    mapping and the warning climbs on its own.

    Live it went 1 -> 9 -> 98 with "952 files at risk" attached, and every
    folder sampled turned out to HOLD the grant it was reported as missing:
    they were satisfied by inheritance from a parent, so nothing wrote an
    explicit SUCCESS row to overwrite the old failure. An operator would have
    chased 98 folders that were fine.
    """

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                       "VALUES('u@src','u@tgt')")
        d.conn.commit()
        d.record_mapping("u@src", "dir1", "tD", "folder")
        d.record_mapping("u@src", "f1", "t1", "file", parent_target_id="tD")
        return d

    def _fail_at(self, d, when):
        d.log_audit("u@src", "dir1:g@x", "acl", "FAILED", "Quota")
        with d.write() as conn:
            conn.execute("UPDATE audit_log SET timestamp=? "
                         "WHERE item_id='dir1:g@x'", (when,))

    def test_a_failure_from_before_the_run_is_not_counted(self, tmp_path):
        d = self._db(tmp_path)
        self._fail_at(d, "2026-08-23T08:10:00Z")
        out = repair.broken_folder_grants(d, since="2026-08-25T02:25:00Z")
        assert out["folders"] == 0
        assert out["files_behind"] == 0
        d.close()

    def test_a_failure_from_this_run_is_counted(self, tmp_path):
        d = self._db(tmp_path)
        self._fail_at(d, "2026-08-25T09:00:00Z")
        out = repair.broken_folder_grants(d, since="2026-08-25T02:25:00Z")
        assert out["folders"] == 1
        assert out["files_behind"] == 1
        d.close()

    def test_without_a_window_everything_is_counted(self, tmp_path):
        """The post-run repair wants the whole ledger; only the live
        dashboard scopes to the current run."""
        d = self._db(tmp_path)
        self._fail_at(d, "2026-08-23T08:10:00Z")
        assert repair.broken_folder_grants(d)["folders"] == 1
        d.close()


class TestRepairPutsMissingGrantsBack:
    """Reconciling answers "is this grant actually missing?" and stops there.

    Leaving out the re-apply made "Repair" a misnomer: a live run finished
    with 447 failures, the pass resolved 1, and the 273 grants it had just
    confirmed absent stayed absent because nothing put them back.
    """

    class _Auth:
        def directory(self, tenant):
            return FakeDirectory(set())

    def _db(self, tmp_path, quota=3):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                       "VALUES('u@src','u@tgt')")
        d.conn.commit()
        d.record_mapping("u@src", "f1", "t1", "file")
        for i in range(quota):
            d.log_audit("u@src", f"f1:g{i}@x", "acl", "FAILED",
                        "Quota exceeded for quota metric 'Queries'")
        return d

    def test_applying_calls_the_re_apply_pass(self, tmp_path, monkeypatch):
        import acl_repair
        called = {}

        def fake(auth, db, settings, max_passes=6, on_pass=None):
            called["passes"] = max_passes
            return {"applied": 42, "passes": 2, "remaining": 0, "errors": []}

        monkeypatch.setattr(acl_repair, "repair_until_settled", fake)
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert out["reapplied"] == 42
        assert called["passes"] == 6
        d.close()

    def test_a_dry_run_never_re_applies(self, tmp_path, monkeypatch):
        """Reporting must not write to the target."""
        import acl_repair
        monkeypatch.setattr(
            acl_repair, "repair_until_settled",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("must not run during a dry run")))
        d = self._db(tmp_path)
        repair.run_all(d, self._Auth(), None, apply=False)
        d.close()

    def test_a_failing_re_apply_does_not_break_the_pass(self, tmp_path,
                                                        monkeypatch):
        import acl_repair
        monkeypatch.setattr(
            acl_repair, "repair_until_settled",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network down")))
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert any("re-apply" in e for e in out["errors"])
        d.close()

    def test_the_summary_names_what_was_put_back(self):
        line = repair.summarise({
            "survey": {"total": 447}, "reapplied": 273, "reapply_passes": 3,
            "errors": []})
        assert "273" in line and "re-applied" in line


class TestTheSurveyRunsOnABareConnection:
    """_repair_payload is handed a throwaway object carrying only `.conn`.

    Reading the last repair through a MigrationDB method raised
    AttributeError on that object; a broad `except` turned it into a null,
    and the panel rendered nothing with no error anywhere to explain it.
    """

    def test_last_repair_reads_from_a_connection_alone(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        run = d.repair_started()
        d.repair_finished(run, "299 grant(s) re-applied in 2 pass(es)")

        class _ConnOnly:
            pass

        bare = _ConnOnly()
        bare.conn = d.conn
        got = dbmod.last_repair_from(bare.conn)
        assert got["summary"] == "299 grant(s) re-applied in 2 pass(es)"
        assert got["running"] is False
        d.close()

    def test_a_run_still_in_flight_reads_as_running(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.repair_started()
        got = dbmod.last_repair_from(d.conn)
        assert got["running"] is True and got["finishedAt"] is None
        d.close()

    def test_no_repair_yet_is_none_not_an_error(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        assert dbmod.last_repair_from(d.conn) is None
        d.close()

    def test_the_method_and_the_function_agree(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.repair_finished(d.repair_started(), "same")
        assert d.last_repair() == dbmod.last_repair_from(d.conn)
        d.close()


class TestTheDominantCausesAreNamed:
    """88 failures survived a repair and the page called every one of them
    "not yet classified". 77 were a single known, self-clearing cause."""

    def test_a_scope_403_on_a_copy_is_its_own_family(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.log_audit("u@src", "f1", "file", "FAILED",
                    'server-side copy failed: exhausted 6 retries on HTTP 403 '
                    '(insufficientPermissions): returned "Request had '
                    'insufficient authentication scopes."')
        s = repair.survey(d)
        assert s["drive_scope_403"] == 1
        d.close()

    def test_an_invalid_session_is_its_own_family(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.log_audit("u@src", "u", "user", "FAILED",
                    "exhausted 6 retries on HTTP 401 (authError): "
                    "'Active session is invalid. Error code: 4'")
        assert repair.survey(d)["auth_session_invalid"] == 1
        d.close()

    def test_an_ordinary_copy_failure_is_not_swept_into_them(self, tmp_path):
        # The families must stay narrow, or "classified" stops meaning
        # anything and a real fault hides inside a benign label.
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.log_audit("u@src", "f1", "file", "FAILED",
                    "exhausted 6 retries on HTTP 500 (internalError)")
        s = repair.survey(d)
        assert s["drive_scope_403"] == 0
        assert s["auth_session_invalid"] == 0
        assert s["total"] == 1
        d.close()


class TestThisRunsOwnProgress:
    """"817,673 items migrated" is the whole ledger. A delta adding seventy
    items to it moves that number by a rounding error, so a run that was
    working looked identical to one that was not."""

    def _conn(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        return d

    def test_it_counts_only_what_this_run_touched(self, tmp_path):
        import api_server
        d = self._conn(tmp_path)
        d.conn.execute("INSERT INTO audit_log(source_user,item_id,item_type,"
                       "status,timestamp) VALUES('u','old','file','SUCCESS',"
                       "'2026-08-26T02:00:00Z')")
        d.conn.execute("INSERT INTO audit_log(source_user,item_id,item_type,"
                       "status,timestamp) VALUES('u','new','file','SUCCESS',"
                       "'2026-08-26T02:40:00Z')")
        d.conn.commit()
        out = api_server._progress_since(d.conn, "2026-08-26T02:36:57.722Z")
        assert out["moved"] == 1, "the row from before the run must not count"
        d.close()

    def test_the_millisecond_bound_is_truncated_not_compared_raw(self,
                                                                 tmp_path):
        # active_jobs stamps ms, audit_log does not, and '.' sorts below 'Z'
        # -- so a raw comparison pulls in the second before the run began.
        import api_server
        d = self._conn(tmp_path)
        d.conn.execute("INSERT INTO audit_log(source_user,item_id,item_type,"
                       "status,timestamp) VALUES('u','edge','file','SUCCESS',"
                       "'2026-08-26T02:36:57Z')")
        d.conn.commit()
        out = api_server._progress_since(d.conn, "2026-08-26T02:36:57.722Z")
        assert out["since"] == "2026-08-26T02:36:57Z"
        assert out["moved"] == 1
        d.close()

    def test_outcomes_are_kept_apart(self, tmp_path):
        import api_server
        d = self._conn(tmp_path)
        for item, status in (("a", "SUCCESS"), ("b", "FAILED"),
                             ("c", "SKIPPED_IS_DRAFT")):
            d.conn.execute("INSERT INTO audit_log(source_user,item_id,"
                           "item_type,status,timestamp) VALUES('u',?,'file',?,"
                           "'2026-08-26T03:00:00Z')", (item, status))
        d.conn.commit()
        out = api_server._progress_since(d.conn, "2026-08-26T02:00:00Z")
        assert (out["moved"], out["failed"], out["skipped"]) == (1, 1, 1)
        d.close()

    def test_no_run_means_no_panel_rather_than_zeroes(self, tmp_path):
        # A fabricated 0 reads as "this run did nothing", which is a
        # different claim from "there is no run".
        import api_server
        d = self._conn(tmp_path)
        assert api_server._progress_since(d.conn, None) is None
        d.close()


class TestRepairCoversStrandedItems:
    """Gmail and Calendar failures are the ones nothing else revisits."""

    class _Auth:
        def directory(self, tenant):
            return FakeDirectory(set())

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                       "VALUES('u@src','u@tgt')")
        d.conn.commit()
        d.log_audit("u@src", "m1", "message", "FAILED", "400 failedPrecondition")
        return d

    def test_applying_re_imports_them(self, tmp_path, monkeypatch):
        import retry_failed
        seen = {}
        monkeypatch.setattr(retry_failed, "retry",
                            lambda a, d, s, apply=False: seen.update(apply=apply)
                            or {"messages": 1, "events": 0, "retried": 1,
                                "unmapped_users": 0, "errors": []})
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert out["stranded_retried"] == 1 and seen["apply"] is True
        d.close()

    def test_a_dry_run_only_counts_them(self, tmp_path, monkeypatch):
        import retry_failed
        seen = {}
        monkeypatch.setattr(retry_failed, "retry",
                            lambda a, d, s, apply=False: seen.update(apply=apply)
                            or {"messages": 1, "events": 0, "retried": 0,
                                "unmapped_users": 0, "errors": []})
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=False)
        assert seen["apply"] is False and out["stranded"] == 1
        d.close()

    def test_a_failure_there_does_not_break_the_pass(self, tmp_path,
                                                     monkeypatch):
        import retry_failed
        monkeypatch.setattr(retry_failed, "retry",
                            lambda *a, **k: (_ for _ in ()).throw(
                                RuntimeError("gmail down")))
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert any("stranded retry" in e for e in out["errors"])
        d.close()

    def test_the_summary_names_them(self):
        line = repair.summarise({"survey": {"total": 6},
                                 "stranded_retried": 2, "errors": []})
        assert "2 stranded item(s) re-imported" in line


class TestStrandedDriveUsers:
    """The users a plain Drive re-run would actually fix -- item_type
    file/folder/shortcut only, and never the two patterns that already have
    their own, more specific family (scope-403, the transient backend error),
    or double-counting would inflate triage()'s retryable total."""

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                       "VALUES('u@src','u@tgt')")
        d.conn.commit()
        return d

    def test_a_plain_copy_failure_is_a_straggler(self, tmp_path):
        d = self._db(tmp_path)
        d.log_audit("u@src", "f1", "file", "FAILED",
                    "exhausted 6 retries on HTTP 500 (internalError)")
        assert repair.stranded_drive_users(d) == ["u@src"]
        assert repair.survey(d)["drive_stragglers"] == 1
        d.close()

    def test_a_folder_or_shortcut_failure_counts_too(self, tmp_path):
        d = self._db(tmp_path)
        d.log_audit("u@src", "d1", "folder", "FAILED", "some transient thing")
        d.log_audit("u@src", "s1", "shortcut", "FAILED", "some transient thing")
        assert repair.survey(d)["drive_stragglers"] == 2
        d.close()

    def test_an_acl_failure_is_not_a_straggler(self, tmp_path):
        """A grant failure has nothing to do with whether the file itself
        copied -- the file and its mapping already exist."""
        d = self._db(tmp_path)
        d.log_audit("u@src", "f1:a@tgt", "acl", "FAILED", "Quota exceeded")
        assert repair.stranded_drive_users(d) == []
        assert repair.survey(d)["drive_stragglers"] == 0
        d.close()

    def test_a_scope_403_is_not_double_counted_as_a_straggler(self, tmp_path):
        d = self._db(tmp_path)
        d.log_audit("u@src", "f1", "file", "FAILED",
                    'exhausted 6 retries on HTTP 403 (insufficientPermissions): '
                    'returned "Request had insufficient authentication scopes."')
        s = repair.survey(d)
        assert s["drive_scope_403"] == 1
        assert s["drive_stragglers"] == 0
        d.close()

    def test_a_backend_error_is_not_double_counted_either(self, tmp_path):
        d = self._db(tmp_path)
        d.log_audit("u@src", "f1", "file", "FAILED",
                    "exhausted 6 retries on HTTP 503: backendError")
        s = repair.survey(d)
        assert s["transient_backend"] == 1
        assert s["drive_stragglers"] == 0
        d.close()

    def test_a_user_appears_once_however_many_files_of_theirs_failed(self, tmp_path):
        d = self._db(tmp_path)
        d.log_audit("u@src", "f1", "file", "FAILED", "boom")
        d.log_audit("u@src", "f2", "file", "FAILED", "boom")
        assert repair.stranded_drive_users(d) == ["u@src"]
        d.close()

    def test_the_family_is_retryable(self):
        assert "drive_stragglers" in repair.RETRYABLE_FAMILIES


class TestRetryDriveStragglers:
    """A plain re-run of Drive for the affected user -- see the module's own
    docstring on why that alone fixes it, unlike Gmail/Calendar's stranded
    items."""

    def _db(self, tmp_path, *users):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        for src, tgt in users:
            d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                           "VALUES(?,?)", (src, tgt))
        d.conn.commit()
        return d

    def test_it_re_runs_drive_only_for_each_affected_user(self, tmp_path):
        d = self._db(tmp_path, ("a@src", "a@tgt"), ("b@src", "b@tgt"))
        seen = []

        def fake_migrate_user(auth, db, settings, src, tgt, services, delta, delta_days):
            seen.append((src, tgt, services))
            return {"status": "DONE"}
        out = repair.retry_drive_stragglers(
            None, d, None, apply=True, users=["a@src", "b@src"],
            _migrate_user=fake_migrate_user)
        assert out == {"attempted": 2, "retried": 2, "unmapped_users": 0, "errors": []}
        assert seen == [("a@src", "a@tgt", {"drive"}), ("b@src", "b@tgt", {"drive"})]
        d.close()

    def test_a_dry_run_only_counts_them(self, tmp_path):
        d = self._db(tmp_path, ("a@src", "a@tgt"))
        called = []
        out = repair.retry_drive_stragglers(
            None, d, None, apply=False, users=["a@src"],
            _migrate_user=lambda *a, **k: called.append(1) or {"status": "DONE"})
        assert out["attempted"] == 1 and not called
        d.close()

    def test_a_user_with_no_target_is_not_attempted(self, tmp_path):
        d = self._db(tmp_path)
        out = repair.retry_drive_stragglers(
            None, d, None, apply=True, users=["ghost@src"],
            _migrate_user=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not run")))
        assert out == {"attempted": 0, "retried": 0, "unmapped_users": 1, "errors": []}
        d.close()

    def test_a_retry_that_still_fails_is_not_counted_as_retried(self, tmp_path):
        d = self._db(tmp_path, ("a@src", "a@tgt"))
        out = repair.retry_drive_stragglers(
            None, d, None, apply=True, users=["a@src"],
            _migrate_user=lambda *a, **k: {"status": "FAILED"})
        assert out["attempted"] == 1 and out["retried"] == 0
        d.close()

    def test_an_exception_is_reported_not_raised(self, tmp_path):
        d = self._db(tmp_path, ("a@src", "a@tgt"))

        def boom(*a, **k):
            raise RuntimeError("token expired")
        out = repair.retry_drive_stragglers(None, d, None, apply=True,
                                            users=["a@src"], _migrate_user=boom)
        assert out["retried"] == 0
        assert any("token expired" in e for e in out["errors"])
        d.close()

    def test_with_no_users_argument_it_finds_them_itself(self, tmp_path):
        d = self._db(tmp_path, ("a@src", "a@tgt"))
        d.log_audit("a@src", "f1", "file", "FAILED", "boom")
        seen = []
        repair.retry_drive_stragglers(
            None, d, None, apply=True,
            _migrate_user=lambda *a, **k: seen.append(a[3]) or {"status": "DONE"})
        assert seen == ["a@src"]
        d.close()


class TestRepairCoversDriveStragglers:
    """Wired into run_all exactly like the ACL and stranded-item families --
    covered separately from TestRunAllFixesOnlyWhatItCanConfirm because it
    needs its own file-type fixture."""

    class _Auth:
        def directory(self, tenant):
            raise AssertionError("drive stragglers do not need the directory")

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email) "
                       "VALUES('u@src','u@tgt')")
        d.conn.commit()
        d.log_audit("u@src", "f1", "file", "FAILED", "exhausted 6 retries on HTTP 500")
        return d

    def test_applying_retries_them(self, tmp_path, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            repair, "retry_drive_stragglers",
            lambda a, d, s, apply=False, **k: seen.update(apply=apply)
            or {"attempted": 1, "retried": 1, "unmapped_users": 0, "errors": []})
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert out["stragglers_retried"] == 1 and seen["apply"] is True
        d.close()

    def test_a_dry_run_only_counts_them(self, tmp_path, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            repair, "retry_drive_stragglers",
            lambda a, d, s, apply=False, **k: seen.update(apply=apply)
            or {"attempted": 1, "retried": 0, "unmapped_users": 0, "errors": []})
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=False)
        assert seen["apply"] is False and out["stragglers"] == 1
        d.close()

    def test_a_failure_there_does_not_break_the_pass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            repair, "retry_drive_stragglers",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("api down")))
        d = self._db(tmp_path)
        out = repair.run_all(d, self._Auth(), None, apply=True)
        assert any("drive stragglers" in e for e in out["errors"])
        d.close()

    def test_the_summary_names_them(self):
        line = repair.summarise({"survey": {"total": 4}, "stragglers": 4,
                                 "stragglers_retried": 3, "errors": []})
        assert "3/4 drive straggler(s) re-copied" in line


class TestWhoIsInFlight:
    """The headline counters go still for hours on a real run.

    A user flips to DONE only when every service finishes, so 24 large
    mailboxes all mid-flight means done/running/pending do not move at all
    while hundreds of thousands of items do. Live, over 40 seconds:
    done 0->0, running 24->24, pending 175->175, items 129,668->130,448.
    """

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        for email, status, at in (("a@src", "RUNNING", "2026-08-26T07:00:00Z"),
                                  ("b@src", "RUNNING", "2026-08-26T07:30:00Z"),
                                  ("c@src", "DONE", "2026-08-26T06:00:00Z")):
            d.conn.execute("INSERT INTO identity_map(source_email,target_email,"
                           "status,status_at) VALUES(?,?,?,?)",
                           (email, email + ".tgt", status, at))
        d.conn.commit()
        return d

    def _write(self, d, user, item, itype, ts):
        d.conn.execute("INSERT INTO audit_log(source_user,item_id,item_type,"
                       "status,timestamp) VALUES(?,?,?,'SUCCESS',?)",
                       (user, item, itype, ts))
        d.conn.commit()

    def test_it_reports_only_users_actually_running(self, tmp_path):
        import api_server
        d = self._db(tmp_path)
        self._write(d, "a@src", "f1", "file", "2026-08-26T07:10:00Z")
        self._write(d, "c@src", "f2", "file", "2026-08-26T06:10:00Z")
        rows = api_server._running_users(d.conn)
        assert [r["sourceUser"] for r in rows] == ["a@src"]
        d.close()

    def test_it_counts_only_this_run_for_that_user(self, tmp_path):
        # Rows from before the user started belong to an earlier run.
        import api_server
        d = self._db(tmp_path)
        self._write(d, "a@src", "old", "file", "2026-08-26T06:00:00Z")
        self._write(d, "a@src", "new", "file", "2026-08-26T07:10:00Z")
        rows = api_server._running_users(d.conn)
        assert rows[0]["items"] == 1
        d.close()

    def test_it_says_what_the_user_is_working_on_now(self, tmp_path):
        # The type from the most recent row, so "still on files" and "now on
        # messages" are distinguishable without reading a log.
        import api_server
        d = self._db(tmp_path)
        self._write(d, "a@src", "f1", "file", "2026-08-26T07:10:00Z")
        self._write(d, "a@src", "m1", "message", "2026-08-26T07:20:00Z")
        rows = api_server._running_users(d.conn)
        assert rows[0]["lastType"] == "message"
        assert rows[0]["lastAt"] == "2026-08-26T07:20:00Z"
        d.close()

    def test_the_busiest_user_comes_first(self, tmp_path):
        import api_server
        d = self._db(tmp_path)
        self._write(d, "a@src", "f1", "file", "2026-08-26T07:10:00Z")
        for i in range(3):
            self._write(d, "b@src", f"f{i}", "file", "2026-08-26T07:40:00Z")
        rows = api_server._running_users(d.conn)
        assert [r["sourceUser"] for r in rows] == ["b@src", "a@src"]
        d.close()

    def test_a_user_that_has_written_nothing_yet_is_simply_absent(self,
                                                                  tmp_path):
        # Not a fabricated zero row: it has genuinely done nothing to report.
        import api_server
        d = self._db(tmp_path)
        assert api_server._running_users(d.conn) == []
        d.close()


class TestFailedSharedDrivesAreRetried:
    """Live: SEEDED-SD-10's create hit a transient 409, no drive resulted, and
    the automatic repair counted it and fixed nothing -- no family knew it."""

    ADMIN = "admin@src"

    def _db(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.log_audit(self.ADMIN, "sd-missing", "shared_drive", "FAILED", "409 requestId")
        d.log_audit(self.ADMIN, "sd-done", "shared_drive", "FAILED", "409 requestId")
        d.record_mapping(self.ADMIN, "sd-done", "tgt-done", "shared_drive")
        return d

    def test_only_a_still_unmapped_drive_counts(self, tmp_path):
        d = self._db(tmp_path)
        assert repair.survey(d)["shared_drives"] == 1
        assert "shared_drives" in repair.RETRYABLE_FAMILIES
        d.close()

    def test_the_retry_recreates_only_the_missing_one(self, tmp_path, monkeypatch):
        import shared_drives
        d = self._db(tmp_path)
        tried = []

        class Fake:
            def __init__(self, auth, db, settings, admin, tgt_admin, delta):
                self.db, self._key = db, lambda drive: admin

            def list_source_drives(self, all_drives):
                return [{"id": "sd-missing", "name": "SD-10"}, {"id": "sd-done", "name": "SD-1"}]

            def _safe_migrate_one(self, drive):
                tried.append(drive["id"])
                self.db.record_mapping(TestFailedSharedDrivesAreRetried.ADMIN, drive["id"],
                                       "tgt-new", "shared_drive")

        monkeypatch.setattr(shared_drives, "SharedDriveMigrator", Fake)
        s = type("S", (), {"source_admin": self.ADMIN, "target_admin": "admin@tgt"})()
        assert repair.retry_failed_shared_drives(None, d, s, apply=True) == 1
        assert tried == ["sd-missing"]
        assert repair.survey(d)["shared_drives"] == 0
        d.close()


class TestAStaleServiceFailureIsResolved:
    """yara's 09-26 'drive' unauthorized_client outlived 2,389 files migrated
    after it. A service-level row (item_id == the user) is stale once that
    service is recorded done."""

    def test_it_resolves_only_a_service_that_is_done(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.conn.execute("INSERT INTO identity_map(source_email,target_email,status) "
                       "VALUES('y@src','y@tgt','DONE')")
        d.conn.commit()
        d.mark_services_done("y@src", {"drive"})
        d.log_audit("y@src", "y@src", "drive", "FAILED", "unauthorized_client")
        d.log_audit("y@src", "y@src", "gmail", "FAILED", "still broken")
        rows = repair.stale_user_failures(d)
        assert [(r["item_type"]) for r in rows] == ["drive"]
        repair.resolve_users(d, rows, dry_run=False)
        st = d.conn.execute("SELECT item_type, status FROM audit_log ORDER BY item_type").fetchall()
        assert [tuple(r) for r in st] == [("drive", "SKIPPED_USER_LATER_MIGRATED"), ("gmail", "FAILED")]
        d.close()


class TestANoAddressMemberFailureIsRefiled:
    def test_the_empty_key_row_becomes_a_decision(self, tmp_path):
        d = dbmod.MigrationDB(str(tmp_path / "m.db"))
        d.log_audit("admin@src", "", "shared_drive_member", "FAILED",
                    "400 The specified emailAddress is invalid")
        repair.run_all(d, None, None, apply=True)
        assert d.conn.execute("SELECT status FROM audit_log WHERE item_type="
                              "'shared_drive_member'").fetchone()[0] == "SKIPPED_UNMAPPED_IDENTITY"
        d.close()
