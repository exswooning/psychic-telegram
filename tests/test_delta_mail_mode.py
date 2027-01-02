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


def test_a_delta_can_be_set_for_a_time_and_looks_back_to_the_last_full_run_unless_told(cp, wired):
    """One catch-up at a time of the operator's choosing took a script and a timer on the box (lesson 197)."""
    import scheduled_runs as sr
    job = _delta(cp, wired)
    assert job["argv"][job["argv"].index("--days") + 1] == "90"                  # nothing recorded yet: all a Delta takes
    before = len(wired["jobs"])
    body = {"reason": "half an hour from now", "catch_up": True}
    r = cp.post("/api/v2/migrate/delta", json={**body, "run_at": sr.now_iso(1800)}).json()
    assert r["ok"] and r["detail"].startswith("set to start at") and len(wired["jobs"]) == before
    row = cp.get("/api/v2/migrate/schedule").json()["runs"][0]
    assert (row["kind"], row["status"], row["services"]) == ("delta", "PENDING", ["all"])
    for wrong in (sr.now_iso(-60), "2099-01-01T10:00:00"):                       # past; no time zone
        assert cp.post("/api/v2/migrate/delta", json={**body, "run_at": wrong}).status_code == 400
