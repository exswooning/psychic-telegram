"""Lesson 69 and lesson 8 in the start checks: a run into people another account already fills is refused (or allowed
when meant), and the DMS login judged is the account's own file when it has one."""
from types import SimpleNamespace

import start_checks as sc
from db import MigrationDB


def _ledger(tmp_path, name, targets):
    d = MigrationDB(str(tmp_path / f"{name}.db"))
    for i, t in enumerate(targets):
        d.conn.execute("INSERT INTO identity_map (source_email, target_email, entity_type) VALUES (?,?,'user')",
                       (f"s{i}@{name}.com", t))
    d.conn.commit()
    d.close()
    return str(tmp_path / f"{name}.db")


def test_a_run_into_people_another_account_fills_is_refused_and_named(tmp_path, monkeypatch):
    monkeypatch.delenv("BITPORT_ALLOW_SHARED_TARGET", raising=False)
    paths = {5: _ledger(tmp_path, "five", ["t03@b.com", "t04@b.com", "p1@b.com"]),
             12: _ledger(tmp_path, "twelve", ["t03@b.com", "t04@b.com"]),
             7: _ledger(tmp_path, "seven", ["t03@other.com"])}
    st = SimpleNamespace(account_id=12, target_domain="b.com")
    row = sc.check_shared_target(st, accounts=[5, 7, 12], ledger_of=paths.get)
    assert row["ok"] is False and "account 5: t03@b.com, t04@b.com" in row["detail"]
    monkeypatch.setenv("BITPORT_ALLOW_SHARED_TARGET", "1")
    assert sc.check_shared_target(st, accounts=[5, 7, 12], ledger_of=paths.get)["ok"] is True


def test_no_overlap_passes(tmp_path):
    paths = {1: _ledger(tmp_path, "one", ["a@b.com"]), 2: _ledger(tmp_path, "two", ["z@b.com"])}
    assert sc.check_shared_target(SimpleNamespace(account_id=1, target_domain="b.com"),
                                  accounts=[1, 2], ledger_of=paths.get)["ok"] is True


def test_the_dms_login_judged_is_the_accounts_own_file(tmp_path, monkeypatch):
    shared = tmp_path / "dwd.env"
    shared.write_text("DWD_EMAIL=admin@other-pair.com\nDWD_PASSWORD_TARGET=x\n")      # another pair's file
    own = tmp_path / "accounts"
    own.mkdir()
    (own / "11.env").write_text("DWD_EMAIL=info@b.com\nDWD_PASSWORD_TARGET=y\n")
    monkeypatch.setattr(sc, "DWD_ENV", str(shared))
    monkeypatch.setenv("BITPORT_ACCOUNT_LOGINS", str(own))
    assert sc.check_dms_login("a.com", "b.com", account_id=11)["ok"] is True
    assert sc.check_dms_login("a.com", "b.com", account_id=5)["ok"] is False          # no own file: the shared one
