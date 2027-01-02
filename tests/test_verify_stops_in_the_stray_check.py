"""Lesson 15: the automatic verify's Drive stray check ignored Stop for 12 minutes and had to be killed. The target
inventory it walks now asks for Stop before each page, as the compare loop does before each file."""
import pytest

import resilience
import verify_sample
from verify_sample import VerificationCancelled, Verifier


def test_the_target_inventory_stops_before_its_next_page(monkeypatch):
    monkeypatch.setattr(resilience, "shutdown_requested", lambda: True)
    v = Verifier.__new__(Verifier)       # nothing else is touched before the stop check
    with pytest.raises(VerificationCancelled):
        next(iter(v._target_files_iter(object())))


def test_no_stop_means_the_inventory_reads_on(monkeypatch):
    monkeypatch.setattr(resilience, "shutdown_requested", lambda: False)
    v = Verifier.__new__(Verifier)
    with pytest.raises(AttributeError):  # it got past the stop check to its first Google read
        next(iter(v._target_files_iter(object())))
