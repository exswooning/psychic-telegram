"""Lesson 266: what a contact holds beside names, numbers and addresses was left behind without a word. And of somebody with
a Google account People adds the public profile to the contact: two birthdays, of which Google takes one and refuses the
whole contact for two."""
import verify_sample as V
from contacts_engine import ContactsMigrator
from tests.conftest import SRC_USER, TGT_USER

OWN, PROFILE = ({"metadata": {"source": {"type": kind, "id": "1"}}} for kind in ("CONTACT", "PROFILE"))
DAY = {"year": 2012, "month": 6, "day": 9}


def _contact(people, name, **fields):
    rid = people.add_contact(name)
    people.contacts[rid].update(metadata={"sources": [{"type": "CONTACT", "updateTime": "2026-01-01T00:00:00Z"}]}, **fields)
    return people.contacts[rid]


def test_dates_chat_names_and_the_rest_arrive_and_one_birthday_of_two(auth, db, settings, identity):
    old, new = auth.source_people(SRC_USER), auth.target_people(TGT_USER)
    ada = _contact(old, "Ada",
                   events=[{"type": "anniversary", "formattedType": "Anniversary", "date": DAY, **OWN}],
                   imClients=[{"username": "ada", "protocol": "skype", "formattedProtocol": "Skype", **OWN}],
                   sipAddresses=[{"value": "sip:ada@example.com", **OWN}],
                   externalIds=[{"value": "E-17", "type": "organization", **OWN}],
                   locations=[{"value": "Desk 4", **PROFILE}],
                   genders=[{"value": "female", **PROFILE}],
                   birthdays=[{"date": {"month": 5, "day": 2}, **PROFILE}, {"date": {"month": 5, "day": 3}, **OWN}],
                   biographies=[{"value": "from the profile", **PROFILE}, {"value": "met in Pokhara", **OWN}])
    _contact(old, "Bob", birthdays=[{"date": {"month": 7, "day": 1}, **PROFILE}])

    def run():
        stats = ContactsMigrator(auth, db, settings, SRC_USER, TGT_USER).run()
        assert not stats["failed"]
        return {c["names"][0]["givenName"]: c for c in new.contacts.values()}

    there = run()["Ada"]
    assert [(e["type"], e["date"]) for e in there["events"]] == [("anniversary", DAY)]
    assert there["imClients"][0]["username"] == "ada" and there["sipAddresses"] and there["externalIds"][0]["value"] == "E-17"
    assert there["birthdays"] == [{"date": {"month": 5, "day": 3}}] and there["biographies"] == [{"value": "met in Pokhara"}]
    assert "genders" not in there and "locations" not in there, "the public profile's own values are not the contact's"
    assert run()["Bob"]["birthdays"] == [{"date": {"month": 7, "day": 1}}], "the only one there is, as before"
    assert V.compare_contact(ada, there, lambda a: a) == []

    # a later change in the old account, and a value taken off it there
    ada.update(events=[{"type": "anniversary", "date": {**DAY, "day": 10}, **OWN}], imClients=[],
               metadata={"sources": [{"type": "CONTACT", "updateTime": "2030-01-01T00:00:00Z"}]})
    assert [d.split(":")[0] for d in V.compare_contact(ada, there, lambda a: a)] == ["events", "imClients"]
    there = run()["Ada"]
    assert there["events"][0]["date"]["day"] == 10 and "imClients" not in there
