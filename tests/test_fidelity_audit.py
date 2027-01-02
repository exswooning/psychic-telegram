"""Plan item 4: every mapped file compared, by the engine's own rules (fidelity_audit.compare)."""
import threading
import time
from types import SimpleNamespace

import fidelity_audit as F

S, T = "s.x", "t.x"
resolve = {"bob@s.x": "bob@t.x"}.get


def _c(sp, tp, sm=None, tm=None, copied="2026-11-09T05:00:00Z"):
    sm = {"modifiedTime": "2024-01-01T00:00:00.000Z", **(sm or {})}
    tm = {"modifiedTime": "2024-01-01T00:00:00.000Z", **(tm or {})}
    return F.compare(sm, tm, sp, tp, resolve, S, T, copied)


def test_matching_grants_mapped_by_the_engines_rules_are_clean():
    sp = [{"type": "user", "role": "owner", "emailAddress": "me@s.x"},
          {"type": "user", "role": "writer", "emailAddress": "bob@s.x"},
          {"type": "user", "role": "reader", "emailAddress": "friend@gmail.com"},
          {"type": "domain", "role": "reader", "domain": "s.x", "allowFileDiscovery": True},
          {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
          {"type": "user", "role": "organizer", "emailAddress": "admin@s.x"},
          {"type": "user", "role": "reader", "emailAddress": "inh@s.x", "permissionDetails": [{"inherited": True}]}]
    tp = [{"type": "user", "role": "writer", "emailAddress": "bob@t.x"},
          {"type": "user", "role": "reader", "emailAddress": "friend@gmail.com"},
          {"type": "domain", "role": "reader", "domain": "t.x", "allowFileDiscovery": True},
          {"type": "anyone", "role": "reader", "allowFileDiscovery": False}]
    assert _c(sp, tp) == []


def test_a_missing_grant_a_changed_role_and_link_discovery_are_named():
    sp = [{"type": "user", "role": "writer", "emailAddress": "bob@s.x"},
          {"type": "user", "role": "commenter", "emailAddress": "friend@gmail.com"},
          {"type": "anyone", "role": "reader", "allowFileDiscovery": True}]
    tp = [{"type": "user", "role": "reader", "emailAddress": "friend@gmail.com"},
          {"type": "anyone", "role": "reader", "allowFileDiscovery": False}]
    kinds = {k for k, _ in _c(sp, tp)}
    assert kinds == {"grant.missing", "grant.role", "grant.discovery"}


def test_modified_time_and_settings_but_not_a_source_edited_after_the_copy():
    assert _c([], [], tm={"modifiedTime": "2026-11-09T06:00:00.000Z"}) == [("mtime", "2024-01-01T00:00:00 -> 2026-11-09T06:00:00")]
    edited_later = _c([], [], sm={"modifiedTime": "2026-11-09T07:00:00.000Z"}, tm={"modifiedTime": "2026-11-09T06:00:00.000Z"})
    assert edited_later == []
    assert _c([], [], sm={"writersCanShare": False}, tm={"writersCanShare": True}) == [("setting.writersCanShare", "False -> True")]


def test_each_thread_asks_for_its_own_clients(db, settings):
    """16 threads sharing one httplib2-backed client aborted the process (9 Nov 2026). The sign-in keeps one a thread."""
    class Client:
        def __init__(self, _user):
            self.by = threading.get_ident()

        def __getattr__(self, _):
            return lambda **_: self

        def execute(self):
            assert threading.get_ident() == self.by
            time.sleep(0.001)
            return {}
    for n in range(40):
        db.record_mapping("me@s.x", f"s{n}", f"t{n}", "file")
    auth = SimpleNamespace(source_drive=Client, target_drive=Client)
    assert F.audit_user(auth, db, settings, "me@s.x", "me@t.x", say=lambda *_: None) == {"files": 40, "byKind": {}}


def test_a_source_domain_group_is_expected_on_the_target_domain():
    """c02, 10 Dec 2026: the map holds users, not groups; all-staff@a read as missing beside all-staff@b."""
    import fidelity_audit
    p = {"type": "group", "role": "reader", "emailAddress": "all-staff@a.example"}
    assert fidelity_audit.expected_key(p, lambda k: None, "a.example", "b.example") == "all-staff@b.example"
    outside = {"type": "user", "role": "reader", "emailAddress": "x@elsewhere.org"}
    assert fidelity_audit.expected_key(outside, lambda k: None, "a.example", "b.example") == "x@elsewhere.org"
