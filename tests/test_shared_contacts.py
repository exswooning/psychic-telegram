"""Domain shared contacts: every field carried, the source's metadata dropped, nothing copied twice, the source read-only."""
import httplib2
import pytest

import auth
import shared_contacts as SC

ENTRY = """<entry xmlns="http://www.w3.org/2005/Atom" xmlns:gd="http://schemas.google.com/g/2005">
  <id>{id}</id><updated>2026-01-01T00:00:00Z</updated>
  <link rel="self" href="https://www.google.com/m8/feeds/contacts/src.test/full/{id}"/>
  <gd:name><gd:fullName>{name}</gd:fullName></gd:name>
  <gd:email rel="http://schemas.google.com/g/2005#work" address="{email}"/>
  <gd:phoneNumber rel="http://schemas.google.com/g/2005#work">+977 1 555</gd:phoneNumber>
</entry>"""


def feed(*entries):
    return ('<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(entries) + "</feed>").encode()


class FakeFeed:
    def __init__(self, entries):
        self.entries, self.posts = list(entries), []

    def request(self, uri, method="GET", body=None, headers=None, *a, **k):
        if method == "GET":
            return httplib2.Response({"status": "200"}), feed(*self.entries)
        self.posts.append(body)
        new = body.decode().replace("<ns0:entry", "<entry")
        tid = f"t{len(self.posts)}"
        self.entries.append(ENTRY.format(id=tid, name="x", email="copied@x"))
        return httplib2.Response({"status": "201"}), (
            f'<entry xmlns="http://www.w3.org/2005/Atom"><id>{tid}</id></entry>').encode()


def test_each_shared_contact_is_copied_once_with_its_fields_and_without_the_sources_metadata(db):
    src = FakeFeed([ENTRY.format(id="s1", name="Vendor One", email="v1@vendor.test")])
    tgt = FakeFeed([])
    assert SC.migrate(src, tgt, db, "src.test", "tgt.test")["copied"] == 1
    posted = tgt.posts[0].decode()
    assert "Vendor One" in posted and "v1@vendor.test" in posted and "+977 1 555" in posted
    assert "<id>" not in posted and "rel=\"self\"" not in posted and "updated" not in posted
    again = SC.migrate(src, tgt, db, "src.test", "tgt.test")
    assert again["already"] == 1 and len(tgt.posts) == 1


def test_a_target_copy_a_lost_reply_left_is_adopted_not_made_twice(db):
    src = FakeFeed([ENTRY.format(id="s1", name="Vendor One", email="v1@vendor.test")])
    tgt = FakeFeed([ENTRY.format(id="t-landed", name="Vendor One", email="V1@vendor.test")])
    stats = SC.migrate(src, tgt, db, "src.test", "tgt.test")
    assert stats["adopted"] == 1 and tgt.posts == [] and db.get_target_id(SC.LEDGER_USER, "s1", "shared_contact") == "t-landed"


def test_the_source_feed_can_only_be_read():
    with pytest.raises(auth.SourceWriteRefused):
        auth.check_source_request("POST", SC.FEED.format(domain="src.test"), b"<entry/>")
    auth.check_source_request("GET", SC.FEED.format(domain="src.test") + "?max-results=500", None)
