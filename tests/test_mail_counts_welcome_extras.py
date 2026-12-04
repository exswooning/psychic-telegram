"""2 Dec 2026, a. -> b.: p119 and p177 read +2 on the target after the DMS (b. delivers its own two Google welcome messages to a new
account, and the DMS brings the source's two across), and the count completion called both 'blocked' -> dms_pipeline exit 2.
Only an excess that is exactly that welcome mail is explained; any other extra, or a shortfall, still blocks."""
import mail_completion
from db import MigrationDB


class Gmail:
    def __init__(self, total, welcome):
        self.total, self.welcome, self._q = total, welcome, None

    def users(self): return self
    def getProfile(self, userId): self._k = "p"; return self
    def messages(self): return self
    def list(self, userId, q, maxResults, pageToken=None): self._k, self._q = "l", q; return self

    def execute(self):
        if self._k == "p":
            return {"messagesTotal": self.total}
        return {"messages": [{"id": str(i)} for i in range(self.welcome)]}


class Auth:
    def __init__(self, src, tgt): self.s, self.t = src, tgt
    def source_gmail(self, u): return self.s[u]
    def target_gmail(self, u): return self.t[u]


def _run(tmp_path, src, tgt):
    import uuid
    db = MigrationDB(str(tmp_path / f"{uuid.uuid4().hex}.db"))
    st = type("S", (), {"source_domain": "a.test", "target_domain": "b.test"})()
    for u in src:
        db.conn.execute("INSERT INTO identity_map(source_email, target_email, entity_type, status) VALUES (?,?,?,?)",
                        (u, u.replace("@a.", "@b."), "user", "DONE"))
    db.conn.commit()
    return mail_completion.compare_mail_counts(Auth(src, {u.replace("@a.", "@b."): g for u, g in tgt.items()}), db, st,
                                               progress=lambda m: None)


def test_two_extra_that_are_the_welcome_mail_are_explained(tmp_path):
    out = _run(tmp_path, {"p@a.test": Gmail(357, 2)}, {"p@a.test": Gmail(359, 4)})
    assert out["blocked"] == 0 and out["users"][0]["verdict"] == "TARGET_HAS_EXTRAS_WELCOME"


def test_an_extra_that_is_not_welcome_mail_still_blocks(tmp_path):
    out = _run(tmp_path, {"p@a.test": Gmail(357, 2)}, {"p@a.test": Gmail(360, 4)})     # +3, welcome explains only 2
    assert out["blocked"] == 1 and out["users"][0]["verdict"] == "TARGET_HAS_EXTRAS"


def test_a_shortfall_still_blocks_and_equal_counts_pass(tmp_path):
    assert _run(tmp_path, {"p@a.test": Gmail(10, 2)}, {"p@a.test": Gmail(9, 2)})["blocked"] == 1
    assert _run(tmp_path, {"q@a.test": Gmail(10, 2)}, {"q@a.test": Gmail(10, 2)})["blocked"] == 0
