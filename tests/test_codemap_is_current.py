"""docs/CODEMAP.md lists every root module, so a fresh session (or a context reset) can find any of them. A new or
renamed module fails this until `python3 scripts/codemap.py` is re-run."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_every_root_module_is_in_the_code_map():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "codemap.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr + "\nRe-run: python3 scripts/codemap.py"
