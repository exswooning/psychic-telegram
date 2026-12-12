"""Sites (Drive makes an empty one) and Keep notes for the campaign cohort: made once, a refusal is a note."""
from types import SimpleNamespace

import fixtures as F


class Ex:
    def __init__(self, v): self.v = v
    def execute(self): return self.v


class Drive:
    def __init__(self): self.files_made = []
    def files(self):
        outer = self
        class Files:
            def list(self, q, **k):
                name = q.split("name='")[1].split("'")[0]
                return Ex({"files": [{"id": "x"}] if any(b["name"] == name for b in outer.files_made) else []})
            def create(self, body, **k):
                outer.files_made.append(body); return Ex({"id": f"f{len(outer.files_made)}"})
        return Files()


def _ctx(drive, **kw):
    return F.Ctx(seed=SimpleNamespace(_http=lambda t: None), settings=SimpleNamespace(source_sa_key="k.json"),
                 user="c03@a.test", peers=[], external="x@ext.test", drive=drive, gmail=None, cal=None,
                 retry=lambda f: f, items={"root": "R"}, **kw)


def test_sites_are_made_once_in_the_seed_root():
    d = Drive()
    assert F.hand_work_sites(_ctx(d))["made"] == 2
    assert {b["mimeType"] for b in d.files_made} == {F.SITE} and all(b["parents"] == ["R"] for b in d.files_made)
    assert F.hand_work_sites(_ctx(d))["made"] == 0                # again: nothing doubled


def test_keep_notes_are_made_once_and_an_ungranted_scope_is_a_note(monkeypatch):
    made = []

    class Keep:
        def notes(self):
            return SimpleNamespace(list=lambda **k: Ex({"notes": [{"title": t} for t in made]}),
                                   create=lambda body: made.append(body["title"]) or Ex({"name": "notes/1"}))
    import googleapiclient.discovery as disc
    from google.oauth2 import service_account
    monkeypatch.setattr(service_account.Credentials, "from_service_account_file",
                        classmethod(lambda cls, k, scopes: SimpleNamespace(with_subject=lambda u: object())))
    monkeypatch.setattr("google_auth_httplib2.AuthorizedHttp", lambda c, http=None: None)
    monkeypatch.setattr(disc, "build", lambda *a, **k: Keep())
    assert F.keep_notes(_ctx(Drive()))["made"] == 3
    assert F.keep_notes(_ctx(Drive()))["made"] == 0
    monkeypatch.setattr(disc, "build", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("unauthorized_client")))
    r = F.keep_notes(_ctx(Drive()))
    assert r["made"] == 0 and "grant" in r["notes"][0]


def test_a_drive_the_daily_cap_refused_is_owed_and_the_user_goes_on():
    """29 Nov 2026: with a.'s daily byte cap spent, every user failed whole at its first Drive copy, mail included."""
    import pytest
    import seed_sandbox as S

    def capped():
        raise RuntimeError('exhausted 9 retries on HTTP 403 (userRateLimitExceeded): "User rate limit exceeded."')
    S._cap_seen_at = 0.0
    m, owed = S._drive_or_owed(capped, "p100@a.test")
    assert owed and m["owed"] == "daily cap"
    asked = []
    m, owed = S._drive_or_owed(lambda: asked.append(1) or {"total_files": 3}, "p101@a.test")
    assert owed and not asked, "within the hour the next user's Drive is owed without spending the retry ladder"
    S._cap_seen_at = 0.0
    assert S._drive_or_owed(lambda: {"total_files": 3}, "p100@a.test") == ({"total_files": 3}, False)
    with pytest.raises(RuntimeError, match="other"):
        S._drive_or_owed(lambda: (_ for _ in ()).throw(RuntimeError("other")), "p100@a.test")
