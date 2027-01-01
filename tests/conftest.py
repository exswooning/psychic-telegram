"""
tests/conftest.py
=================
Shared fixtures. Every test runs against the *real* engine modules — only the
Google transport and the media helpers are swapped for fakes.
"""

from __future__ import annotations

import os
import sys

import pytest

# Auto-sizing would split a test's pass across real child processes on a many-core machine.
os.environ.setdefault("MIGRATE_PROCESSES", "1")
# The code's default is server_side now; these tests were written against the
# download_upload path and say so here rather than in every Settings() they build.
os.environ.setdefault("TRANSFER_MODE", "download_upload")
# readiness.gate asks Google about the configured tenants before every run; a test's
# fake pair has none. tests/test_readiness.py drives it directly.
os.environ.setdefault("BITPORT_READINESS_GATE", "0")
os.environ.setdefault("BITPORT_PREFLIGHT", "0")      # start_checks.py asks the network and the box
# The comment check reads every file here: the tests were written for that, and a 5% sample of a 3-file fixture is one file.
# tests/test_verify_comment_progress.py drives the sample directly.
os.environ.setdefault("VERIFY_COMMENT_SAMPLE", "1")
# Never the developer's own ledger: Settings() defaults to ./migration.db, and a run
# claims its ledger for the configured pair -- a test's fake pair archived the real one.
import tempfile as _tempfile  # noqa: E402
os.environ["MIGRATION_DB"] = os.path.join(_tempfile.mkdtemp(prefix="bitport-tests-"), "migration.db")
_SUITE_DB = os.environ["MIGRATION_DB"]

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import control_plane_db as _test_cpdb  # noqa: E402
# Source protection must see a real readable registry, even for fake tenants.
# MIGRATION_DB above is a fresh temporary path, never the checkout's ledger.
_test_cpdb.apply_migrations(os.environ["MIGRATION_DB"])

import calendar_engine  # noqa: E402
import drive_engine  # noqa: E402
import gmail_engine  # noqa: E402
import main  # noqa: E402, F401 - before any test puts a stand-in into auth: who imports main first would leave it there for good
import verify_sample  # noqa: E402
from config import Settings  # noqa: E402
from db import MigrationDB  # noqa: E402
from resilience import DailyQuotaGuard  # noqa: E402
from tests.fakes import FakeAuth, FakeDownloader, FakeIoUpload, FakeMediaUpload  # noqa: E402

SRC_USER = "alice@tenanta.com"
TGT_USER = "alice@tenantb.com"

# keys/{id}/ and data/accounts/{id}/ are real folders in the checkout. Under xdist two
# workers each made "account 2", shared one folder, and each one's cleanup deleted the
# other's key -- so each worker numbers its accounts from its own million.
_OWN_IDS = range(int(os.getenv("PYTEST_XDIST_WORKER", "gw0")[2:]) * 10**6,
                 (int(os.getenv("PYTEST_XDIST_WORKER", "gw0")[2:]) + 1) * 10**6)


def _own(name: str) -> bool:
    return name.isdigit() and int(name) in _OWN_IDS


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings()
    # Legacy fidelity regressions deliberately exercise full checks. New default
    # counts policy has its own tests and never substitutes for these comparisons.
    s.mail_completion_check = "full"
    s.mail_link_scan = "exhaustive"
    s.db_path = str(tmp_path / "migration.db")
    s.scratch_dir = str(tmp_path / "scratch")
    s.source_domain = "tenanta.com"
    s.target_domain = "tenantb.com"
    # Keep the suite fast: real backoff would make the retry tests take minutes.
    s.max_retries = 4
    s.base_backoff = 0.001
    s.max_backoff = 0.004
    s.per_user_qps = 10_000.0     # effectively disable pacing in tests
    # Same reason, for the Drive buckets: their real defaults (Google's 3/sec
    # for writes) would pace every faked call and turn a 14s suite into
    # a multi-minute one. Tests that care about pacing set it themselves.
    s.drive_write_qps = s.drive_read_qps = s.drive_project_qps = 10_000.0
    s.dry_run = False
    s.owned_only = True
    # Off here, on in production. gmail_engine refuses to start when this is
    # on and no Drive has migrated -- correct for a real run, and it would
    # otherwise fail every mail test that never asked about rewriting. Tests
    # that DO ask set it True and seed a Drive mapping; the production
    # default is pinned in test_rewrite_toggle.py, not here.
    s.rewrite_drive_links = False
    # Same again: on in production (a user is verified as they finish), off here so a
    # migration test does not grow a checker thread it never asked for. The default is
    # pinned in test_verify_on_completion.py.
    s.first_pass_acceptance = False  # exercised explicitly by first-pass tests
    s.auto_provision_users = False  # profile tests opt into provisioning
    s.verify_on_complete = False
    s.migration_checks_enabled = False
    s.auto_repair_on_verification = False
    # Real Drive takes minutes to move a commented file's time; a test must not sleep for them.
    s.mtime_settle_sec = 0
    os.makedirs(s.scratch_dir, exist_ok=True)
    return s


