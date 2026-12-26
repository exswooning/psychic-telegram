"""A maintenance action must apply to the migration being worked on.

The account came from the caller's session alone, so a superadmin looking
at somebody else's migration could only ever act on their own. Live, a full
ledger reset aimed at account 7 came back "set the source domain in step 2
first" -- it had silently resolved to the operator's own empty tenant, and
the error said nothing about the account being wrong.
"""
import accounts_auth
import webui


class TestResolveTargetAccount:
    def test_no_request_means_my_own_account(self):
        assert webui.resolve_target_account(7, None) == (7, "")
        assert webui.resolve_target_account(7, "") == (7, "")

    def test_my_own_account_needs_no_privilege(self, monkeypatch):
        monkeypatch.setattr(accounts_auth, "get_account",
                            lambda i: {"is_superadmin": 0})
        assert webui.resolve_target_account(7, 7) == (7, "")
        assert webui.resolve_target_account(7, "7") == (7, "")

    def test_a_superadmin_may_target_another_account(self, monkeypatch):
        monkeypatch.setattr(accounts_auth, "get_account",
                            lambda i: {"is_superadmin": 1})
        assert webui.resolve_target_account(66, 7) == (7, "")

    def test_an_ordinary_tenant_may_not(self, monkeypatch):
        monkeypatch.setattr(accounts_auth, "get_account",
                            lambda i: {"is_superadmin": 0})
        account, err = webui.resolve_target_account(66, 7)
        assert account is None
        assert "another account" in err

    def test_a_signed_out_caller_may_not(self, monkeypatch):
        monkeypatch.setattr(accounts_auth, "get_account", lambda i: None)
        account, err = webui.resolve_target_account(None, 7)
        assert account is None and err

    def test_rubbish_is_refused_rather_than_coerced(self, monkeypatch):
        # int("7; DROP") raises; silently falling back to the caller's own
        # account would run a destructive action on the wrong tenant.
        monkeypatch.setattr(accounts_auth, "get_account",
                            lambda i: {"is_superadmin": 1})
        account, err = webui.resolve_target_account(66, "seven")
        assert account is None
        assert "not an account id" in err


class TestTheResetItselfStaysAccountScoped:
    def test_the_argv_builder_reads_the_named_account(self, monkeypatch):
        """It already took an account_id; nothing passed it a real one."""
        import config
        seen = {}

        class _S:
            def __init__(self, account_id=None):
                seen["account_id"] = account_id
                self.source_domain = "src.example.com"
                self.db_path = "/tmp/x.db"

        monkeypatch.setattr(config, "Settings", _S)
        argv, env, err = webui.reset_drive_ledger_argv(
            {"confirm_domain": "src.example.com",
             "services": "drive,gmail"}, 7)
        assert err == ""
        assert seen["account_id"] == 7
        assert "--services" in argv
        assert argv[argv.index("--services") + 1] == "drive,gmail"

    def test_every_service_can_be_reset_not_just_drive(self, monkeypatch):
        import config

        class _S:
            def __init__(self, account_id=None):
                self.source_domain = "src.example.com"
                self.db_path = "/tmp/x.db"

        monkeypatch.setattr(config, "Settings", _S)
        argv, _env, err = webui.reset_drive_ledger_argv(
            {"confirm_domain": "src.example.com",
             "services": ["drive", "gmail", "calendar", "chat", "contacts",
                          "tasks"]}, 7)
        assert err == ""
        assert argv[argv.index("--services") + 1] == \
            "drive,gmail,calendar,chat,contacts,tasks"


class TestResettingOnlyTheUsersUnderTest:
    """A perf test re-runs a few users; emptying the whole tenant between
    settings is hours, these users alone is minutes."""

    def test_both_resets_pass_the_users_on(self, monkeypatch):
        import config
        import domain_guard

        class _S:
            def __init__(self, account_id=None):
                self.source_domain = "src.example.com"
                self.target_domain = "tgt.example.com"
                self.target_admin = "admin@tgt.example.com"
                self.target_sa_key = "k.json"
                self.source_sa_key = "s.json"      # passed on since 8a9a072
                self.source_admin = "admin@src.example.com"
                self.db_path = "/tmp/x.db"

        monkeypatch.setattr(config, "Settings", _S)
        monkeypatch.setattr(domain_guard, "refuse_reason", lambda *a, **k: "")
        monkeypatch.setenv("SOURCE_DOMAIN", "ambient-src.example.com")
        monkeypatch.setenv("TARGET_DOMAIN", "ambient-tgt.example.com")
        monkeypatch.delenv("SOURCE_ADMIN", raising=False)
        monkeypatch.delenv("SOURCE_SA_KEY", raising=False)
        argv, env, err = webui.reset_target_argv(
            {"confirm_domain": "tgt.example.com", "services": ["gmail"],
             "users": "a@src.example.com, b@src.example.com"}, 3)
        assert err == "" and argv[-4:] == ["--user", "a@src.example.com", "--user", "b@src.example.com"]
        assert argv[2:7] == ["--confirm-domain", "tgt.example.com", "--yes", "--services", "gmail"]
        assert env["SOURCE_DOMAIN"] == "src.example.com"
        assert env["TARGET_DOMAIN"] == "tgt.example.com"
        assert env["MIGRATION_DB"] == "/tmp/x.db"
        # The account's own source key and admin (the task cleanup reads the source, 8a9a072), never the shell's.
        assert (env["SOURCE_ADMIN"], env["SOURCE_SA_KEY"]) == ("admin@src.example.com", "s.json")
        argv, _, err = webui.reset_drive_ledger_argv(
            {"confirm_domain": "src.example.com", "users": ["a@src.example.com"]}, 3)
        assert err == "" and argv[-2:] == ["--user", "a@src.example.com"]

    def test_no_users_still_means_everyone(self):
        assert webui._user_args({}) == [] and webui._user_args({"users": " , "}) == []
