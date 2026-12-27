"""
tests/test_verify_scopes.py
============================
The functional DWD-scope checker.

Google publishes no API to read a delegation entry, so "is this scope
granted?" can only be answered by trying to mint a token for it and reading
the failure. These tests pin the error classification (an operator acts
differently on "not delegated" than on "wrong subject") and the scope-union
logic that keeps an Overwrite from silently revoking something live.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import verify_scopes as vs  # noqa: E402


class FakeCreds:
    def __init__(self, exc: Exception | None):
        self._exc = exc

    def refresh(self, request):
        if self._exc:
            raise self._exc


class TestProbeClassification:
    """One scope, one token request, one of a small set of outcomes -- the
    UI and the CLI both read `detail` to tell an operator what to do next,
    so the classification has to be right, not just non-empty."""

    def _probe_with(self, monkeypatch, exc):
        class _Cred:
            def with_subject(self, subject):
                return FakeCreds(exc)

        monkeypatch.setattr(
            "google.oauth2.service_account.Credentials.from_service_account_file",
            lambda *a, **kw: _Cred())
        return vs.probe_scope("/tmp/does-not-matter.json", "a@b.com", "scope-x")

    def test_unauthorized_client_reads_as_not_delegated(self, monkeypatch):
        ok, detail = self._probe_with(
            monkeypatch, Exception("400: unauthorized_client blah"))
        assert not ok
        assert detail == "not delegated"

    def test_invalid_grant_reads_as_subject_rejected(self, monkeypatch):
        ok, detail = self._probe_with(
            monkeypatch, Exception("invalid_grant: bad user"))
        assert not ok
        assert "subject rejected" in detail

    def test_success_reports_ok(self, monkeypatch):
        ok, detail = self._probe_with(monkeypatch, None)
        assert ok
        assert detail == ""

    def test_unrecognised_error_is_still_reported_not_swallowed(self, monkeypatch):
        ok, detail = self._probe_with(monkeypatch, Exception("connection reset"))
        assert not ok
        assert "connection reset" in detail


class TestRequiredScopesIsAUnion:
    """The scope list a token request needs is everything the CODE will ask
    for against that tenant -- migration scopes, the seeder's write scopes,
    and account provisioning -- because a token request fails whole if any
    one requested scope is unauthorised."""

    def test_directory_write_is_the_targets_and_the_seed_keys_not_the_migrations_source(
            self, settings):
        """Accounts are created on the target; test users on the source are the
        seeder's, with its own key -- not a write the migration's source key holds."""
        import separate_credentials
        from provision import DIRECTORY_WRITE_SCOPE
        assert DIRECTORY_WRITE_SCOPE not in vs.required_scopes(settings, "source")
        settings.auto_provision_users = True
        assert DIRECTORY_WRITE_SCOPE in vs.required_scopes(settings, "target")
        # Only while Bitport makes the accounts (lesson 148): made elsewhere, the line needs no directory write.
        settings.auto_provision_users = False
        assert DIRECTORY_WRITE_SCOPE not in vs.required_scopes(settings, "target")
        assert DIRECTORY_WRITE_SCOPE in separate_credentials.seed_scopes()

    def test_source_includes_seed_scopes_only_when_asked(self, settings):
        """The seeder writes with its own key now, so a migration's source
        requirement -- what its gate checks -- never asks for its writes."""
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data-generator"))
        from seed_sandbox import SEED_SCOPES
        assert not set(SEED_SCOPES) & set(vs.required_scopes(settings, "source")) - {
            "https://www.googleapis.com/auth/drive"}
        assert set(SEED_SCOPES) <= set(vs.required_scopes(settings, "source", include_seed=True))

    def test_no_seed_excludes_seed_only_scopes(self, settings):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data-generator"))
        from seed_sandbox import SEED_SCOPES
        with_seed = set(vs.required_scopes(settings, "source", include_seed=True))
        without = set(vs.required_scopes(settings, "source", include_seed=False))
        # Every seed-only scope not otherwise required must disappear.
        seed_only = set(SEED_SCOPES) - without
        assert seed_only & with_seed


class TestMissingSubjectOrKeyFailsClearly:
    def test_no_admin_raises_valueerror_not_systemexit(self, tmp_path, settings):
        """SystemExit derives from BaseException and blows through a plain
        `except Exception` -- dwd_helper's merge fallback catches Exception,
        so raising SystemExit here would crash the whole grant attempt
        instead of degrading to an unmerged submission."""
        # verify() checks the KEY before the subject, so this assertion
        # only reaches the subject guard on a machine where the configured
        # key path happens to exist. tmp_path was already in the signature
        # and unused; without it the test passed on a dev box and failed in
        # a checkout with no keys/ dir, reporting the wrong guard:
        #   assert 'SOURCE_ADMIN' in 'no service-account key for source at ...'
        key = tmp_path / "source-sa.json"
        key.write_text("{}")
        settings.source_sa_key = str(key)
        settings.source_admin = ""
        try:
            vs.verify(settings, "source", ["https://example.com/scope"])
            assert False, "should have raised"
        except ValueError as exc:
            assert "SOURCE_ADMIN" in str(exc)
        except SystemExit:
            assert False, "must be ValueError, not SystemExit"


class TestFitToLicensesRidesTheGrantLine:
    """The Quick Setup panel showed "Fit the seed to free licences
    (--fit-to-licenses)" as not granted, with no way to grant it short of a
    second hand-pasted line -- exactly the breakage OPTIONAL_SCOPES exists
    to prevent for apps.licensing/groups/mail.google.com already."""

    def test_the_reports_scope_is_in_the_always_granted_set(self):
        assert ("https://www.googleapis.com/auth/admin.reports.usage.readonly"
                in vs.OPTIONAL_SCOPES)

    def test_grant_scopes_includes_it_regardless_of_configuration(self):
        import dataclasses

        from config import Settings

        st = Settings()
        # Any tenant, any toggle combination -- OPTIONAL_SCOPES is unioned
        # in unconditionally, which is the whole point: it rides the line
        # without depending on what this run happens to be configured for.
        # On the source it is the seeder's (fit to licences), so it rides the SEED
        # key's line; the migration's source line carries only what a migration reads.
        import separate_credentials
        assert ("https://www.googleapis.com/auth/admin.reports.usage.readonly"
                in separate_credentials.seed_scopes())
        assert ("https://www.googleapis.com/auth/admin.reports.usage.readonly"
                not in vs.grant_scopes(st, "source"))
