"""The ordering guard must not block a migration that has no Drive in it.

Rewriting defaults on. In split mode an email whose link cannot be resolved is held, so there the guard refuses to start when
no Drive has migrated: right when Drive is coming and wrong when it is not, as a mail-only migration has nothing to repoint
links to. Where Bitport migrates all the mail itself nothing is refused: each email notes its links and follows once the file
has a copy (tests/test_relink_pending_mail.py). It was switched off there too, and with nobody's file there yet no link was
ever noted (lesson 320).
"""
import pytest

import gmail_engine


class _DB:
    def __init__(self, has): self._has = has
    def has_drive_mappings(self): return self._has
    def preload_mappings(self, *_a): raise _Stop()


class _Stop(Exception):
    """Reached the work; the guard let us through."""


def _migrator(settings, has_drive, split=True):
    m = object.__new__(gmail_engine.GmailMigrator)
    settings.rewrite_drive_links, settings.mail_only_with_links = True, split
    m.settings = settings
    m.db = _DB(has_drive)
    m.source_user = "u@src.test"
    return m


class TestTheGuardAsksWhetherDriveIsComing:
    def test_it_still_refuses_mail_before_drive(self, settings):
        with pytest.raises(RuntimeError, match="no Drive files have migrated"):
            _migrator(settings, has_drive=False).run(drive_in_scope=True)

    def test_it_lets_a_mail_only_migration_run_and_turns_rewriting_off_rather_than_pretending(self, settings):
        """A flag that silently does nothing is worse than one that is off."""
        with pytest.raises(_Stop):          # got past the guard, into the work
            _migrator(settings, has_drive=False).run(drive_in_scope=False)
        assert settings.rewrite_drive_links is False

    @pytest.mark.parametrize("scope", [True, False])
    @pytest.mark.parametrize("has_drive, split", [(True, True), (False, False)])
    def test_elsewhere_it_stays_on(self, settings, scope, has_drive, split):
        with pytest.raises(_Stop):
            _migrator(settings, has_drive, split).run(drive_in_scope=scope)
        assert settings.rewrite_drive_links is True


class TestTheCallSitePassesIt:
    def test_main_tells_gmail_whether_drive_is_in_this_run(self):
        import inspect, main
        src = inspect.getsource(main)
        assert 'drive_in_scope="drive" in services' in src, (
            "gmail would fall back to the default and refuse mail-only runs")
