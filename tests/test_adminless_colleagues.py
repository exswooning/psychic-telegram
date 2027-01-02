"""Adminless: a colleague who never signed in is paired by the target's directory, for shares only (15 Dec 2026)."""
from types import SimpleNamespace as NS

import main
from tests.conftest import SRC_USER


def test_colleagues_translate_shares_but_are_never_users(db, settings, monkeypatch):
    src_dom, tgt_dom = SRC_USER.split("@")[1], settings.target_domain
    monkeypatch.setattr(settings, "source_auth", "user", raising=False)
    monkeypatch.setattr(settings, "source_domain", src_dom, raising=False)
    monkeypatch.setattr(main, "list_domain_users",
                        lambda auth, side, dom: [SRC_USER] if side == "source" else
                        [SRC_USER.split("@")[0] + "@" + tgt_dom, "ann@" + tgt_dom])
    main.cmd_init_db(NS(auto_map=True, identities=None, include_missing=False, target_prefix=None),
                     settings, db, None)
    assert [r["source_email"] for r in db.all_identities()] == [SRC_USER]          # only who signed in is a user
    db._identity_cache = None
    assert db.resolve_identity("ann@" + src_dom) == "ann@" + tgt_dom               # a share with Ann lands on her
