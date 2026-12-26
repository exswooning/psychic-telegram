"""A date window for mail and calendar, saved in the ledger and applied the same way by the engine, the tally and
the verifier -- so what it leaves out is excluded by choice, never read as missing. Unset, nothing changes."""
import datetime as dt
import sqlite3

import scope_filter as SF


def test_unset_changes_nothing():
    c = sqlite3.connect(":memory:")
    assert SF.save_from_env(c, environ={}) is None and SF.load(c) == {"since": None, "until": None}
    assert SF.gmail_query("newer_than:2d", SF.load(c)) == "newer_than:2d" and SF.calendar_kwargs(SF.load(c)) == {}
    assert SF.describe(SF.load(c)) is None


def test_a_window_is_saved_and_every_reader_gets_the_same_terms():
    c = sqlite3.connect(":memory:")
    w = SF.save_from_env(c, environ={"MIGRATE_SINCE": "2022-01-01", "MIGRATE_UNTIL": "2026-06-30"})
    assert w == {"since": dt.date(2022, 1, 1), "until": dt.date(2026, 6, 30)} and SF.load(c) == w
    assert SF.gmail_query("", w) == "after:2022/01/01 before:2026/06/30"
    assert SF.gmail_query("-from:x", w) == "-from:x after:2022/01/01 before:2026/06/30"
    assert SF.calendar_kwargs(w) == {"timeMin": "2022-01-01T00:00:00Z", "timeMax": "2026-06-30T00:00:00Z"}
    assert "Drive in full" in SF.describe(w)
    SF.save_from_env(c, environ={"MIGRATE_UNTIL": ""})      # an empty value clears that bound only
    assert SF.load(c) == {"since": dt.date(2022, 1, 1), "until": None}


def test_the_tally_counts_mail_inside_the_window_only():
    import tally
    seen = {}

    class G:
        def users(self):
            class U:
                def messages(self):
                    class M:
                        def list(self, **kw):
                            seen.update(kw)
                            class E:
                                def execute(self): return {"messages": [{"id": "1"}]}
                            return E()
                    return M()
            return U()
    assert tally.count_mail(G(), window={"since": dt.date(2022, 1, 1), "until": None}) == 1
    assert "after:2022/01/01" in seen["q"] and "mail-noreply@google.com" in seen["q"]
