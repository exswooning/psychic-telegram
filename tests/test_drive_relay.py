"""drive_relay: another host streams Drive bytes past Google's daily copy limit (uploads are not counted; a. -> b., 6 Dec
2026). The box keeps the ledger; the relay answers with the new file's id. Its errors keep Google's own words."""
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

import drive_relay as R
from resilience import PermanentAPIError
from tests.conftest import SRC_USER, TGT_USER

TOKEN = "t" * 32


class FakeRelay:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def stream(self, item, body, source_user, target_user):
        self.calls.append((item, body, source_user, target_user))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def served(tmp_path, monkeypatch):
    def start(answer):
        relay = FakeRelay(answer)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), R._handler(relay, TOKEN))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        tok = tmp_path / "relay.token"
        tok.write_text(TOKEN)
        monkeypatch.setenv("DRIVE_RELAY_URL", f"http://127.0.0.1:{srv.server_address[1]}")
        monkeypatch.setenv("DRIVE_RELAY_TOKEN_FILE", str(tok))
        started.append(srv)
        return relay
    started = []
    yield start
    for s in started:
        s.shutdown()


ITEM = {"id": "f1", "name": "big.mp4", "mimeType": "video/mp4", "size": "10", "md5Checksum": "m"}
BODY = {"name": "big.mp4", "parents": ["p1"]}


def test_no_relay_configured_means_the_local_stream(monkeypatch):
    monkeypatch.delenv("DRIVE_RELAY_URL", raising=False)
    assert R.client() is None


def test_a_file_goes_through_and_its_new_id_comes_back(served):
    relay = served({"id": "t1", "md5Checksum": "m", "modifiedTime": "2020-01-01T00:00:00Z"})
    out = R.client()(ITEM, BODY, "u@a", "u@b")
    assert out["id"] == "t1" and relay.calls[0][2:] == ("u@a", "u@b") and relay.calls[0][1]["parents"] == ["p1"]


def test_googles_refusal_keeps_its_words_and_its_kind(served):
    served(PermanentAPIError("HTTP 400 badRequest"))
    with pytest.raises(PermanentAPIError, match="badRequest"):
        R.client()(ITEM, BODY, "u@a", "u@b")
    served(RuntimeError("exhausted retries: 403 userRateLimitExceeded"))
    with pytest.raises(RuntimeError, match="userRateLimitExceeded"):
        R.client()(ITEM, BODY, "u@a", "u@b")


def test_a_wrong_token_is_refused_and_nothing_moves(served, tmp_path, monkeypatch):
    relay = served({"id": "t1"})
    bad = tmp_path / "bad.token"
    bad.write_text("x" * 32)
    monkeypatch.setenv("DRIVE_RELAY_TOKEN_FILE", str(bad))
    with pytest.raises(PermanentAPIError, match="unauthorised"):
        R.client()(ITEM, BODY, "u@a", "u@b")
    assert relay.calls == []


def test_the_relay_will_not_start_without_a_real_token(tmp_path, capsys):
    short = tmp_path / "short"
    short.write_text("abc")
    assert R.main(["serve", "--source-key", "s", "--target-key", "t", "--token-file", str(short)]) == 2


def test_the_engine_streams_a_binary_through_the_relay_and_records_it(migrator, auth, db, settings, monkeypatch):
    import drive_relay
    sent = []

    def fake_client():
        def send(item, body, su, tu):
            tgt = auth.target_drive(TGT_USER)
            sent.append((item["id"], su, tu))
            created = tgt.files().create(body=body, media_body=None).execute()
            return {"id": created["id"], "md5Checksum": item.get("md5Checksum"), "modifiedTime": item.get("modifiedTime")}
        return send
    monkeypatch.setattr(drive_relay, "client", fake_client)
    settings.transfer_mode = "download_upload"
    fid = auth.source_drive(SRC_USER).add_binary("big.mp4", data=b"0123456789", mime="video/mp4")
    migrator.run()
    assert sent and sent[0] == (fid, SRC_USER, TGT_USER)
    assert db.get_target_id(SRC_USER, fid, "file")