@pytest.fixture
def db(settings) -> MigrationDB:
    d = MigrationDB(settings.db_path)
    yield d
    d.close()


@pytest.fixture
def identity(db):
    """The default one-user mapping used by most tests."""
    from db import bulk_seed_identities

    bulk_seed_identities(db, [(SRC_USER, TGT_USER)])
    return db


@pytest.fixture(autouse=True)
def _gmail_quota_state_in_tmp(tmp_path, monkeypatch):
    """verify_gmail_quota keeps its shared budget under ~/.cache; a test must never read or write the
    real one (a cooldown left by one run would pace the next)."""
    import verify_gmail_quota
    monkeypatch.setattr(verify_gmail_quota.Path, "home", lambda: tmp_path)


@pytest.fixture(autouse=True)
def _not_this_computers_google_cloud(tmp_path, monkeypatch):
    """Approving a migration, and its clean-up, end every Google Cloud sign-in of the computer they run on. On 1 Jan 2027 a
    practice migration did that to its developer's Mac: a test only ever finds the sign-ins it made itself (lesson 282)."""
    import gcloud_signout
    real = gcloud_signout.throwaways
    monkeypatch.setattr(gcloud_signout, "AMBIENT", str(tmp_path / "gcloud"))
    monkeypatch.setattr(gcloud_signout, "throwaways", lambda: [c for c in real() if c.startswith(str(tmp_path))])


@pytest.fixture(autouse=True)
def _reset_chat_shared_state():
    """FakeChat shares one store per tenant (as real Chat does), so it has to
    be cleared between tests or spaces leak across them."""
    from tests.fakes import FakeChat

    FakeChat.reset_shared()
    yield
    FakeChat.reset_shared()


@pytest.fixture(autouse=True)
def _sandbox_is_unprotected(tmp_path_factory, monkeypatch):
    """These tests operate a sandbox, so give them one.

    domain_guard protects every CONFIGURED domain by default -- the setup
    wizard writing a tenant_configs row IS the protection. That is the right
    default for a deployment and the wrong one for a suite: almost every
    test here builds a seed or reset command against whatever domain it just
    put in the environment, which the guard then correctly refuses.

    So configured_domains() is emptied for the suite. What remains is the
    behaviour these tests were written against and still assert: an explicit
    PROTECTED_DOMAINS entry refuses, and nothing else does. Protection by
    default is exercised directly, and only, in test_domain_guard.py, which
    patches this same seam itself and is therefore unaffected.

    REVOCATIONS_PATH is redirected too, so no test can write a revocation
    into the checkout -- an unprotected_domains.json left behind by a test
    run would travel to a deployment as real state.
    """
    import domain_guard

    monkeypatch.setattr(
        domain_guard, "REVOCATIONS_PATH",
        str(tmp_path_factory.mktemp("guard") / "unprotected.json"))
    monkeypatch.setattr(domain_guard, "configured_domains", lambda: set())
    # The permanent source registry (migration 013) reads the shared control-plane
    # database, which a faked Settings points elsewhere and which keeps every source
    # an earlier test configured. Only the live SOURCE_DOMAIN counts here; the
    # registry itself is tested where it is patched (test_missing_mail_recovery.py).
    monkeypatch.setattr(domain_guard, "source_domains",
                        lambda: {d for d in {domain_guard._norm(os.getenv("SOURCE_DOMAIN", ""))} if d})
    # And the suite's live source is a declared sandbox, as an operator would declare
    # one before seeding it (never a government domain). A test about source
    # protection itself takes this away with the `real_source_guard` fixture.
    real_revocations = domain_guard.revocations

    def _with_suite_sandbox():
        got = dict(real_revocations())
        d = domain_guard._norm(os.getenv("SOURCE_DOMAIN", ""))
        if d and not domain_guard.is_government(d):
            got.setdefault(d, {"by": "tests", "reason": "the suite's sandbox source", "at": ""})
        return got
    monkeypatch.setattr(domain_guard, "revocations", _with_suite_sandbox)
    monkeypatch.setattr(domain_guard, "_real_revocations", real_revocations, raising=False)
    yield


