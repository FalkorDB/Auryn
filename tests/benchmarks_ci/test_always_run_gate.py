"""The gate on tests the pinned Auryn would run on every pull request (.github/scripts/always_run_gate.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "always_run_gate.py"
_spec = importlib.util.spec_from_file_location("always_run_gate", _PATH)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

TESTS = [f"tests/core/test_db.py::test_{i}" for i in range(84)]


@pytest.mark.parametrize("marked, passes", [([], True), (TESTS[:8], True), (TESTS[:9], False), (TESTS[:82], False)])
def test_it_fails_when_more_than_a_tenth_always_run(marked, passes):
    ok, why = gate.verdict({"listed": TESTS, "unrecorded": marked})
    assert ok is passes
    assert f"{len(marked)} of 84" in why


def test_a_recording_with_no_mark_at_all_passes():
    assert gate.verdict({"listed": TESTS})[0]  # Auryn leaves the key out when nothing is marked


def test_a_recording_of_nothing_fails():
    assert not gate.verdict({"listed": [], "unrecorded": []})[0]
