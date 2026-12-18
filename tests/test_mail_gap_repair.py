"""compare_mail_counts, when a mailbox is short for a reason the welcome mail and repeated Message-IDs do not explain (p043 and p098 on
a. -> b., 5 Dec 2026): it reads the target by Message-ID, NAMES the messages really lost, and copies a handful -- never bulk mail."""
from types import SimpleNamespace

import mail_completion
import repair
from db import MigrationDB


class Box:
    """A mailbox: ids -> Message-ID; welcome ids are Google's own."""
    def __init__(self, mids, welcome=0):
        self.msgs = {f"m{i}": mid for i, mid in enumerate(mids)}
        for i in range(welcome):
            self.msgs[f"w{i}"] = f"<welcome{i}@google>"
        self.welcome = {f"w{i}" for i in range(welcome)}
        self._k = None

    def users(self): return self
    def getProfile(self, userId): self._k = "p"; return self
    def messages(self): return self
    def list(self, userId, q, maxResults, pageToken=None): self._k, self._q = "l", q; return self
    def get(self, userId, id, format, metadataHeaders): self._k, self._id = "g", id; return self

    def execute(self):
        if self._k == "p":
            return {"messagesTotal": len(self.msgs)}
        if self._k == "g":
            return {"payload": {"headers": [{"name": "Message-ID", "value": self.msgs[self._id]}]}}
        if self._q:                                     # the welcome-mail query
            return {"messages": [{"id": i} for i in self.welcome]}
        return {"messages": [{"id": i} for i in self.msgs]}


class Auth:
    def __init__(self, src, tgt): self.s, self.t = src, tgt
    def source_gmail(self, u): return self.s
    def target_gmail(self, u): return self.t


def _db(tmp_path):
    d = MigrationDB(str(tmp_path / "l.db"))
    d.conn.execute("INSERT INTO identity_map(source_email, target_email, entity_type, status) VALUES ('p@a.test','p@b.test','user','DONE')")
    d.conn.commit()
    return d


SETTINGS = SimpleNamespace(source_domain="a.test", target_domain="b.test", dry_run=False, source_read_only=False)


def _run(tmp_path, src, tgt, repair_max=0, monkeypatch=None, copier=None):
    calls = []

    def fake_repair(auth, db, settings, report, apply=False, lost_by_dms=False):
        assert lost_by_dms                                          # named lost after the DMS: owed mail may be copied
        calls.append((report, settings.source_read_only))
        (copier or (lambda ids: None))([i["id"] for i in report["users"]["p@a.test"]["gmail"]["notCopied"]])
        return {"candidates": len(calls), "attempted": 1, "mapped": len(report["users"]["p@a.test"]["gmail"]["notCopied"]), "errors": []}
    monkeypatch.setattr(repair, "repair_verified_missing_mail", fake_repair)
    out = mail_completion.compare_mail_counts(Auth(src, tgt), _db(tmp_path), SETTINGS, progress=lambda m: None, repair_max=repair_max)
    return out["users"][0], out, calls


def test_the_lost_messages_are_named_by_message_id(tmp_path, monkeypatch):
    src = Box(["<a>", "<b>", "<c>", "<d>"], welcome=2)
    tgt = Box(["<a>", "<c>", "<d>"], welcome=2)                       # <b> never arrived
    item, out, calls = _run(tmp_path, src, tgt, repair_max=0, monkeypatch=monkeypatch)
    assert item["verdict"] == "TARGET_SHORT" and item["missingCount"] == 1 and item["missing"] == ["m1"] and out["blocked"] == 1
    assert calls == []                                              # report only: nothing was copied


def test_a_handful_is_copied_and_the_mailbox_counted_again(tmp_path, monkeypatch):
    src = Box(["<a>", "<b>", "<c>", "<d>"], welcome=2)
    tgt = Box(["<a>", "<c>", "<d>"], welcome=2)
    item, out, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch,
                            copier=lambda ids: tgt.msgs.update({"x1": "<b>"}))
    assert item["verdict"] == "REPAIRED_MISSING" and item["repaired"] == 1 and out["blocked"] == 0
    assert "copied from the source" in item["note"]
    report, read_only = calls[0]
    assert report["users"]["p@a.test"]["gmail"]["notCopied"] == [{"id": "m1", "type": "message", "status": "UNMAPPED_SOURCE"}]
    assert read_only is True                                        # the source is only read


def test_more_than_the_cap_is_named_but_never_copied_by_the_engine(tmp_path, monkeypatch):
    src = Box([f"<{i}>" for i in range(40)])
    tgt = Box([f"<{i}>" for i in range(10)])                         # 30 lost: the DMS's to redo, not the engine's
    item, out, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch)
    assert item["missingCount"] == 30 and item["verdict"] == "TARGET_SHORT" and calls == [] and out["blocked"] == 1


def test_repeated_message_ids_are_still_explained_not_repaired(tmp_path, monkeypatch):
    src = Box(["<a>", "<a>", "<b>"])                                 # two copies of <a> on the source
    tgt = Box(["<a>", "<b>"])
    item, out, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch)
    assert item["verdict"] == "SOURCE_DUPLICATES" and calls == [] and out["blocked"] == 0