@pytest.fixture
def real_source_guard(monkeypatch):
    """Source protection exactly as deployed: no suite sandbox."""
    import domain_guard
    monkeypatch.setattr(domain_guard, "revocations", domain_guard._real_revocations)


@pytest.fixture(autouse=True)
def _signup_open_for_tests(monkeypatch):
    """Self-service signup is CLOSED by default on a real install (see
    api_server._signup_open) -- signing up mints a session, so an open form
    bypasses the sign-in check and its second factor entirely. Most fixtures
    here build their accounts through that endpoint, so the suite opts in
    explicitly rather than the production default being the weaker one."""
    monkeypatch.setenv("BITPORT_SIGNUP_OPEN", "1")


@pytest.fixture(autouse=True, scope="session")
def _sweep_a_killed_runs_keys():
    """A run killed mid-test skips _cleanup_account_dirs below, and its fake key under
    keys/{id}/ then reads as an uploaded key to the next run (live: twice in one
    session, each time a false failure). Only a file holding a test's stub key goes --
    "FAKE", "abc": under 200 characters, where a real private key is ~1,700 -- and a
    numbered directory only when that emptied it."""
    import json

    import accounts_auth

    keys_dir = os.path.join(accounts_auth.HERE, "keys")
    for name in (os.listdir(keys_dir) if os.path.isdir(keys_dir) else []):
        d = os.path.join(keys_dir, name)
        if not (_own(name) and os.path.isdir(d)):
            continue
        removed = False
        for f in os.listdir(d):
            p = os.path.join(d, f)
            try:
                with open(p, encoding="utf-8") as fh:
                    pk = json.load(fh).get("private_key")
                fake = isinstance(pk, str) and 0 < len(pk) < 200
            except (OSError, ValueError, AttributeError):
                continue
            if fake:
                os.remove(p)
                removed = True
        if removed and not os.listdir(d):
            os.rmdir(d)
    yield


@pytest.fixture(autouse=True, scope="session")
def _accounts_numbered_per_worker():
    import contextlib
    import sqlite3

    import control_plane_db as cpdb

    real = cpdb.apply_migrations

    def apply(db_path=None):
        out = real(db_path)
        with contextlib.closing(sqlite3.connect(db_path or cpdb._db_path())) as c, c:
            if not c.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = "
                             "'accounts'", (_OWN_IDS.start,)).rowcount:
                c.execute("INSERT INTO sqlite_sequence VALUES ('accounts', ?)",
                          (_OWN_IDS.start,))
        return out

    with pytest.MonkeyPatch.context() as mp:
        if _OWN_IDS.start:
            mp.setattr(cpdb, "apply_migrations", apply)
        yield


@pytest.fixture(autouse=True)
def _cleanup_account_dirs():
    """accounts_auth.create_account() writes real directories under
    data/accounts/{id}/ and keys/{id}/, relative to the actual repo
    checkout (accounts_auth.HERE) -- not a tmp_path, because the whole
    point is that they need to exist at a stable path across process
    restarts. Every test that signs up an account (directly or through
    api_server.py's /api/v2/auth/signup) would otherwise leave numbered
    directories behind in the real repo on every run. Snapshot which
    numeric dirs exist before, sweep anything new after.
    """
    import shutil

    import accounts_auth

    def _numeric_dirs(base: str) -> set[str]:
        if not os.path.isdir(base):
            return set()
        return {name for name in os.listdir(base) if _own(name)}

    data_accounts = os.path.join(accounts_auth.HERE, "data", "accounts")
    keys_dir = os.path.join(accounts_auth.HERE, "keys")
    before_data = _numeric_dirs(data_accounts)
    before_keys = _numeric_dirs(keys_dir)
    yield
    for name in _numeric_dirs(data_accounts) - before_data:
        shutil.rmtree(os.path.join(data_accounts, name), ignore_errors=True)
    for name in _numeric_dirs(keys_dir) - before_keys:
        shutil.rmtree(os.path.join(keys_dir, name), ignore_errors=True)


