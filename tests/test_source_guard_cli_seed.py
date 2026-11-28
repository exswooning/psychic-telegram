"""28 Nov 2026: a seed started from the command line was not an admitted job, so the source guard stopped the
account's migrations over the seed's own writes to its declared-sandbox source."""
import api_server as A


def test_a_cli_seed_of_this_source_counts_as_a_source_writer():
    ps = "/opt/bitport/.venv/bin/python data-generator/seed_sandbox.py --confirm-domain a.example.test --users 290\n"
    assert A._cli_seed_running("a.example.test", ps)
    assert not A._cli_seed_running("other.example.test", ps)
    assert not A._cli_seed_running("a.example.test", "python main.py --account-id 3 migrate\n")


def test_a_seed_on_another_machine_is_seen_by_its_own_key_in_the_token_log(monkeypatch, tmp_path):
    """l3novo, 28 Nov 2026: the VM's 300-user seed of a. (same public address) read as "Bitport changed something"
    every few hours. The seed key's own authorisations name it; never for a protected source."""
    import json
    from types import SimpleNamespace
    import domain_guard
    import source_guard
    (tmp_path / "seed-sa.json").write_text(json.dumps({"client_id": "SEED"}))
    st = SimpleNamespace(source_sa_key=str(tmp_path / "source-sa.json"))
    asked, real = [], source_guard.seed_signed_in
    monkeypatch.setattr(source_guard, "seed_signed_in", lambda s, cid, since: asked.append(cid) or True)
    monkeypatch.setattr(domain_guard, "is_protected", lambda d: d == "gov.example.test")
    A._SEED_SEEN.clear()
    assert A._seed_seen_elsewhere(st, "a.example.test") and asked == ["SEED"]
    assert not A._seed_seen_elsewhere(st, "gov.example.test")        # a protected source is never excused
    events = lambda app: iter([({}, {}, {"client_id": "MIGRATE"})])  # noqa: E731
    assert not real(None, "SEED", "x", events=events)
    assert real(None, "MIGRATE", "x", events=events)
