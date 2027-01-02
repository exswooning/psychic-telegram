"""A run checks that the key may read the source before it writes anything. That the old administrator has no Drive of their own
(any more) is no refusal: an ended subscription takes one service after the other, and what Google still gives out has to go on
being migrated (lesson 325)."""
from types import SimpleNamespace

import pytest

import main
from tests.fakes import NO_SUCH, http_error


class _Auth:
    def __init__(self, exc=None):
        self.exc, self.asked = exc, []

    def api(self, side, name, user):
        self.asked.append((side, name, user))
        outer = self

        class _Req:
            def execute(self):
                if outer.exc:
                    raise outer.exc
                return {"user": {"emailAddress": user}}
        return SimpleNamespace(about=lambda: SimpleNamespace(get=lambda **k: _Req()))


def _settings(**kw):
    return SimpleNamespace(source_admin="info@src", dry_run=False, **kw)


def test_an_administrator_without_a_drive_stops_nothing(capsys):
    main._gate_on_source(_Auth(http_error(*NO_SUCH["drive"])), _settings())
    assert "SOURCE CHECK: info@src has no Drive in the old Workspace" in capsys.readouterr().out


def test_a_tenant_wide_401_stops_the_run(capsys):
    auth = _Auth(RuntimeError('<HttpError 401 ... "Invalid Credentials">'))
    with pytest.raises(SystemExit) as e:
        main._gate_on_source(auth, _settings())
    assert e.value.code == 2
    assert "SOURCE REFUSED" in capsys.readouterr().out
    assert auth.asked == [("source", "drive", "info@src")]


def test_any_other_error_lets_the_run_start(capsys):
    main._gate_on_source(_Auth(TimeoutError("read timed out")), _settings())
    assert "SOURCE REFUSED" not in capsys.readouterr().out


def test_a_healthy_source_says_so(capsys):
    main._gate_on_source(_Auth(), _settings())
    assert "SOURCE CHECK" in capsys.readouterr().out


def test_dry_run_and_no_admin_skip_the_check():
    auth = _Auth(RuntimeError("HttpError 401"))
    main._gate_on_source(auth, SimpleNamespace(source_admin="info@src", dry_run=True))
    main._gate_on_source(auth, SimpleNamespace(source_admin="", dry_run=False))
    assert auth.asked == []
