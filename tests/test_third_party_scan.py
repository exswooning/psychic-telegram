import third_party_scan as t


def fake_dns(records):
    return lambda name, rtype: records.get((name, rtype), [])


def test_dns_names_verifications_senders_and_hosts():
    look = fake_dns({
        ("x.com", "TXT"): ["v=spf1 include:sendgrid.net ip4:1.2.3.4 include:_spf.google.com ~all",
                           "atlassian-domain-verification=abc", "MS=ms123"],
        ("x.com", "MX"): ["1 smtp.google.com."],
        ("4.3.2.1.in-addr.arpa", "PTR"): ["host.secureserver.net."],
    })
    got = {(f["service"], f["evidence"]) for f in t.dns_services("x.com", look)}
    assert ("SendGrid", "SPF include:sendgrid.net") in got
    assert ("GoDaddy hosting (host.secureserver.net)", "SPF ip4:1.2.3.4") in got
    assert ("Google Workspace", "SPF include:_spf.google.com") in got
    assert ("Atlassian (Jira/Confluence)", "atlassian-domain-verification=abc") in got
    assert ("Microsoft 365", "MS=ms123") in got
    assert ("Google Workspace", "MX smtp.google.com") in got


def _ev(app, user, name, when="2026-12-01T00:00:00Z", **p):
    return ({"actor": {"email": user}, "id": {"time": when}},
            {"name": name, "parameters": [{"name": k, "value": v} for k, v in p.items()]}, p)


def test_apps_from_token_and_saml_events_and_who_has_not_reconnected():
    src = {"token": [_ev("token", "a@old.com", "authorize", app_name="Canva", client_id="1"),
                     _ev("token", "b@old.com", "authorize", app_name="Canva", client_id="1"),
                     _ev("token", "a@old.com", "revoke", app_name="Zoom")],
           "saml": [_ev("saml", "a@old.com", "login_success", application_name="Slack")]}
    apps = t.google_apps(lambda app: iter(src.get(app, [])))
    assert set(apps) == {"Canva", "Slack"}            # a revoke is not a connection
    assert set(apps["Canva"]["users"]) == {"a@old.com", "b@old.com"}
    assert "SAML" in apps["Slack"]["kind"]
    tgt = t.google_apps(lambda app: iter({"token": [_ev("token", "a@new.com", "authorize", app_name="Canva")]}
                                         .get(app, [])))
    assert t.not_reconnected(apps, tgt) == {"a": ["Slack"], "b": ["Canva"]}
