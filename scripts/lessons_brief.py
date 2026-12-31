"""SessionStart: the lessons in docs/tasks/lessons.md not yet automatic or not yet deployed, one line each."""
import pathlib
import re
import sys

PATH = pathlib.Path(__file__).resolve().parents[1] / "docs" / "tasks" / "lessons.md"


def _yes(cell) -> bool:
    """'Y', 'yes', or either with a note ('Y (the retry skips dms_stuck)'): the note says how, not whether."""
    return bool(re.match(r"(?i)(y|yes)\b", (cell or "").strip()))


def _deployed(cell) -> bool:
    """Yes, the day it went live ("30 Dec 09:35Z", "page 31 Dec 05:49Z"), or nothing to deploy ("-", "tests only")."""
    return _yes(cell) or bool(re.match(r"(page )?\d{1,2} [A-Z][a-z]{2}\b|-|tests only", (cell or "").strip()))


def open_lessons(text: str) -> list[str]:
    rows, header = [], None
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("|") or set("".join(cells)) <= set("-: "):
            continue
        if header is None:
            if "Automatic" in cells and "Deployed" in cells:
                header = cells
            continue
        row = dict(zip(header, cells))
        if not (_yes(row.get("Automatic")) and _deployed(row.get("Deployed"))):
            rows.append(f"#{row.get('#')} {row.get('Issue', '')[:90]} -> {row.get('Next step', '')[:110]}")
    return rows


if __name__ == "__main__":
    try:
        rows = open_lessons(PATH.read_text(encoding="utf-8"))
    except OSError:
        sys.exit(0)
    if rows:
        print(f"LESSONS not yet automatic/deployed ({len(rows)}; docs/tasks/lessons.md -- every run makes Bitport better):")
        print("\n".join("- " + r for r in rows))
