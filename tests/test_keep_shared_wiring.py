"""Keep and domain shared contacts are wired into a normal run: their scopes are requested, a tenant that has
not granted them switches the pass off (never fails the run, never reads Not ready), `all` includes Keep, and the
shared contacts run once per whole-tenant run that moves contacts."""
import config
import fidelity
import main


def test_scopes_follow_the_flags(settings):
    settings.migrate_keep = settings.migrate_shared_contacts = True
    assert config.KEEP_READONLY_SCOPE in config.source_scopes(settings)
    assert not {config.KEEP_WRITE_SCOPE, config.SHARED_CONTACTS_SCOPE} & set(config.source_scopes(settings))
    assert {config.KEEP_WRITE_SCOPE, config.SHARED_CONTACTS_SCOPE} <= set(config.target_scopes(settings))
    settings.migrate_keep = settings.migrate_shared_contacts = False
    assert not {config.KEEP_READONLY_SCOPE, config.SHARED_CONTACTS_SCOPE} & set(config.source_scopes(settings))


def test_an_ungranted_keep_or_m8_scope_switches_only_that_pass_off(settings, monkeypatch):
    for flag in fidelity.OPTIONAL:
        setattr(settings, flag, True)
    monkeypatch.setenv(fidelity.DROPPED_ENV, "")
    missing = {config.KEEP_READONLY_SCOPE, config.KEEP_WRITE_SCOPE, config.SHARED_CONTACTS_SCOPE}
    notes = fidelity.drop_ungranted(settings, lambda t, s: (not (set(s) & missing), "not delegated"))
    assert settings.migrate_keep is False and settings.migrate_shared_contacts is False
    assert settings.migrate_tasks is True and settings.migrate_contacts is True
    assert any("MIGRATE_KEEP off" in n for n in notes) and any("MIGRATE_SHARED_CONTACTS off" in n for n in notes)


def test_all_includes_keep_and_keep_runs_after_mail():
    assert "keep" in main.resolve_services("all")
    assert any("keep" in p and "gmail" not in p and "drive" not in p for p in main.ORDERED_PASSES)


def test_shared_contacts_run_once_per_run_that_moves_contacts(settings, monkeypatch):
    import shared_contacts
    calls = []
    monkeypatch.setattr(shared_contacts, "_http_for", lambda s, side: side)
    monkeypatch.setattr(shared_contacts, "migrate", lambda *a, **k: calls.append(a[:2]) or {})
    for f in ("migrate_groups", "migrate_resources", "migrate_sso"):
        setattr(settings, f, False)
    settings.migrate_shared_contacts = True
    main._before_passes(None, None, settings, {"drive"})
    assert calls == []
    main._before_passes(None, None, settings, {"drive", "contacts"})
    assert calls == [("source", "target")]


def test_readiness_names_an_optional_scope_without_calling_the_tenant_not_ready(settings):
    import readiness
    opt = readiness._optional_scopes(settings, "source")
    assert config.KEEP_READONLY_SCOPE in opt
    assert config.SHARED_CONTACTS_SCOPE in readiness._optional_scopes(settings, "target")
