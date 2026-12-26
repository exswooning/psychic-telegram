"""A calendar reset deletes the user's own seeded events, never a guest's copy of someone else's: deleting that copy
records the guest as declined on the organizer's event (F-disk, 13 Dec 2026)."""
from types import SimpleNamespace as NS

import seed_sandbox


class _Cal:
    def __init__(self, items):
        self.items, self.deleted = items, []

    def calendarList(self):
        return NS(list=lambda **k: NS(execute=lambda: {"items": []}))

    def events(self):
        return NS(list=lambda **k: NS(execute=lambda: {"items": [i for i in self.items if i["id"] not in self.deleted]}),
                  delete=lambda calendarId, eventId, sendUpdates: NS(execute=lambda: self.deleted.append(eventId)))


def test_a_guests_copy_is_left_for_its_organizer(settings):
    cal = _Cal([{"id": "own", "iCalUID": "a@seed.test", "organizer": {"self": True}},
                {"id": "guest", "iCalUID": "b@seed.test", "organizer": {"email": "p030@b.test", "self": False}},
                {"id": "real", "iCalUID": "real@example.com", "organizer": {"self": True}}])
    assert seed_sandbox.reset_calendar(cal, settings) == 1
    assert cal.deleted == ["own"]
