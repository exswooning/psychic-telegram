"""dwd_helper overwrites a delegation entry, so the live set must be probed in FULL.

The Admin console's only edit is Overwrite: every live scope missing from the
submitted line is revoked. The merge probed only today's default toggles (and the
legacy account's settings), so it would have revoked `drive` -- which server-side
needs -- and the seeder's write scopes on the same client. And when the probe
failed, it submitted the short list anyway.
"""
import os

import pytest

import dwd_helper


def test_the_probe_knows_every_scope_the_code_names():
    known = dwd_helper._every_known_scope()
    for s in ("https://www.googleapis.com/auth/drive",                 # server-side
              "https://www.googleapis.com/auth/chat.delete",           # seeder reset
              "https://www.googleapis.com/auth/calendar.acls.readonly",
              "https://www.googleapis.com/auth/gmail.insert"):
        assert s in known, s


def test_the_merge_keeps_everything_live_and_adds_only_what_was_asked(settings, monkeypatch):
    import verify_scopes
    live = {"https://www.googleapis.com/auth/drive",
            "https://www.googleapis.com/auth/gmail.readonly"}
    probed = {}

    def verify(st, tenant, scopes):
        probed["scopes"] = set(scopes)
        return [{"scope": s, "ok": s in live} for s in scopes]
    monkeypatch.setattr(verify_scopes, "verify", verify)
    want = "https://www.googleapis.com/auth/chat.spaces.readonly"
    merged, added, got_live = dwd_helper._merge_with_live(settings, "source", want)
    assert "https://www.googleapis.com/auth/drive" in probed["scopes"]     # probed although not asked
    assert set(merged) == live | {want} and added == [want] and got_live == live


def test_a_probe_that_fails_refuses_rather_than_overwriting(monkeypatch):
    ran = []
    monkeypatch.setattr(dwd_helper, "_merge_with_live",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("no key")))
    monkeypatch.setattr(dwd_helper, "run", lambda *a, **k: ran.append(a) or 0)
    rc = dwd_helper.main(["--tenant", "source", "--client-id", "123", "--scopes", "x"])
    assert rc == 1 and ran == []


def test_a_scope_google_did_not_answer_for_refuses_the_overwrite(settings, monkeypatch):
    """Lesson 220: with the Wi-Fi down the live set read as empty, so the line would have been the asked scopes alone."""
    import verify_scopes
    monkeypatch.setattr(verify_scopes, "verify", lambda st, tenant, scopes: [
        {"scope": s, "ok": None if s.endswith("/drive") else False, "detail": "Google did not answer: down"} for s in scopes])
    monkeypatch.setattr(dwd_helper, "run", lambda *a, **k: pytest.fail("wrote the list"))
    assert dwd_helper.main(["--tenant", "target", "--client-id", "123", "--scopes", "x"]) == 1


class TestTheSourceConsoleSignsInAsTheSourceAdmin:
    def test_its_own_admin_when_on_its_own_domain(self, settings, monkeypatch):
        settings.source_domain = "source.example"
        monkeypatch.setenv("DWD_EMAIL", "target-admin@target.example")
        monkeypatch.setenv("DWD_PASSWORD", "t")
        monkeypatch.setenv("DWD_EMAIL_SOURCE", "admin@source.example")
        monkeypatch.setenv("DWD_PASSWORD_SOURCE", "s")
        dwd_helper._sign_in_as_source_admin(settings)
        assert os.environ["DWD_EMAIL"] == "admin@source.example"
        assert os.environ["DWD_PASSWORD"] == "s"

    def test_never_another_tenants_admin(self, settings, monkeypatch):
        """A client's source is not our sandbox: our admin's login is never typed
        into it, and neither is the target admin's."""
        settings.source_domain = "client.example"
        monkeypatch.setenv("DWD_EMAIL", "target-admin@target.example")
        monkeypatch.setenv("DWD_PASSWORD", "t")
        monkeypatch.setenv("DWD_EMAIL_SOURCE", "admin@source.example")
        monkeypatch.setenv("DWD_PASSWORD_SOURCE", "s")
        dwd_helper._sign_in_as_source_admin(settings)
        assert "DWD_EMAIL" not in os.environ and "DWD_PASSWORD" not in os.environ


