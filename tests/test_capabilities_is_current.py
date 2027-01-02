"""docs/CAPABILITIES.md lists every page, endpoint, CLI flag and setting, so a context reset finds what Bitport can
already do instead of building it again. A new route, flag, setting or page fails this until
`python3 scripts/capabilities.py` is re-run."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_capabilities_file_is_current():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "capabilities.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr + "\nRe-run: python3 scripts/capabilities.py"
