"""An adminless source is ready when someone has signed in, not when an admin is set."""
import json
from types import SimpleNamespace

import readiness


def test_adminless_source_is_ready_on_a_sign_in(tmp_path):
    s = SimpleNamespace(source_domain="src.example", source_admin="", source_auth="user", user_token_dir=str(tmp_path))
    out = readiness.check(s, "source", "migrate", gate=True)
    assert out["ready"] is False and "nobody has signed in" in out["checks"][-1]["detail"]
    (tmp_path / "ann@src.example.json").write_text(json.dumps({}))
    (tmp_path / "x@other.example.json").write_text(json.dumps({}))
    out = readiness.check(s, "source", "migrate", gate=True)
    assert out["ready"] is True and out["checks"][-1]["detail"] == "1 signed in"
