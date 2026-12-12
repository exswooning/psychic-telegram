"""A Delta moves mail the way a migration does: split by default, never bulk mail by the engine
(a. -> b., 8 Dec 2026: every new message went by the engine and a held link mail was never retried)."""
from tests.test_dms_starts_on_its_own import _signup, cp, wired  # noqa: F401  (fixtures)


def _delta(cp, wired, **body):
    _signup(cp)
    assert cp.post("/api/v2/migrate/delta", json={"reason": "delta", "services": ["all"], **body}).status_code == 200
    return wired["jobs"][-1]


def test_a_delta_with_mail_is_split_and_ordered_by_default(cp, wired):
    job = _delta(cp, wired)
    assert job["env"]["MAIL_ONLY_WITH_LINKS"] == "true" and job["env"]["REWRITE_DRIVE_LINKS"] == "true"
    assert "--ordered" in job["argv"]


def test_a_gmail_only_delta_is_split_too_but_has_nothing_to_order(cp, wired):
    job = _delta(cp, wired, services=["gmail"])
    assert job["env"]["MAIL_ONLY_WITH_LINKS"] == "true" and "--ordered" not in job["argv"]


def test_a_delta_without_mail_changes_nothing(cp, wired):
    job = _delta(cp, wired, services=["drive"])
    assert job["env"] is None and "--ordered" not in job["argv"]


def test_engine_mail_is_still_one_explicit_choice_away(cp, wired):
    job = _delta(cp, wired, mail_mode="engine")
    assert job["env"] is None