def test_the_after_check_verifies_against_the_accounts_own_key(monkeypatch):
    import inspect
    assert "settings or Settings()" in inspect.getsource(dwd_helper.run)
    assert "settings=st" in inspect.getsource(dwd_helper.main)


class TestItNeverEditsTheWrongEntry:
    """Live: run() clicked our row, then the FIRST Edit button on the page -- Google's
    Data Migration client's -- and gave that client our 33 scopes. Add new, addressed
    by the client ID we type, cannot be pointed at another row."""

    def test_no_row_edit_button_is_ever_used(self):
        import inspect
        code = "\n".join(l for l in inspect.getsource(dwd_helper.run).splitlines()
                         if not l.strip().startswith("#"))
        assert 'name="Edit"' not in code

    def test_a_dialog_for_another_client_is_refused_before_authorize(self):
        import inspect
        src = inspect.getsource(dwd_helper.run)
        assert src.index("REFUSING: the dialog's client ID") < src.index('clicking Authorize')

    def test_the_row_is_read_back_after_authorize(self):
        assert dwd_helper._row_scope_count(
            "sa@x\t115128313431159674171\thttps://mail.google.com/.../auth/admin.directory.group+28 More") == 30
        assert dwd_helper._row_scope_count("sa\t1\thttps://mail.google.com/\tView details") == 1
        assert dwd_helper._row_scope_count("Name Client ID") is None


class TestTheRunsOwnRegrant:
    def test_a_source_regrant_needs_the_source_admin_on_its_own_domain(self, settings, monkeypatch):
        import scope_guard
        settings.source_domain = "source.example"
        monkeypatch.setenv("DWD_EMAIL_SOURCE", "admin@source.example")
        monkeypatch.setenv("DWD_PASSWORD_SOURCE", "s")
        assert scope_guard.can_repair(settings, "source") is True
        settings.source_domain = "client.example"
        assert scope_guard.can_repair(settings, "source") is False

    def test_it_runs_dwd_helper_for_the_account_given(self, settings, monkeypatch):
        import scope_guard
        settings.account_id = 7
        settings.source_domain = "source.example"
        monkeypatch.setenv("DWD_EMAIL_SOURCE", "admin@source.example")
        monkeypatch.setenv("DWD_PASSWORD_SOURCE", "s")
        seen = {}

        class P:
            returncode, stdout, stderr = 0, "", ""
        def run(argv, **k):
            seen["argv"] = argv
            return P()
        monkeypatch.setattr(scope_guard.subprocess, "run", run)
        gap = scope_guard.ScopeGap(tenant="source", subject="admin@source.example", client_id="123",
                                   missing=["https://www.googleapis.com/auth/chat.spaces.readonly"])
        ok, _ = scope_guard.repair(gap, settings=settings)
        assert ok and seen["argv"][-2:] == ["--account-id", "7"]


class TestTheOverwriteBoxIsProvenTicked:
    """Live, a click on the label text left "Overwrite existing client ID"
    unticked, and Authorize sat on "Client ID already exists"."""

    class _Box:
        def __init__(self, ticks_on):
            self.checked, self.ticks_on = False, ticks_on
        def check(self, **k):
            if self.ticks_on == "check":
                self.checked = True
        def click(self, **k):
            if self.ticks_on == "click":
                self.checked = True
        def is_checked(self):
            return self.checked

    class _Loc:
        def __init__(self, box):
            self.box = box
        def count(self):
            return 1 if self.box else 0
        @property
        def first(self):
            return self.box

    def _dialog(self, box, text="Check the 'Overwrite existing client ID' box"):
        t = self
        class D:
            def get_by_role(self, role, name=None):
                return t._Loc(box)
            def locator(self, sel):
                return t._Loc(None)
            def get_by_label(self, lab):
                return t._Loc(None)
            def inner_text(self):
                return text
        return D()

    def test_the_control_itself_is_ticked_and_checked(self):
        import dwd_helper
        box = self._Box("click")
        assert dwd_helper._tick_overwrite(self._dialog(box), self._Loc(None).first or type(
            "L", (), {"click": lambda s, **k: None})())
        assert box.checked

    def test_a_box_that_will_not_tick_is_reported_not_assumed(self):
        import dwd_helper
        box = self._Box("never")
        label = type("L", (), {"click": lambda s, **k: None})()
        assert not dwd_helper._tick_overwrite(self._dialog(box), label)

    def test_authorize_is_not_pressed_on_an_unticked_box(self):
        import inspect

        import dwd_helper
        src = inspect.getsource(dwd_helper.run)
        assert src.index("if not _tick_overwrite(") < src.index("auth_btn.first.click()", src.index("_tick_overwrite"))
        assert "return 7" in src


