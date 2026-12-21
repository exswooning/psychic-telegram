import admin_console_apps as a


def test_rows_drop_header_pager_and_blanks():
    texts = ["Name\tType\tUser access", "Slack\tCustom SAML app\tON for everyone", "",
             "Rows per page: 20", "1 – 2 of 2", "Zoom\nWeb app\nOFF"]
    assert a.rows_from_texts(texts) == [["Slack", "Custom SAML app", "ON for everyone"], ["Zoom", "Web app", "OFF"]]


def test_no_login_is_an_answer_not_a_crash(monkeypatch):
    import scope_guard
    monkeypatch.setattr(scope_guard, "_console_login", lambda st, side: {})
    assert "no kept admin login" in a.read(object(), "source")["error"]
