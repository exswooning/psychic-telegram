"""A target mailbox already holding mail this ledger did not put there: look before each insert (15 Dec 2026, 384 duplicates)."""
from types import SimpleNamespace as NS

import gmail_engine
from tests.conftest import SRC_USER, TGT_USER


def _with_target_total(m, total):
    m.tgt = NS(users=lambda: NS(getProfile=lambda userId: NS(execute=lambda: {"messagesTotal": total})))
    if hasattr(m, "_unknown_target_mail"):
        del m._unknown_target_mail
    return m


def test_unknown_target_mail_turns_on_the_lookup(auth, db, settings, identity):
    m = gmail_engine.GmailMigrator(auth, db, settings, SRC_USER, TGT_USER)
    assert _with_target_total(m, 3)._target_holds_unknown_mail() is False      # Google's welcome mail only
    assert _with_target_total(m, 400)._target_holds_unknown_mail() is True     # an earlier import's copies
    for i in range(400):
        db.record_mapping(SRC_USER, f"s{i}", f"t{i}", "message")
    assert _with_target_total(m, 402)._target_holds_unknown_mail() is False    # all of it is this ledger's own
