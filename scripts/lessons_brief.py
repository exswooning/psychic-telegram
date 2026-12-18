"""SessionStart: the lessons in docs/tasks/lessons.md not yet automatic or not yet deployed, one line each."""
import pathlib
import sys

PATH = pathlib.Path(__file__).resolve().parents[1] / "docs" / "tasks" / "lessons.md"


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
        if row.get("Automatic") != "Y" or row.get("Deployed") != "Y":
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