class TestTheTargetLoginIsTheTargetsOwn:
    """Live 2026-10-23: the shared target login was a sandbox's and was offered for
    mdharan.com's console. Never another tenant's sign-in, on either side."""

    def test_a_login_from_another_domain_is_never_offered(self, settings, monkeypatch, tmp_path):
        import admin_secrets
        import scope_guard
        settings.target_domain, settings.account_id = "mdharan.example", 5
        monkeypatch.setattr(admin_secrets, "LOGIN_DIR", str(tmp_path))
        monkeypatch.setenv("DWD_EMAIL", "admin@target2.sandbox.example")
        monkeypatch.setenv("DWD_PASSWORD", "sandbox-pw")
        assert scope_guard.can_repair(settings, "target") is False

    def test_the_accounts_own_kept_login_is_used(self, settings, monkeypatch, tmp_path):
        import admin_secrets
        import scope_guard
        settings.target_domain, settings.account_id = "mdharan.example", 5
        monkeypatch.setattr(admin_secrets, "LOGIN_DIR", str(tmp_path))
        monkeypatch.setenv("DWD_EMAIL", "admin@target2.sandbox.example")
        monkeypatch.setenv("DWD_PASSWORD", "sandbox-pw")
        admin_secrets.save_teardown_login(5, "target", "admin@mdharan.example", "own-pw")
        assert scope_guard._console_login(settings, "target") == {
            "DWD_EMAIL": "admin@mdharan.example", "DWD_PASSWORD": "own-pw"}

    def test_a_government_sources_console_is_never_signed_in_to(self, settings, monkeypatch, tmp_path):
        """Operator, 16 Nov 2026: nothing on dharan.gov.np may change -- no unattended re-grant,
        narrowing or seed key, even with its admin's login on file."""
        import admin_secrets
        import scope_guard
        settings.source_domain, settings.account_id = "dharan.gov.np", 7
        monkeypatch.setattr(admin_secrets, "LOGIN_DIR", str(tmp_path))
        monkeypatch.setenv("DWD_EMAIL_SOURCE", "admin@dharan.gov.np")
        monkeypatch.setenv("DWD_PASSWORD_SOURCE", "gov-pw")
        admin_secrets.save_teardown_login(7, "source", "admin@dharan.gov.np", "gov-pw")
        assert scope_guard._console_login(settings, "source") == {}
        assert scope_guard.can_repair(settings, "source") is False
        # Only a government source: a sandbox source still gets its own login.
        settings.source_domain = "s.sandbox.example"
        monkeypatch.setenv("DWD_EMAIL_SOURCE", "admin@s.sandbox.example")
        assert scope_guard._console_login(settings, "source")["DWD_EMAIL_SOURCE"] == "admin@s.sandbox.example"


class TestAuthorizeIsReadOnlyOnceItHasAnswered:
    """Live, 17 Nov 2026: the dialog still read 'Progress indicator' 2.5 s after Authorize, the tool took it
    for 'Client ID already exists' and refused, though the entry had been written."""

    def test_a_dialog_still_saving_has_not_answered(self):
        assert not dwd_helper._authorize_settled("Add a new client ID\nClient ID\nOverwrite existing client ID\n"
                                                 "OAuth scopes\nCANCEL\nAUTHORIZE\nProgress indicator")

    def test_a_duplicate_or_a_finished_dialog_has(self):
        assert dwd_helper._authorize_settled("Client ID already exists. Check the 'Overwrite existing client ID' box")
        assert dwd_helper._authorize_settled("Add a new client ID\nCANCEL\nAUTHORIZE")

    def test_the_wait_comes_before_the_overwrite_branch(self):
        import inspect
        src = inspect.getsource(dwd_helper.run)
        assert src.index("_settle_authorize(page, dialog)") < src.index("if _dialog_open(dialog):")
