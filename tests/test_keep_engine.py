"""Google Keep: text and checklist notes rebuilt, attachments linked, collaborators named (not re-shared by default),
a rerun copies nothing and a lost reply's copy is adopted."""
from types import SimpleNamespace

import pytest

import keep_engine as K


@pytest.fixture(autouse=True)
def _fast_reads(monkeypatch):
    monkeypatch.setenv("KEEP_READS_PER_MIN", "600000")
    K._READS.clear()
    yield
    K._READS.clear()


def test_keep_reads_are_paced_to_the_projects_minute_quota(monkeypatch):
    """a. -> b. Delta, 12 Dec 2026: 4 users failed on Keep's 90 reads a minute per project, after 9 retries."""
    monkeypatch.setenv("KEEP_READS_PER_MIN", "80")
    monkeypatch.setenv("PROCESS_SHARE", "4")
    K._READS.clear()
    lim = K._read_limiter("source")
    assert abs(lim.rate - 80 / 60 / 4) < 1e-9          # one shard of four takes a quarter of the project's minute
    assert K._read_limiter("source") is lim and K._read_limiter("target") is not lim   # one per side, shared


class Exec:
    def __init__(self, fn): self.fn = fn
    def execute(self): return self.fn()


class FakeKeep:
    def __init__(self, notes=()):
        self.store = {n["name"]: n for n in notes}
        self.created, self.shared = [], []

    def notes(self):
        outer = self

        class Notes:
            def list(self, **k): return Exec(lambda: {"notes": [n for n in outer.store.values() if not n.get("trashed")]})
            def create(self, body):
                def go():
                    name = f"notes/t{len(outer.created) + 1}"
                    outer.created.append(body); outer.store[name] = {"name": name, **body}; return {"name": name}
                return Exec(go)
            def permissions(self):
                class P:
                    def batchCreate(self, parent, body): outer.shared.append((parent, body)); return Exec(lambda: {})
                return P()
        return Notes()

    def media(self):
        class M:
            def download(self, name, mimeType): return Exec(lambda: b"png-bytes")
        return M()


class FakeDrive:
    def __init__(self): self.files_made = []
    def files(self):
        outer = self

        class F:
            def create(self, body, fields=None, media_body=None):
                def go():
                    outer.files_made.append(body); return {"id": f"d{len(outer.files_made)}", "webViewLink": f"https://drive/d{len(outer.files_made)}"}
                return Exec(go)
        return F()


def _run(db, settings, src_notes, tgt_notes=(), share="0", monkeypatch=None):
    if monkeypatch:
        monkeypatch.setenv("MIGRATE_KEEP_SHARING", share)
    src, tgt, drive = FakeKeep(src_notes), FakeKeep(tgt_notes), FakeDrive()
    auth = SimpleNamespace(api=lambda side, api, user: src if side == "source" else tgt, target_drive=lambda u: drive)
    m = K.KeepMigrator(auth, db, settings, "u@src.test", "u@tgt.test")
    return m.run(), tgt, drive


TEXT = {"name": "notes/s1", "title": "Plan", "body": {"text": {"text": "call the vendor"}}}
LIST = {"name": "notes/s2", "title": "Groceries", "body": {"list": {"listItems": [
    {"text": {"text": "rice"}, "checked": True, "childListItems": [{"text": {"text": "basmati"}}]}]}},
        "permissions": [{"role": "OWNER", "email": "u@src.test"}, {"role": "WRITER", "email": "friend@outside.test"}]}
ATT = {"name": "notes/s3", "title": "Receipt", "body": {"text": {"text": "see photo"}},
       "attachments": [{"name": "notes/s3/attachments/a1", "mimeType": ["image/png"]}]}


def test_notes_lists_and_attachments_are_rebuilt_and_collaborators_named_not_shared(db, settings, monkeypatch):
    stats, tgt, drive = _run(db, settings, [TEXT, LIST, ATT, {"name": "notes/s4", "title": "old", "trashed": True}],
                             monkeypatch=monkeypatch)
    assert stats["notes"] == 3 and stats["attachments"] == 1 and stats["failed"] == 0
    groceries = next(b for b in tgt.created if b["title"] == "Groceries")
    item = groceries["body"]["list"]["listItems"][0]
    assert item["checked"] is True and item["childListItems"][0]["text"]["text"] == "basmati"
    assert "friend@outside.test" in groceries["body"]["list"]["listItems"][-1]["text"]["text"] and tgt.shared == []
    receipt = next(b for b in tgt.created if b["title"] == "Receipt")
    assert "https://drive/" in receipt["body"]["text"]["text"] and drive.files_made[0]["name"] == K.FOLDER


def test_a_rerun_copies_nothing_and_a_lost_replys_copy_is_adopted(db, settings, monkeypatch):
    first, tgt, _ = _run(db, settings, [TEXT], monkeypatch=monkeypatch)
    assert first["notes"] == 1
    again, tgt2, _ = _run(db, settings, [TEXT], monkeypatch=monkeypatch)
    assert again["skipped"] == 1 and tgt2.created == []
    stats, tgt3, _ = _run(db, settings, [{**TEXT, "name": "notes/s9"}],
                          tgt_notes=[{"name": "notes/landed", "title": "Plan", "body": {"text": {"text": "call the vendor"}}}],
                          monkeypatch=monkeypatch)
    assert stats["adopted"] == 1 and tgt3.created == []


def test_a_per_minute_read_quota_429_is_retried_not_failed(db, settings, monkeypatch):
    """a. -> b., 7 Dec 2026: 150 users failed Keep on one 429 'Read requests per minute'; the list call had no retry."""
    import httplib2
    import resilience
    from googleapiclient.errors import HttpError
    monkeypatch.setattr(resilience.time, "sleep", lambda s: None)
    src = FakeKeep([TEXT])
    real, calls = src.notes, []

    def notes():
        n = real()
        ok = n.list

        def lst(**k):
            def go():
                calls.append(1)
                if len(calls) == 1:      # the same request, executed again by the retry, succeeds
                    raise HttpError(httplib2.Response({"status": 429}),
                                    b'{"error":{"code":429,"message":"Quota exceeded for quota metric Read requests",'
                                    b'"errors":[{"reason":"rateLimitExceeded"}]}}')
                return ok(**k).execute()
            return Exec(go)
        n.list = lst
        return n
    src.notes = notes
    tgt, drive = FakeKeep(), FakeDrive()
    auth = SimpleNamespace(api=lambda side, api, user: src if side == "source" else tgt, target_drive=lambda u: drive)
    out = K.KeepMigrator(auth, db, settings, "u@src.test", "u@tgt.test").run()
    assert out["notes"] == 1 and len(calls) == 2
