"""What a similar tool's client lost on cutover (yipl.com.np, Dec 2026), checked against Bitport:
Gmail settings in a DMS run, signatures with a pasted logo, a forwarding filter, mail DNS, and a
colleague's file put back in the folder it sat in."""
from __future__ import annotations

import json

import api_server
import mail_dns
import repair
from config import PLACE_PENDING, SHORTCUT_MIME
from tests.conftest import SRC_USER, TGT_USER


def test_a_dms_run_still_carries_gmail_settings():
    services, env, _ = api_server._mail_plan(["all"], "dms")
    assert "gmail" not in services
    assert env["GMAIL_SETTINGS_WITHOUT_MAIL"] == "true"


def test_signature_with_a_huge_pasted_logo_keeps_its_text(auth, db, gmail_migrator):
    logo = '<img src="data:image/png;base64,' + "A" * 12_000 + '">'
    auth.source_gmail(SRC_USER).set_signature("<b>Alice</b> " + logo)
    gmail_migrator.run_settings()
    assert auth.target_gmail(TGT_USER).signature_for() == "<b>Alice</b> "
    row = db.get_audit(SRC_USER, f"sendas:{SRC_USER}", "signature")
    assert row["status"] == "SKIPPED_SIGNATURE_IMAGE_TOO_LARGE"


def test_a_small_signature_is_set_whole(auth, db, gmail_migrator):
    auth.source_gmail(SRC_USER).set_signature('<b>Alice</b><img src="https://x/logo.png">')
    gmail_migrator.run_settings()
    assert "logo.png" in auth.target_gmail(TGT_USER).signature_for()
    assert db.get_audit(SRC_USER, f"sendas:{SRC_USER}", "signature")["status"] == "SUCCESS"


def test_a_forwarding_filter_follows_the_colleague_and_an_outsider_is_listed(auth, db, gmail_migrator):
    from db import bulk_seed_identities
    bulk_seed_identities(db, [("bob@tenanta.com", "bob@tenantb.com")])
    auth.source_gmail(SRC_USER).filters += [
        {"id": "f1", "criteria": {"from": "x"}, "action": {"forward": "bob@tenanta.com"}},
        {"id": "f2", "criteria": {"from": "y"}, "action": {"forward": "someone@gmail.com"}},
    ]
    gmail_migrator.run_settings()
    made = auth.target_gmail(TGT_USER).filters
    assert [f["action"]["forward"] for f in made] == ["bob@tenantb.com"]
    assert db.get_audit(SRC_USER, "f2", "filter")["status"] == "SKIPPED_FILTER_FORWARD_UNVERIFIED"


def _dns(table):
    return lambda name, rtype: table.get((name, rtype), [])


GOOD_KEY = "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDBGClKd6v5XVpZ8pgQTYCViAwfUaQ7f1L3z87hweZmaofKFKwX5zp8nG/6Pm0nv9odxy6J47Kt50mMfRjnqELSNpaYJeg+Amumr8Jb17UYKbUfuNlrzoBYUD8qNHVa62BwWst3bFpz8S5T9c5ZF4oT+WdRpNHDcwiUNZwuUjZsNQIDAQAB"


def test_mail_dns_names_what_yipl_got_wrong():
    bad = _dns({("d.np", "MX"): ["1 https://smtp.google.com.", "10 mail.oldhost.net."],
                ("d.np", "TXT"): ["v=spf1 include:_spf.google.com ~all", "v=spf1 a mx ~all"],
                ("google._domainkey.d.np", "TXT"): [f"v=DKIM1; k=rsa; p={GOOD_KEY}", "v=DKIM1; k=rsa; p=MIIB"]})
    levels = {i["title"]: i["level"] for i in mail_dns.assess("d.np", bad)}
    assert levels["MX value is not a host name"] == "stop"
    assert levels["2 SPF records"] == "stop"
    assert levels["2 DKIM keys at google._domainkey"] == "stop"
    assert levels["No DMARC record"] == "warn"


def test_mail_dns_passes_a_right_domain_and_never_guesses():
    good = _dns({("d.np", "MX"): ["1 smtp.google.com."],
                 ("d.np", "TXT"): ["v=spf1 include:_spf.google.com ~all"],
                 ("google._domainkey.d.np", "TXT"): [f"v=DKIM1; k=rsa; p={GOOD_KEY}"],
                 ("_dmarc.d.np", "TXT"): ["v=DMARC1; p=none"]})
    assert {i["level"] for i in mail_dns.assess("d.np", good)} == {"ok"}
    assert {i["level"] for i in mail_dns.assess("d.np", lambda n, t: None)} == {"unknown"}


def _pending(db, owner, sid, parent):
    db.log_audit(owner, sid, "placement", PLACE_PENDING, json.dumps({"parent": parent}))


def test_a_colleagues_file_goes_back_in_the_folder_it_sat_in(auth, db, settings, identity):
    from db import bulk_seed_identities
    bulk_seed_identities(db, [("hr@tenanta.com", "hr@tenantb.com")])
    mine = auth.target_drive(TGT_USER)
    folder = auth.target_drive("hr@tenantb.com").files().create(
        body={"name": "Events", "mimeType": "application/vnd.google-apps.folder"}).execute()["id"]
    f = mine.files().create(body={"name": "Picnic 2021"}).execute()["id"]
    db.record_mapping(SRC_USER, "src-file", f, "file")
    db.record_mapping("hr@tenanta.com", "src-folder", folder, "folder")
    _pending(db, SRC_USER, "src-file", "src-folder")
    _pending(db, SRC_USER, "waits", "not-copied-yet")
    db.record_mapping(SRC_USER, "waits", mine.files().create(body={"name": "w"}).execute()["id"], "file")

    out = repair.place_unreached(auth, db, settings, apply=True)
    assert out["moved"] + out["shortcut"] == 1 and out["pending"] == 1, out
    assert db.get_audit(SRC_USER, "src-file", "placement")["status"] == "SUCCESS"
    if out["moved"]:
        assert folder in mine.files().get(fileId=f, fields="parents").execute()["parents"]
    else:
        assert any(x.get("mimeType") == SHORTCUT_MIME for x in auth.target_drive("hr@tenantb.com").files_by_id.values())

    final = repair.place_unreached(auth, db, settings, apply=True, final=True)
    assert final["at_root"] == 1
    assert db.get_audit(SRC_USER, "waits", "placement")["status"] == "SKIPPED_PARENT_NOT_MIGRATED"