def test_a_message_without_a_message_id_is_never_called_missing():
    assert mail_completion.missing_by_message_id({"1": None, "2": "<x>"}, {"9": "<x>"}) == []
    assert mail_completion.missing_by_message_id({"1": "<a>", "2": "<a>", "3": "<b>"}, {}) == ["1", "3"]      # a repeat counts once


def test_a_repair_that_does_not_close_the_gap_is_said_not_hidden(tmp_path, monkeypatch):
    src = Box(["<a>", "<b>"])
    tgt = Box(["<a>"])
    item, out, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch)      # the copier adds nothing
    assert item["verdict"] == "TARGET_SHORT" and out["blocked"] == 1 and "a repair copied" in item["note"]


# -- lesson 81 (designzgenius, 17-18 Dec 2026): totals can hide a gap -------------------------
def test_equal_totals_hiding_a_gap_are_read_by_message_id(tmp_path, monkeypatch):
    src = Box(["<a>", "<b>", "<c>"])
    tgt = Box(["<a>", "<b>", "<new-on-target>"])                      # <c> missing, an extra makes the totals equal
    item, out, calls = _run(tmp_path, src, tgt, repair_max=0, monkeypatch=monkeypatch)
    assert item["countVerdict"] == "COUNTS_MATCH" and item["verdict"] == "TARGET_MISSING"
    assert item["missing"] == ["m2"] and out["blocked"] == 1 and calls == []


def test_repeats_that_happen_to_explain_the_totals_no_longer_hide_a_gap(tmp_path, monkeypatch):
    src = Box(["<a>", "<a>", "<b>", "<c>"])                            # one repeat: the totals say "explained"
    tgt = Box(["<a>", "<b>", "<x>"])                                   # ...but <c> is missing behind an extra <x>
    item, out, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch,
                            copier=lambda ids: tgt.msgs.update({"y": "<c>"}))
    assert item["countVerdict"] in ("SOURCE_DUPLICATES", "COUNTS_MATCH") and item["verdict"] == "REPAIRED_MISSING"
    assert out["blocked"] == 0 and len(calls) == 1


def test_a_target_with_extras_is_read_too_and_the_switch_turns_it_off(tmp_path, monkeypatch):
    src = Box(["<a>", "<b>"])
    tgt = Box(["<a>", "<x>", "<y>"])
    item, _, _ = _run(tmp_path, src, tgt, monkeypatch=monkeypatch)
    assert item["verdict"] == "TARGET_MISSING" and item["countVerdict"] == "TARGET_HAS_EXTRAS"
    monkeypatch.setenv("MAIL_CHECK_BY_ID", "0")
    item, _, _ = _run(tmp_path / "off", src, tgt, monkeypatch=monkeypatch) if (tmp_path / "off").mkdir() is None else None
    assert item["verdict"] == "TARGET_HAS_EXTRAS" and "missingCount" not in item


def test_a_failed_copy_keeps_its_error(tmp_path, monkeypatch):
    src, tgt = Box(["<a>", "<b>"]), Box(["<a>"])

    def refusing(auth, db, settings, report, apply=False, lost_by_dms=False):
        return {"mapped": 0, "errors": ["m1: 400 Invalid To header"]}
    monkeypatch.setattr(repair, "repair_verified_missing_mail", refusing)
    item = mail_completion.compare_mail_counts(Auth(src, tgt), _db(tmp_path), SETTINGS, progress=lambda m: None,
                                               repair_max=25)["users"][0]
    assert item["copyErrors"] == ["m1: 400 Invalid To header"] and "Invalid To header" in item["note"]


def test_over_the_cap_says_so_and_a_final_run_copies_everything(tmp_path, monkeypatch):
    src = Box([f"<{i}>" for i in range(40)])
    tgt = Box([f"<{i}>" for i in range(10)])
    item, _, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch)
    assert calls == [] and "more than this check copies (25" in item["note"]
    (tmp_path / "final").mkdir()
    item, out, calls = _run(tmp_path / "final", src, tgt, repair_max=10**9, monkeypatch=monkeypatch,
                            copier=lambda ids: tgt.msgs.update({f"c{i}": src.msgs[i] for i in ids}))
    assert len(calls) == 1 and item["verdict"] == "REPAIRED_MISSING" and item["repaired"] == 30 and out["blocked"] == 0


class DraftBox(Box):
    """Drafts carry the DRAFT label; a copied draft has a new Message-ID."""
    def __init__(self, mids, drafts):
        super().__init__(mids)
        self.drafts = set()
        for n, mid in enumerate(drafts):
            self.msgs[f"d{n}"] = mid
            self.drafts.add(f"d{n}")

    def execute(self):
        got = super().execute()
        if self._k == "g" and self._id in self.drafts:
            got["labelIds"] = ["DRAFT"]
        return got


def test_drafts_are_never_called_missing(tmp_path, monkeypatch):
    src = DraftBox(["<a>", "<b>"], drafts=["<draft-1@source>", "<draft-2@source>"])
    tgt = DraftBox(["<a>", "<b>"], drafts=["<new-id-1@target>", "<new-id-2@target>"])    # same drafts, new ids
    item, out, calls = _run(tmp_path, src, tgt, repair_max=25, monkeypatch=monkeypatch)
    assert item["verdict"] == "COUNTS_MATCH" and "missingCount" not in item and calls == [] and out["blocked"] == 0
