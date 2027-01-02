"""Google's welcome mail in a freshly made target account is not an extra; every other unmatched email is."""
import verify_sample as V


def test_only_googles_exact_welcome_sender_is_recognised():
    assert V._google_welcome("Gmail Team <mail-noreply@google.com>")
    assert V._google_welcome("mail-noreply@google.com")
    assert not V._google_welcome("Google <no-reply@accounts.google.com>")
    assert not V._google_welcome("someone <mail-noreply@google.com.evil.example>")
    assert not V._google_welcome("")


def test_the_check_still_reports_every_other_unmatched_email():
    import inspect
    src = inspect.getsource(V.Verifier)
    i = src.index("_google_own(head.get")
    assert "if mid and mid not in mapped_msgids else None" in src[i:i + 100]
    assert 'res["extras"]).append' in src[i:]


def test_googles_own_migration_notices_are_known_by_exact_sender_and_subject():
    """infinexcreation.com, 26 Dec 2026: the target admin's 'Data Import Tool: Email Report' and 'Google Cloud
    Organization is now available' read as extras, so the admin could never be at parity (lesson 117)."""
    import tally
    assert V._google_own("Google Workspace <workspace-noreply@google.com>") == "Data Import Tool: Email Report"
    assert V._google_own("Google Notifications <notify-noreply@google.com>") == "Google Cloud Organization is now available"
    assert V._google_own("Gmail Team <mail-noreply@google.com>") == ""
    assert V._google_own("Google <no-reply@accounts.google.com>") is None
    assert V._google_own("x <workspace-noreply@google.com.evil.example>") is None
    q = tally.NOT_GOOGLE_WELCOME
    assert q.startswith('-from:mail-noreply@google.com -(from:notify-noreply@google.com '
                        'subject:"Google Cloud Organization is now available")')
    assert '-(from:workspace-noreply@google.com subject:"Data Import Tool: Email Report")' in q
