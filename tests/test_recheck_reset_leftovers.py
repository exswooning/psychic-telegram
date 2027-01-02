"""dharan, 26-27 Nov 2026: 923 messages held as "different content" were Bitport's own October copies plus the trace
headers Gmail adds on insert. Compared again with today's comparison they are adopted -- read-only on both mailboxes;
a copy in Trash or a real difference stays for a person."""
import base64

import repair
from config import GMAIL_RECOVERY_DIFFERENT
from tests.conftest import SRC_USER, TGT_USER

SRC = (b"From: a@x.test\r\nTo: b@x.test\r\nSubject: s\r\nDate: Mon, 1 Jan 2024 00:00:00 +0000\r\n"
       b"Message-ID: <{n}@x.test>\r\nContent-Type: text/plain\r\n\r\nbody {n}\r\n")
TRACE = b"Delivered-To: b@t.test\r\nReceived: by gmailapi.google.com with HTTPREST\r\nX-Received: by 2002\r\n"


class Ex:
    def __init__(self, v): self.v = v
    def execute(self): return self.v


class Box:
    def __init__(self, msgs): self.msgs = msgs      # id -> (raw bytes, labels)

    def users(self):
        box = self

        class M:
            def get(self, userId, id, format):
                raw, labels = box.msgs[id]
                return Ex({"raw": base64.urlsafe_b64encode(raw).decode(), "labelIds": labels})

            def list(self, userId, q, **k):
                mid = q.split(":", 1)[1]
                return Ex({"messages": [{"id": i} for i, (raw, _) in box.msgs.items() if f"<{mid}>".encode() in raw]})

        class U:
            def messages(self): return M()
        return U()


def test_equivalent_copies_are_adopted_trash_and_real_differences_are_left(db, identity):
    s = {f"s{n}": (SRC.replace(b"{n}", str(n).encode()), []) for n in (1, 2, 3)}
    t = {"t1": (TRACE + s["s1"][0], ["INBOX"]),                                    # Gmail's trace headers only
         "t2": (TRACE + s["s2"][0], ["TRASH"]),                                    # in Trash: a person decides
         "t3": (s["s3"][0].replace(b"body 3", b"edited"), ["INBOX"])}              # a real difference
    for sid in s:
        db.log_audit(SRC_USER, sid, "message", "FAILED", GMAIL_RECOVERY_DIFFERENT)
    auth = type("A", (), {"source_gmail": lambda self, u: Box(s), "target_gmail": lambda self, u: Box(t)})()
    assert repair.recheck_reset_leftovers(auth, db, None)["candidates"] == 3       # survey only: nothing written
    got = repair.recheck_reset_leftovers(auth, db, None, apply=True)
    assert (got["adopted"], got["left"], got["errors"]) == (1, 2, [])
    assert db.get_target_id(SRC_USER, "s1", "message") == "t1"
    assert db.get_audit(SRC_USER, "s1", "message")["status"] == "SUCCESS"
    assert db.get_audit(SRC_USER, "s2", "message")["status"] == "FAILED"
