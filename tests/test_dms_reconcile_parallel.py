"""record_deliveries checks mailboxes in parallel groups (DMS_RECONCILE_USERS): every user once, blocks summed."""
import threading

import dms_migrate
import split_mail


def test_users_are_split_into_groups_and_blocks_summed(monkeypatch):
    seen, threads = [], set()

    def fake(auth, db, st, progress=None, users=None):
        seen.append(list(users)); threads.add(threading.current_thread().name)
        return {"blocked": len(users), "checked": len(users)}
    monkeypatch.setattr(split_mail, "reconcile_dms", fake)
    monkeypatch.setattr("auth.AuthManager", lambda st: object())
    monkeypatch.setenv("DMS_RECONCILE_USERS", "3")
    users = [f"u{i}@a.test" for i in range(7)]
    assert dms_migrate.record_deliveries(object(), object(), users) == 7
    assert sorted(u for part in seen for u in part) == sorted(users) and len(seen) == 3
    assert len(threads) >= 1


def test_one_group_is_the_old_call(monkeypatch):
    seen = []
    monkeypatch.setattr(split_mail, "reconcile_dms", lambda auth, db, st, progress=None, users=None: seen.append(users) or {"blocked": 0})
    monkeypatch.setattr("auth.AuthManager", lambda st: object())
    monkeypatch.setenv("DMS_RECONCILE_USERS", "1")
    assert dms_migrate.record_deliveries(object(), object(), None) == 0
    assert seen == [None]
