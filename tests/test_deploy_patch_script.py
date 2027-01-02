"""Lesson 121: the hand-typed deploy's idle check piped Python into grep, so its refusal was lost and the API restarted
under a live verify (l3novo, 26 Dec 2026). scripts/ops/deploy_patch.sh does it once, right."""
import os
import re
import subprocess

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(HERE, "scripts", "ops", "deploy_patch.sh")


def test_it_parses_and_fails_on_any_error():
    subprocess.run(["bash", "-n", SCRIPT], check=True)
    text = open(SCRIPT).read()
    assert text.count("set -euo pipefail") == 2           # the Mac half and the box half


def test_the_idle_refusal_is_pythons_own_exit_code_never_a_pipe():
    text = open(SCRIPT).read()
    line = next(l for l in text.splitlines() if "list_active()" in l)
    assert line.lstrip().startswith("if ! ") and "|" not in line.split("'")[-1], line
    assert re.search(r"REFUSED: a job is active; nothing changed\"; exit 2", text)
