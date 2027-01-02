"""bitport-api waited on open /ws handlers until systemd killed it after 90 s, on every restart (l3novo, 7 Dec 2026)."""
import pytest

api = pytest.importorskip("api_server")


def test_uvicorn_is_given_a_short_graceful_shutdown(monkeypatch):
    import uvicorn
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    api.main([])
    assert 0 < seen["timeout_graceful_shutdown"] <= 10
