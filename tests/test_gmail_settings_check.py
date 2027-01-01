"""Lesson 38: Gmail settings had no one-to-one check (a client found a blank signature before any check did)."""
import verification_coverage as vc

BILLS = {"name": "Bills", "type": "user", "color": {"backgroundColor": "#fb4c2f"}}
SRC = {"labels": {"labels": [{"id": "INBOX", "name": "INBOX", "type": "system"}, {**BILLS, "id": "L1"}]},
       "sendAs": {"sendAs": [{"isPrimary": True, "signature": "<b>Genius</b>  Designs", "displayName": "Genius"}]},
       "filters": {"filter": [{"criteria": {"from": "a@x.com"}, "action": {"addLabelIds": ["L1"]}},
                              {"criteria": {"from": "dead@x.com"}, "action": {}}]},          # no action: never carried
       "forwardingAddresses": {"forwardingAddresses": [{"forwardingEmail": "Me@Gmail.com"}]},
       "autoForwarding": {"enabled": True, "emailAddress": "me@gmail.com"},
       "vacation": {"enableAutoReply": False}, "language": {"displayLanguage": "ne"},
       "imap": {"enabled": True}, "pop": {"accessWindow": "disabled"}, "delegates": {"delegates": []}}


def _read(d):
    return lambda name: d.get(name)


def test_the_same_settings_match_whatever_the_label_ids_and_spacing():
    tgt = {**SRC, "sendAs": {"sendAs": [{"isPrimary": True, "signature": "<b>Genius</b> Designs", "displayName": "Genius"}]},
           "labels": {"labels": [{**BILLS, "id": "L9"}, {"id": "L10", "name": "their own", "type": "user"}]},
           "filters": {"filter": [{"criteria": {"from": "a@x.com"}, "action": {"addLabelIds": ["L9"]}}]}}
    c = vc.gmail_settings_check(_read(SRC), _read(tgt))
    assert c["status"] == "MATCHED" and c["required"] is False and c["checked"] == c["matched"] == 11


def test_what_every_migrated_mailbox_read_as_differing_does_not():
    """Lesson 265: a colleague's address is written for the new Workspace, and an auto-reply that is off is off, whatever it
    once said (the engine carries one that is on). Both read "differs" after every clean migration."""
    src = {**SRC, "forwardingAddresses": {"forwardingAddresses": [{"forwardingEmail": "bob@old.com"}]},
           "autoForwarding": {"enabled": True, "emailAddress": "bob@old.com"},
           "vacation": {"enableAutoReply": False, "responseSubject": "Away in May"}}
    tgt = {**src, "forwardingAddresses": {"forwardingAddresses": [{"forwardingEmail": "bob@new.com"}]},
           "autoForwarding": {"enabled": True, "emailAddress": "bob@new.com"}, "vacation": {"enableAutoReply": False}}
    there = lambda a: a.replace("@old.com", "@new.com")
    assert vc.gmail_settings_check(_read(src), _read(tgt), address=there)["status"] == "MATCHED"
    assert vc.gmail_settings_check(_read(src), _read({**tgt, "autoForwarding": {"enabled": False}}), address=there)["note"] == "differs: automatic forwarding"


def test_a_label_is_compared_by_its_look_and_a_filter_by_the_name_of_its_label():
    """Neither was: a label without its colour, one shown that was hidden, a filter that labels something else (265)."""
    def says(**there):
        return vc.gmail_settings_check(_read(SRC), _read({**SRC, **there}))["note"]
    look = lambda **more: {"labels": [{"id": "L1", "name": "Bills", "type": "user", **more}]}
    assert says(labels=look()) == "differs: labels (Bills)"
    assert says(labels=look(color=BILLS["color"], labelListVisibility="labelHide")) == "differs: labels (Bills)"
    assert says(labels=look(color=BILLS["color"], labelListVisibility="labelShow", messageListVisibility="show")) is None
    assert says(labels={"labels": [{**BILLS, "id": "L1", "name": "Old bills"}]}) == "differs: labels (Bills), filters"


def test_a_blank_signature_on_the_target_is_named():
    tgt = {**SRC, "sendAs": {"sendAs": [{"isPrimary": True, "signature": "", "displayName": "Genius"}]}}
    c = vc.gmail_settings_check(_read(SRC), _read(tgt))
    assert c["status"] == "DIFFERENCES" and c["note"] == "differs: signature"


def test_a_setting_google_refused_is_left_out_and_named():
    tgt = {**SRC, "delegates": None}
    c = vc.gmail_settings_check(_read(SRC), _read({**tgt, "delegates": {"delegates": [{}]}}), unread={"delegates"})
    assert c["status"] == "MATCHED" and c["checked"] == 10 and "not read: delegates" in c["note"]


def test_finish_uses_the_real_check_and_keeps_the_placeholder_otherwise():
    base = {"checked": 1, "identical": 1, "errors": [], "differences": [], "missing": [], "duplicates": [], "extras": [], "notCopied": []}
    r = {**base, "settingsCheck": vc.check("gmail.settings", "x", "MATCHED", required=False)}
    vc.finish(r, "gmail")
    assert [c["status"] for c in r["checks"] if c["key"] == "gmail.settings"] == ["MATCHED"]
    r = dict(base)
    vc.finish(r, "gmail")
    assert [c["status"] for c in r["checks"] if c["key"] == "gmail.settings"] == ["NOT_VERIFIED"]


def test_no_source_signature_warns_of_a_named_one():
    """Lesson 92: a named signature with the defaults on "No signature" reads empty to the API."""
    blank = {**SRC, "sendAs": {"sendAs": [{"isPrimary": True, "signature": "", "displayName": "Genius"}]}}
    c = vc.gmail_settings_check(_read(blank), _read(blank))
    assert c["status"] == "MATCHED" and "named signature" in c["note"]
    assert "named signature" not in (vc.gmail_settings_check(_read(SRC), _read(SRC))["note"] or "")
