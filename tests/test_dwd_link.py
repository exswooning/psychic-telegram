"""The delegation link opens on the tenant's own domain and admin login, with client and scopes filled in (GAM's link)."""
from urllib.parse import parse_qs, urlparse

import full_setup


def test_the_delegation_link_names_the_domain_and_admin_login():
    u = urlparse(full_setup.dwd_link("123", "https://a,https://b", "x.com", "admin@x.com"))
    q = parse_qs(u.query)
    assert u.netloc == "admin.google.com" and u.path == "/ac/owl/domainwidedelegation"
    assert q == {"overwriteClientId": ["true"], "clientIdToAdd": ["123"], "clientScopeToAdd": ["https://a,https://b"],
                 "dn": ["x.com"], "authuser": ["admin@x.com"]}


def test_without_a_domain_or_admin_the_link_still_works():
    q = parse_qs(urlparse(full_setup.dwd_link("123", "s")).query)
    assert "dn" not in q and "authuser" not in q and q["clientIdToAdd"] == ["123"]