@pytest.fixture
def auth(settings, monkeypatch) -> FakeAuth:
    """
    Swap the media helpers in the engine modules for in-memory doubles.

    Note we patch the *module attribute* the engine actually calls, not the
    googleapiclient package — so a refactor that changes how the engine imports
    these will surface as a test failure rather than silently bypassing the fake.
    """
    monkeypatch.setattr(drive_engine, "MediaFileUpload", FakeMediaUpload)
    monkeypatch.setattr(drive_engine, "MediaIoBaseDownload", FakeDownloader)
    monkeypatch.setattr(verify_sample, "MediaIoBaseDownload", FakeDownloader)
    monkeypatch.setattr(gmail_engine, "MediaFileUpload", FakeMediaUpload)
    monkeypatch.setattr(gmail_engine, "MediaIoBaseUpload", FakeIoUpload)
    return FakeAuth(settings)


@pytest.fixture
def quota(db, settings) -> DailyQuotaGuard:
    return DailyQuotaGuard(db, TGT_USER, settings.effective_upload_cap())


@pytest.fixture
def migrator(auth, db, settings, identity, quota):
    """A DriveMigrator wired to empty source and target fakes."""
    return drive_engine.DriveMigrator(
        auth, db, settings, SRC_USER, TGT_USER, quota
    )


@pytest.fixture
def gmail_migrator(auth, db, settings, identity):
    return gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)


@pytest.fixture
def cal_migrator(auth, db, settings, identity):
    return calendar_engine.CalendarMigrator(auth, db, settings, SRC_USER, TGT_USER)


@pytest.fixture(autouse=True)
def _capacity_unknown(monkeypatch):
    """A migration start reads both tenants' capacity live; in the suite every number is
    unknown, which never refuses. A test about capacity sets its own."""
    import tenant_capacity
    tenant_capacity.__dict__.setdefault("real_read", tenant_capacity.read)
    monkeypatch.setattr(tenant_capacity, "read", lambda settings, side: {"users": None, "storage": None, "errors": {}})


@pytest.fixture(autouse=True)
def _profiles_read_back_at_once(monkeypatch):
    """user_profiles waits for Google's Directory to show a write; tests do not."""
    import user_profiles
    monkeypatch.setattr(user_profiles, "_sleep", lambda s: None)


@pytest.fixture(autouse=True)
def _staging_drives_settle_at_once(monkeypatch):
    """A catch-up gives a staging drive it just made a moment before the first copy; tests do not."""
    import drive_engine
    monkeypatch.setattr(drive_engine, "STAGING_SETTLE_SEC", 0)


@pytest.fixture(autouse=True)
def _no_run_env_leaks():
    """What a test leaves in os.environ goes with it. A run exports per-run state to its own children that way
    (DRIVE_FAILED_USERS: whose mail an ordered run holds back; SCOPE_DROPPED: the
    passes it switched off), the clean-up of a migration its administrator's login. In production each is its own process; in the
    suite one test's ordered run held the NEXT test's mail back and dropped its chat, and a login left behind had another
    test's start refused (lesson 293)."""
    before = dict(os.environ)
    yield
    for name in set(os.environ) - set(before):
        del os.environ[name]
    os.environ.update(before)
    for name in ("DRIVE_FAILED_USERS", "SCOPE_DROPPED", "CONTROL_PLANE_DB"):
        os.environ.pop(name, None)
    # test_control_plane sets this without monkeypatch and deletes the file: whichever test the worker ran next
    # then opened an empty database ("no such table: migration_lifecycle", 28 Dec 2026).
    os.environ["MIGRATION_DB"] = _SUITE_DB
    # Stop and memory pause are process-wide too: a test that pressed Stop left every
    # later Gmail run stopping before its first message.
    main_mod = sys.modules.get("main")
    if main_mod is not None:
        main_mod.SHUTDOWN.clear()
        main_mod.MEMORY_PAUSE.clear()
