"""Vault mail into the target: a government source refused, a matter only with the domain typed out, every message
imported once (adopted when already there), each owned by exactly one Vault account."""
import mailbox
import os
import tempfile

import pytest

import vault_import as V

MSG = b"From: x@ext.test\r\nTo: gone@src.test\r\nMessage-ID: <m1@src.test>\r\nSubject: hi\r\nDate: Mon, 1 Jan 2024 00:00:00 +0000\r\n\r\nbody\r\n"


def _mbox_bytes(*raws):
    fd, path = tempfile.mkstemp(suffix=".mbox")
    os.close(fd)
    box = mailbox.mbox(path)
    for r in raws:
        box.add(mailbox.mboxMessage(r))
    box.flush(); box.close()
    data = open(path, "rb").read()
    os.unlink(path)
    return data


def test_a_government_source_is_refused_and_any_other_needs_the_domain_typed(monkeypatch):
    import domain_guard
    monkeypatch.setattr(domain_guard, "is_government", lambda d: d.endswith(".gov.np"))
    assert "government" in V.refuse("dharan.gov.np", "dharan.gov.np")
    assert "--confirm-matter" in V.refuse("src.test", None)
    assert V.refuse("src.test", "SRC.test") is None


class Ex:
    def __init__(self, v): self.v = v
    def execute(self): return self.v


class FakeGmail:
    def __init__(self, existing=()):
        self.existing, self.imported = set(existing), []

    def users(self):
        outer = self

        class U:
            def messages(self):
                class M:
                    def list(self, userId, q, **k):
                        return Ex({"messages": [{"id": "t-old"}]} if q.split(":", 1)[1] in outer.existing else {})
                    def import_(self, userId, internalDateSource, body):
                        outer.imported.append(body); return Ex({"id": f"t{len(outer.imported)}"})
                return M()
            def labels(self):
                class L:
                    def list(self, userId): return Ex({"labels": []})
                    def create(self, userId, body): return Ex({"id": "L1"})
                return L()
        return U()


def test_each_message_is_imported_once_with_the_vault_label(db):
    g = FakeGmail()
    raws = list(V.iter_messages(_mbox_bytes(MSG)))
    s = V.import_messages(lambda u: g, db, raws, {"gone@src.test": "gone@tgt.test"}, ["gone@src.test"])
    assert s["imported"] == 1 and g.imported[0]["labelIds"] == ["L1"]
    again = V.import_messages(lambda u: g, db, raws, {"gone@src.test": "gone@tgt.test"}, ["gone@src.test"])
    assert again["already"] == 1 and len(g.imported) == 1


def test_a_message_the_target_already_holds_is_adopted(db):
    g = FakeGmail(existing={"m1@src.test"})
    s = V.import_messages(lambda u: g, db, list(V.iter_messages(_mbox_bytes(MSG))),
                          {"gone@src.test": "gone@tgt.test"}, ["gone@src.test"])
    assert s["adopted"] == 1 and g.imported == []


def test_an_export_that_fails_says_so():
    class Vault:
        def matters(self):
            class Mat:
                def create(self, body): return Ex({"matterId": "M"})
                def exports(self):
                    class E:
                        def create(self, matterId, body): return Ex({"id": "E"})
                        def get(self, matterId, exportId): return Ex({"status": "FAILED", "stats": {"x": 1}})
                    return E()
            return Mat()
    with pytest.raises(RuntimeError, match="failed"):
        V.export_mail(Vault(), ["a@src.test"], "n", sleep=lambda s: None)
