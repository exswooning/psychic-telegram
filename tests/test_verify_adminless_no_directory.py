"""An adminless check never asks for the directory: it is read as the source's admin, and was never migrated."""
import verify_sample as V
from tests.conftest import SRC_USER


def test_adminless_check_leaves_out_the_directory(auth, db, settings, identity, monkeypatch):
    monkeypatch.setattr(settings, "source_auth", "user", raising=False)
    monkeypatch.setattr(V.Verifier, "directory", lambda self: (_ for _ in ()).throw(AssertionError("asked the directory")))
    r = V.run(auth, db, settings, [SRC_USER], ("directory",), progress=lambda *_: None)
    assert "directory" not in r["users"].get(SRC_USER, {})
