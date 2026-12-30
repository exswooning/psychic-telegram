"""The client's WhatsApp update: status in plain words, what could not be moved with its fix, sent only to the
account's own recipients (operator, 11 Dec 2026)."""
import json
import sqlite3

import client_update
from tests.conftest import SRC_USER, TGT_USER


def _ledger(db):
    db.log_audit(SRC_USER, "pictures", "outsider_access", "LINK_ACCESS",
                 json.dumps({"owner": "sonamgears@gmail.com", "bytes": 223e9, "grantee": TGT_USER}))
    db.log_audit(SRC_USER, "big", "outsider_access", "OWED_STORAGE",
                 json.dumps({"owner": "far@gmail.com", "bytes": 5e9, "grantee": TGT_USER}))
    db.log_audit(SRC_USER, "g1", "outsider_access", "GRANTED", json.dumps({"owner": "x@y.org", "grantee": TGT_USER}))
    return sqlite3.connect(db.path)


def test_the_update_says_what_is_moved_what_is_not_and_how_to_fix_it(db, identity):
    text, summary = client_update.build(_ledger(db), db, ("s.example", "t.example"))
    assert "Migration update: s.example → t.example" in text
    assert "sonamgears@gmail.com: 1 item(s) (223.0 GB) open through a shortcut" in text
    assert "far@gmail.com: 1 item(s) (5.0 GB) not available yet: too big for your Google storage" in text
    assert f"ask far@gmail.com to share them with {TGT_USER}" in text
    assert "shared with the new accounts directly" in text
    assert len(text) <= client_update.MAX_CHARS and "\n" not in summary and "Reply STATUS" in summary


def test_it_goes_only_to_the_accounts_recipients_and_never_shows_the_token(tmp_path, monkeypatch):
    env = tmp_path / "wa.env"
    env.write_text("WHATSAPP_TOKEN=secret-token\nWHATSAPP_PHONE_ID=123\nWHATSAPP_TEMPLATE=migration_update\n")
    (tmp_path / "11.whatsapp").write_text("# client\n+977 980 0000001\n")
    monkeypatch.setattr(client_update, "ENV_FILE", str(env))
    monkeypatch.setattr(client_update, "RECIPIENTS", str(tmp_path) + "/{account}.whatsapp")
    sent = []
    out = client_update.send(11, "summary", "full text", "one line", post=lambda b: sent.append(b) or {"messages": [{"id": "w1"}]})
    assert [b["to"] for b in sent] == ["9779800000001"] and sent[0]["type"] == "template"
    assert sent[0]["template"]["components"][0]["parameters"][0]["text"] == "one line"
    assert "secret-token" not in " ".join(out) and out == ["...0001: sent w1"]
    assert client_update.send(12, "full", "t", "s", post=lambda b: sent.append(b))[0].startswith("no recipients")


def test_only_a_signed_status_request_from_a_registered_number_is_answered(tmp_path, monkeypatch):
    import hashlib
    import hmac
    (tmp_path / "11.whatsapp").write_text("9779800000001\n")
    monkeypatch.setattr(client_update, "RECIPIENTS", str(tmp_path) + "/{account}.whatsapp")
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"from": "9779800000001", "text": {"body": " Status "}},
        {"from": "9779800000002", "text": {"body": "status"}},          # not a recipient of any account
        {"from": "9779800000001", "text": {"body": "hello"}}]}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
    assert client_update.verify_signature(body, sig, "app-secret")
    assert not client_update.verify_signature(body, sig, "other") and not client_update.verify_signature(body, None, "app-secret")
    assert client_update.asked(json.loads(body)) == [(11, "9779800000001")]


def test_many_owners_are_named_up_to_five_and_counted_after(db, identity):
    for i in range(8):
        db.log_audit(SRC_USER, f"i{i}", "outsider_access", "ASK_OWNER",
                     json.dumps({"owner": f"o{i}@gmail.com", "bytes": (i + 1) * 1e9, "grantee": TGT_USER}))
    text, summary = client_update.build(sqlite3.connect(db.path), db, ("s.example", "t.example"))
    assert text.count("only the owner can share them. To fix") == 5 and "o7@gmail.com" in text and "o0@gmail.com" not in text
    assert "3 more owner(s), 3 item(s), 6.0 GB" in text and "8 item(s) need your action" in summary
    assert "0 emails" not in text and "0 emails" not in summary


def test_the_last_update_names_what_stayed_in_the_old_account(db, identity):
    text, _ = client_update.build(_ledger(db), db, ("s.example", "t.example"), approved_at="2026-12-20T00:00:00Z")
    assert "*Left in the old account:*" in text and "• Google Chat: Not migrated" in text and "• Google Photos" in text
