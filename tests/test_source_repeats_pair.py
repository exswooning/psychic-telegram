"""The source holds one Message-ID twice and the target holds two copies: the check pairs them copy for copy
instead of reading 'absent or ambiguous' (designzgenius, 15 Dec 2026)."""
import base64
from types import SimpleNamespace

import split_mail
from gmail_engine import GmailMigrator

enc = lambda b: base64.urlsafe_b64encode(b).decode()  # noqa: E731
A = b"Message-ID: <x@y>\r\nSubject: Invoice\r\nX-A: 1\r\n\r\nbody one\r\n"
B = b"Message-ID: <x@y>\r\nSubject: Invoice\r\nX-A: 1\r\n\r\nbody two\r\n"


def _gm(src_msgs):
    def get(userId, id, format):  # noqa: A002
        return SimpleNamespace(execute=lambda: {"raw": enc(src_msgs[id])})
    msgs = SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"messages": [{"id": i} for i in src_msgs]}),
                           get=get)
    return SimpleNamespace(src=SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: msgs)),
                           _retry=lambda f, **k: f(), _message_id_header=GmailMigrator._message_id_header)


def test_pairs_each_source_copy_with_its_equal():
    gm = _gm({"s1": A, "s2": B})
    reads = {"t1": {"raw": enc(B)}, "t2": {"raw": enc(A)}}
    assert split_mail.pair_source_repeats(gm, "s1", enc(A), reads) == "t2"
    assert split_mail.pair_source_repeats(gm, "s2", enc(B), reads) == "t1"


def test_counts_differ_stays_ambiguous():
    gm = _gm({"s1": A})
    assert split_mail.pair_source_repeats(gm, "s1", enc(A), {"t1": {"raw": enc(B)}, "t2": {"raw": enc(A)}}) is None
