"""Lessons 46 and 67: a guest's copy live on the source and cancelled on the target is restored by removing the guest
from the organiser's copy and adding them back with their source reply, telling nobody (sendUpdates none)."""
from types import SimpleNamespace

import finding_repairs as fr

ITEM = {"item": "Standup", "source": "sev", "target": "tev", "diffs": [fr.GUEST_CANCELLED]}


class Events:
    def __init__(self, store, calls): self.store, self.calls = store, calls
    def get(self, calendarId, eventId):
        return SimpleNamespace(execute=lambda: self.store[eventId])
    def list(self, calendarId, iCalUID, showDeleted):
        return SimpleNamespace(execute=lambda: {"items": [e for e in self.store.values() if e.get("iCalUID") == iCalUID]})
    def patch(self, calendarId, eventId, sendUpdates, body):
        self.calls.append((eventId, sendUpdates, [a["email"] for a in body["attendees"]],
                           [a.get("responseStatus") for a in body["attendees"]]))
        def done():
            if any(a["email"] == "t10@b.com" for a in body["attendees"]):
                guest["tev"]["status"] = "confirmed"           # Google re-creates the guest's copy
        return SimpleNamespace(execute=done)


guest = {}


def _cal(store, calls):
    return SimpleNamespace(events=lambda: Events(store, calls))


def test_the_guest_is_removed_and_re_added_on_the_organisers_copy_silently(monkeypatch):
    calls = []
    guest.clear()
    guest["tev"] = {"id": "tev", "iCalUID": "u1", "status": "cancelled", "organizer": {"email": "p030@b.com"}}
    organiser = {"oev": {"id": "oev", "iCalUID": "u1", "attendees": [{"email": "p030@b.com"}, {"email": "t10@b.com",
                                                                                                  "responseStatus": "declined"}]}}
    source = {"sev": {"attendees": [{"email": "t10@a.com", "self": True, "responseStatus": "accepted"}]}}
    auth = SimpleNamespace(target_calendar=lambda u: _cal(guest if u == "t10@b.com" else organiser, calls),
                           source_calendar=lambda u: _cal(source, calls))
    monkeypatch.setattr(fr, "_target", lambda db, st, u: "t10@b.com")
    st = SimpleNamespace(target_domain="b.com", dry_run=False)
    out = fr.readd_cancelled_guests(auth, None, st, "t10@a.com", {"differences": [ITEM]}, apply=True)
    assert out == {"candidates": 1, "readded": 1, "errors": []}
    assert calls == [("oev", "none", ["p030@b.com"], [None]),
                     ("oev", "none", ["p030@b.com", "t10@b.com"], [None, "accepted"])]


def test_the_persons_own_event_or_an_outside_organiser_is_left_alone(monkeypatch):
    calls = []
    for organiser_email in ("t10@b.com", "boss@elsewhere.com"):
        guest.clear()
        guest["tev"] = {"id": "tev", "iCalUID": "u1", "status": "cancelled", "organizer": {"email": organiser_email}}
        auth = SimpleNamespace(target_calendar=lambda u: _cal(guest, calls), source_calendar=lambda u: _cal({}, calls))
        monkeypatch.setattr(fr, "_target", lambda db, st, u: "t10@b.com")
        out = fr.readd_cancelled_guests(auth, None, SimpleNamespace(target_domain="b.com", dry_run=False),
                                        "t10@a.com", {"differences": [ITEM]}, apply=True)
        assert out["readded"] == 0 and "is not another person on the target" in out["errors"][0]
    assert calls == []


def test_a_dry_run_only_counts():
    out = fr.readd_cancelled_guests(None, None, SimpleNamespace(dry_run=True), "u", {"differences": [ITEM]}, apply=True)
    assert out == {"candidates": 1, "readded": 0, "errors": []}
