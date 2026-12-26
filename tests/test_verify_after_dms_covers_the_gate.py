"""Lesson 118: the check that runs after Google's import left out "directory", which the parity gate requires, so every
user read NOT_VERIFIED and no migration reached PARITY without a hand-run check (infinexcreation.com, 26 Dec 2026)."""
import pytest

pytest.importorskip("fastapi")


def test_the_post_import_check_covers_every_service_the_gate_requires():
    import api_server
    import parity_gate
    checked = set(api_server.VERIFY_AFTER_DMS_SERVICES.split(","))
    assert set(parity_gate.SERVICES) - {"chat"} <= checked, set(parity_gate.SERVICES) - checked
