"""Whether an item is gone is Google's status, never three digits somewhere in an error's text. Google's errors name the
item, so a refusal (403) or a fault at Google (503) about an id like 1Ab404Cd read as "deleted" (lesson 261)."""
import ast
import glob
import os
import re
from types import SimpleNamespace

import pytest

import drive_engine
import repair
import tasks_engine
from resilience import PermanentAPIError, RetryBudgetExceeded
from tests.fakes import http_error
from verification_reads import status_of

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ID = "1Ab404Cd409Ef400Gh403Ij500"
GONE = PermanentAPIError(f"HTTP 404 (notFound): {http_error(404, 'notFound', f'File not found: {ID}.')}")
REFUSED = PermanentAPIError(f"HTTP 403 (forbidden): {http_error(403, 'forbidden', f'No access to {ID}.')}")
DOWN = RetryBudgetExceeded(f"exhausted 6 retries on HTTP 503 (backendError): no answer about {ID}", status=503)


class Google:
    """Every read of every kind ends in this one error."""

    def __init__(self, error):
        self.error = error

    def __getattr__(self, _name):
        return lambda **_kw: self

    def execute(self):
        raise self.error


@pytest.mark.parametrize("error, gone", [(GONE, True), (REFUSED, False), (DOWN, False)], ids=["gone", "refused", "down"])
def test_only_googles_404_reads_as_gone(error, gone):
    google = Google(error)
    me = SimpleNamespace(src=google, tgt=google, _retry=lambda fn, **_kw: fn(), limiter=SimpleNamespace(acquire=lambda: None))
    assert ID in str(error)
    assert repair._cannot_open(me, ID) is gone      # a failure on record would be closed as "the old file is gone"
    assert drive_engine.DriveMigrator._gone(me, ID) is gone      # what is new would land outside its folder
    assert tasks_engine.TasksMigrator._list_is_gone(me, ID) is gone      # the list would be made a second time


@pytest.mark.parametrize("text, status", [
    (f"HTTP 404 (notFound): File not found: {ID}.", 404), (f"<HttpError 403 when requesting https://x/files/{ID}>", 403),
    (f"exhausted 6 retries on HTTP 503 (backendError): {ID}", 503),
    (f"exhausted 6 retries on HTTP 403 (userRateLimitExceeded): {ID}", 429),      # "slow down" refuses nothing (lesson 310)
    (f"HTTP 403 (storageQuotaExceeded): {ID}", 403), (f"Unresolved Drive link mapping: {ID}", None), (None, None)])
def test_a_text_on_record_reads_like_the_error_itself(text, status):
    assert status_of(text) == status


def _bare_numbers(source: str) -> list[int]:
    """The lines that look for a lone status number inside a text."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        words = ([node.left] if isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn))
                 else getattr(node.iter, "elts", []) if isinstance(node, ast.comprehension) else [])
        hits += [w.lineno for w in words if isinstance(w, ast.Constant) and re.fullmatch(r"[45]\d\d", str(w.value))
                 and isinstance(w.value, str)]
    return hits


def test_no_module_looks_for_a_bare_number():
    assert _bare_numbers('"404" in str(exc)\n"409" not in text\nany(c in t for c in ("429", "x"))\n" 503 " in t') == [1, 2, 3]
    files = [f for folder in ("", "data-generator", "scripts", "scripts/ops", "monitor")
             for f in glob.glob(os.path.join(ROOT, folder, "*.py"))]
    found = {f"{os.path.relpath(f, ROOT)}:{n}" for f in files for n in _bare_numbers(open(f, encoding="utf-8").read())}
    found = {f for f in found if not f.startswith("admin_console_apps.py:")}      # the title of a page, no error
    assert len(files) > 150 and not found, f"ask verification_reads.status_of(exc) instead: {sorted(found)}"
