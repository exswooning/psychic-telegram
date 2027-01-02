"""The client's read-only status link (client_link.py, feature list item 6): progress in plain words, opened with no
Bitport account, no address, domain or name on it; only the token's hash is kept, and the link is never in the audit
log or the broadcast."""
import control_plane_db as cpdb
import client_link
from tests.test_control_plane import cp  # noqa: F401 - the fixture
from tests.test_ui_for_ssh_ops import _signed_in, ledger  # noqa: F401 - the fixture

VIEW = {"generatedAt": "2026-12-27T04:30:00Z", "source": "old.example", "target": "new.example",
        "headline": {"state": "on_track", "text": "The migration is under way <now>."},
        "stages": [{"key": "files", "title": "Files and folders", "done": 2, "total": 3, "state": "active", "detail": ""},
                   {"key": "mail", "title": "Email", "done": 3, "total": 3, "state": "done", "detail": "Counted"}],
        "counts": {"files": 1200, "folders": 34, "emails": 5600},
        "accountList": [{"user": "creative", "status": "Migrated", "note": ""}],
        "attention": [{"user": "rohan", "note": "needs a second pass"}], "activity": [{"title": "Catch-up transfer"}]}


def test_a_link_is_kept_only_as_its_hash_and_turns_off():
    token = client_link.create(9501, "boss")
    assert client_link.account_for(token) == 9501 and client_link.account_for("nope") is None
    with cpdb.ro() as c:
        stored = [tuple(r) for r in c.execute("SELECT * FROM client_links WHERE account_id=9501")]
    assert stored and token not in repr(stored)
    assert client_link.revoke(9501) == 1 and client_link.account_for(token) is None
    assert client_link.links(9501) == []


def test_the_link_is_on_the_public_address_when_one_is_set(monkeypatch):
    monkeypatch.delenv("BITPORT_CLIENT_ORIGIN", raising=False)
    monkeypatch.setenv("BITPORT_PUBLIC_ORIGIN", "")                   # l3novo's node.env: empty (fleet nodes read it)
    assert client_link.url("abc") == "/api/v2/client-status/abc"
    monkeypatch.setenv("BITPORT_CLIENT_ORIGIN", "https://box.example.ts.net/")
    assert client_link.url("abc") == "https://box.example.ts.net/api/v2/client-status/abc"


def test_the_page_shows_progress_and_nothing_that_names_anyone():
    html = client_link.page(VIEW)
    assert "Files and folders" in html and "2 of 3" in html and "1,234 files and folders, 5,600 emails" in html
    assert "under way &lt;now&gt;" in html and "<now>" not in html                    # escaped
    for leak in ("old.example", "new.example", "creative", "rohan", "Catch-up transfer"):
        assert leak not in html
    assert "not active" in client_link.page(None)


def test_made_opened_and_turned_off_through_the_api(cp, ledger):  # noqa: F811
    me = _signed_in(cp, "client-link-boss@example.com", superadmin=True)
    r = cp.post("/api/v2/client-link", json={"reason": "status for the client", "account_id": me}).json()
    assert r["ok"] and client_link.PATH in r["url"]
    token = r["url"].rsplit("/", 1)[1]
    with cpdb.ro() as c:
        logged = [tuple(x) for x in c.execute("SELECT * FROM operator_actions_log WHERE action LIKE 'client_link.%'")]
    assert logged and token not in repr(logged)                                        # never in the audit log
    assert [x["created_by"] for x in cp.get(f"/api/v2/client-link?account_id={me}").json()["links"]]
    cp.cookies.clear()                                                                  # the client has no session
    page = cp.get(f"/api/v2/client-status/{token}")
    assert page.status_code == 200 and "Your migration" in page.text and "a@src.example" not in page.text
    assert page.headers["cache-control"] == "no-store" and "noindex" in page.headers["x-robots-tag"]
    assert cp.get("/api/v2/client-status/not-a-link").status_code == 404
    assert cp.post("/api/v2/client-link", json={"reason": "no session", "account_id": me}).status_code in (401, 403)
    cp.post("/api/v2/auth/login", json={"email": "client-link-boss@example.com", "password": "hunter22222"})
    assert cp.post("/api/v2/client-link/revoke", json={"reason": "client has moved", "account_id": me}).json()["ok"]
    cp.cookies.clear()
    assert cp.get(f"/api/v2/client-status/{token}").status_code == 404
