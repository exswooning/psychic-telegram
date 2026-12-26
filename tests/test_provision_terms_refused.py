"""Google's terms refusal is named in plain words, and setup stops before a key nothing can use (lesson 88)."""
import os

import provision_gcp as pg

REFUSAL = ("ERROR: (gcloud.services.enable) FAILED_PRECONDITION: ...\n- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
           "  domain: serviceusage.googleapis.com\n  metadata:\n    services: drive.googleapis.com,drive.googleapis.com\n"
           "    tos_id: workspace-api-billing-terms\n  reason: UREQ_TOS_NOT_ACCEPTED")


def test_terms_refused_reads_the_tos_id():
    assert pg.terms_refused(REFUSAL) == "workspace-api-billing-terms"
    assert pg.terms_refused("PERMISSION_DENIED: something else") == ""


def test_setup_stops_before_the_key_and_says_what_the_client_does(monkeypatch, tmp_path):
    calls = []

    def fake(argv, timeout=300, env=None):
        calls.append(argv)
        if argv[:3] == ["gcloud", "services", "enable"] and argv[3] in ("drive.googleapis.com", "gmail.googleapis.com"):
            return 1, REFUSAL
        if "describe" in argv:
            return 1, "not found"
        return 0, ""

    monkeypatch.setattr(pg, "run", fake)
    dest = str(tmp_path / "key.json")
    r = pg.provision_side("source", "p1", "", dest, dry_run=False, force=False, admin_email="admin@s.example")
    assert r["ok"] is False and r["termsNeeded"] == ["workspace-api-billing-terms"]
    assert "admin@s.example" in r["blocked"] and "2-Step Verification" in r["blocked"]
    assert not any("service-accounts" in a for argv in calls for a in argv), "made a service account anyway"
    assert not os.path.exists(dest)
    failed = [s for s in r["steps"] if s["status"] == "failed"]
    assert len(failed) == 2 and all("not accepted" in s["detail"] for s in failed)
