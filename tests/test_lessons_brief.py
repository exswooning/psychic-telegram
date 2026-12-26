"""The SessionStart brief lists every lesson not yet automatic or not yet deployed, and only those."""
import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location("lessons_brief", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "lessons_brief.py")
lb = importlib.util.module_from_spec(spec); spec.loader.exec_module(lb)

TABLE = """
| # | Issue | Automatic | Deployed | Next step |
|---|---|---|---|---|
| 1 | done | Y | Y | - |
| 2 | half | N | Y | wire it |
| 3 | new | Y | N | deploy |
"""


def test_only_open_lessons_are_listed():
    rows = lb.open_lessons(TABLE)
    assert len(rows) == 2 and rows[0].startswith("#2 half") and rows[1].startswith("#3 new")


def test_the_real_file_parses():
    assert lb.open_lessons(lb.PATH.read_text(encoding="utf-8"))


def test_a_yes_with_a_note_is_done():
    """34 fixed-and-deployed rows read open because their cell said 'Y (how)' (24 Dec 2026)."""
    rows = lb.open_lessons(TABLE.replace("| 1 | done | Y | Y |", "| 1 | done | Y (the retry skips it) | yes, 24 Dec |")
                           .replace("| 2 | half | N |", "| 2 | half | No (later) |"))
    assert [r[:2] for r in rows] == ["#2", "#3"]
