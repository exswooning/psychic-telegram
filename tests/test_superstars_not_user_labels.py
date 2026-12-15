"""Gmail's coloured superstars (YELLOW_STAR...) are not user labels: no API can apply one and no
label map can hold one, so a source email carrying one must not read 'label parity incomplete'
(designzgenius creative@, 24 emails, 15 Dec 2026)."""
from types import SimpleNamespace

import dms_label_alignment
from gmail_engine import SUPERSTARS, SYSTEM_LABELS


def test_superstars_are_their_own_set():
    assert "YELLOW_STAR" in SUPERSTARS and not SUPERSTARS & SYSTEM_LABELS


class _Msgs:
    def __init__(self, labels): self.labels = labels
    def get(self, **kw): return SimpleNamespace(execute=lambda: {"id": kw["id"], "labelIds": self.labels})


def _svc(labels):
    return SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: _Msgs(labels)))


def test_a_starred_email_is_not_skipped_for_a_missing_label():
    db = SimpleNamespace(get_target_id=lambda *a: "t1", get_label_map=lambda u: {})
    gm = SimpleNamespace(
        db=db, source_user="u@x", limiter=SimpleNamespace(acquire=lambda: None),
        _retry=lambda f, label=None: f(),
        src=_svc(["INBOX", "STARRED", "YELLOW_STAR"]), tgt=_svc(["INBOX", "STARRED"]),
        _map_label_ids=lambda ids: [i for i in ids if i in SYSTEM_LABELS],
    )
    status, detail = dms_label_alignment.align_one(gm, "s1", "t1", dry_run=True)
    assert status != "skipped", detail
