"""A credential must not start google-auth's Regional Access Boundary thread: each one leaked a copy of
its HTTP connection in a cycle the collector never freed (the idle API, 24 Dec 2026: 265 threads, ~1 MB/min)."""
import threading

import auth  # noqa: F401 - importing auth switches the lookups off
from google.auth import credentials as gcreds
from google.oauth2 import service_account


class _Signer:
    key_id = "k"

    def sign(self, message):
        return b"sig"


def test_a_refreshed_credential_starts_no_lookup_thread(monkeypatch):
    creds = service_account.Credentials(_Signer(), "sa@p.iam.gserviceaccount.com", "https://oauth2.googleapis.com/token",
                                        scopes=["https://www.googleapis.com/auth/drive"], subject="a@s.example")
    started = []
    monkeypatch.setattr(creds._rab_manager, "maybe_start_refresh", lambda *a, **k: started.append(a))
    before = threading.active_count()
    creds._maybe_start_regional_access_boundary_refresh(None, "https://www.googleapis.com/drive/v3/files")
    assert started == [] and threading.active_count() == before


def test_the_switch_is_on_the_base_class():
    assert gcreds.CredentialsWithRegionalAccessBoundary._is_regional_access_boundary_lookup_required(object()) is False
