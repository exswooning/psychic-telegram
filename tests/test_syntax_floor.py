"""Bitport's floor is Python 3.10 (install_node.sh; a fresh install.sh on Ubuntu 22.04 builds 3.10), but it is developed
on 3.14, whose parser accepts newer syntax without a word. regression.py once nested a quote inside an f-string that
only 3.12+ parses (lessons.md row 96); a node on 3.10 could not import it. Python cannot be told to parse as an older
version (ast's feature_version does not cover f-strings), so this checks that class by tokens, and compiles everything
with the oldest interpreter this machine has."""
import glob
import io
import os
import shutil
import subprocess
import sys
import tokenize

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sources():
    out = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    return [os.path.join(ROOT, p) for p in out] or glob.glob(os.path.join(ROOT, "*.py"))


def _quote(tok_string: str) -> str:
    body = tok_string.lstrip("rRbBfFuUtT")
    return body[:3] if body[:3] in ('"""', "'''") else body[:1]


def reused_quotes(src: str) -> list[int]:
    """Lines where a string inside an f-string's {...} uses that f-string's own quote (Python 3.12+ only)."""
    bad, stack = [], []          # quote of each open f-string
    if not hasattr(tokenize, "FSTRING_START"):
        return bad
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.FSTRING_START:
            q = _quote(tok.string)
            if any(q[0] == outer[0] for outer in stack):
                bad.append(tok.start[0])
            stack.append(q)
        elif tok.type == tokenize.FSTRING_END and stack:
            stack.pop()
        elif tok.type == tokenize.STRING and stack and any(_quote(tok.string)[0] == o[0] for o in stack):
            bad.append(tok.start[0])
    return bad


def test_the_checker_catches_the_regression_py_line():
    assert reused_quotes("x = f\"{'' if a else f' in {b['s']:.0f}'}\"\n")
    assert not reused_quotes("x = f\"{'' if a else ' in %.0f' % (b['s'])}\"\n")


def test_no_string_inside_an_f_string_reuses_its_quote():
    found = []
    for path in _sources():
        try:
            src = open(path, encoding="utf-8").read()
            found += [f"{os.path.relpath(path, ROOT)}:{n}" for n in reused_quotes(src)]
        except (SyntaxError, tokenize.TokenError, UnicodeDecodeError):
            continue
    assert not found, "only Python 3.12+ parses these (floor is 3.10): " + ", ".join(found)


def test_everything_compiles_with_the_oldest_python_here():
    older = next((p for v in ("3.10", "3.11", "3.12", "3.13") if (p := shutil.which(f"python{v}"))
                  and v != f"{sys.version_info[0]}.{sys.version_info[1]}"), None)
    if older is None:
        pytest.skip("no older Python on this machine")
    code = ("import sys, ast\nbad=[]\nfor p in sys.argv[1:]:\n    try: ast.parse(open(p, encoding='utf-8').read(), p)\n"
            "    except SyntaxError as e: bad.append(f'{p}:{e.lineno} {e.msg}')\nprint('\\n'.join(bad)); sys.exit(1 if bad else 0)")
    r = subprocess.run([older, "-c", code, *_sources()], capture_output=True, text=True)
    assert r.returncode == 0, f"{older} cannot parse:\n{r.stdout}{r.stderr}"
