import admin_console_apps as a

LIVE = [  # as read from source.designzgenius.com's console, 21 Dec 2026
    "\t\nApp name\nApp name\n\t\nType\nType\n\t\nOwnership Ownership shows who owns the app.\nOwnership\n\t",
    "App nameApp name  TypeType  Ownership\nOwnership shows who owns the app.",
    "\t\nFacebook\ncheck_circle_outline\nVerified\n\tAndroid\tThird-party\t15057814354-x.apps.googleusercontent.com"
    "\t2\tGoogle Sign-in\tNot configured\t\nChange access",
    "\t\nGenius\n\tWeb\tInternal\t18345922734-u.apps.googleusercontent.com\t1\tGmail\tNot configured\t\nChange access",
    "No web or mobile apps found\nAdd and manage SAML apps under the Apps menu. Learn more\nSEARCH FOR APPS",
    "App Name\nApp Name\n\t\nDistribution\nDistribution\n\t\nDetails\nDetails",
]


def test_live_rows_parse_to_app_cells():
    assert a.rows_from_texts(LIVE) == [
        ["Facebook", "Android", "Third-party", "15057814354-x.apps.googleusercontent.com", "2", "Google Sign-in",
         "Not configured"],
        ["Genius", "Web", "Internal", "18345922734-u.apps.googleusercontent.com", "1", "Gmail", "Not configured"],
    ]


def test_no_login_is_an_answer_not_a_crash(monkeypatch):
    import scope_guard
    monkeypatch.setattr(scope_guard, "_console_login", lambda st, side: {})
    assert "no kept admin login" in a.read(object(), "source")["error"]
