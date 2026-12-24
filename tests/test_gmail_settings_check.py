"""Lesson 38: Gmail settings had no one-to-one check (a client found a blank signature before any check did)."""
import verification_coverage as vc

SRC = {"sendAs": {"sendAs": [{"isPrimary": True, "signature": "<b>Genius</b>  Designs", "displayName": "Genius"}]},
       "filters": {"filter": [{"criteria": {"from": "a@x.com"}, "action": {"addLabelIds": ["L1"]}},
                              {"criteria": {"from": "dead@x.com"}, "action": {}}]},          # no action: never carried
       "forwardingAddresses": {"forwardingAddresses": [{"forwardingEmail": "Me@Gmail.com"}]},
       "vacation": {"enableAutoReply": False}, "language": {"displayLanguage": "ne"},
       "imap": {"enabled": True}, "pop": {"accessWindow": "disabled"}, "delegates": {"delegates": []}}


def _read(d):
    return lambda name: d.get(name)


def test_the_same_settings_match_whatever_the_label_ids_and_spacing():
    tgt = {**SRC, "sendAs": {"sendAs": [{"isPrimary": True, "signature": "<b>Genius</b> Designs", "displayName": "Genius"}]},
           "filters": {"filter": [{"criteria": {"from": "a@x.com"}, "action": {"addLabelIds": ["L9"]}}]}}
    c = vc.gmail_settings_check(_read(SRC), _read(tgt))
    assert c["status"] == "MATCHED" and c["required"] is False and c["checked"] == c["matched"] == 9


def test_a_blank_signature_on_the_target_is_named():
    tgt = {**SRC, "sendAs": {"sendAs": [{"isPrimary": True, "signature": "", "displayName": "Genius"}]}}
    c = vc.gmail_settings_check(_read(SRC), _read(tgt))
    assert c["status"] == "DIFFERENCES" and c["note"] == "differs: signature"


def test_a_setting_google_refused_is_left_out_and_named():
    tgt = {**SRC, "delegates": None}
    c = vc.gmail_settings_check(_read(SRC), _read({**tgt, "delegates": {"delegates": [{}]}}), unread={"delegates"})
    assert c["status"] == "MATCHED" and c["checked"] == 8 and "not read: delegates" in c["note"]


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
