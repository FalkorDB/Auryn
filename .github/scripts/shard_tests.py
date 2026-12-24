"""Split a pytest run across CI runners, by test file, balanced.

    shard_tests.py plan  SELECTED|-  ->  prints the shard numbers to run, as JSON ([1] or [1, 2, 3, 4])
    shard_tests.py pick  SELECTED|-  N  ->  prints shard N's test ids (or files), one per line

SELECTED is the selection, one test id per line; `-` means the whole suite (every tests/**/test_*.py,
less $EXCLUDED). Tests stay with their file, so a module's fixtures run on one runner only. A file
weighs its selected ids, or for the whole suite its `def test_` count: a stand-in for its run time
that keeps the shards near even. Small selections run on one runner: a second one's start-up (a
checkout and a uv sync, ~40 s) would cost more than it saves: `runners_for` says how many.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

MAX_RUNNERS = 4        # never more, however many tests
TESTS_PER_RUNNER = 300  # what one runner takes before a second one pays for its start-up


def runners_for(tests: int) -> int:
    """How many runners `tests` tests need: one per TESTS_PER_RUNNER started, at least 1, at most
    MAX_RUNNERS (up to 300 -> 1, 301-600 -> 2, 601-900 -> 3, more -> 4)."""
    return max(1, min(MAX_RUNNERS, -(-tests // TESTS_PER_RUNNER)))


def _excluded() -> set[str]:
    return set(os.environ.get("EXCLUDED", "").split())


def _units(selected: str) -> dict[str, list[str]]:
    """{file: the ids (or the file itself) to pass pytest}."""
    if selected != "-":
        units: dict[str, list[str]] = {}
        with open(selected, encoding="utf-8") as f:
            for line in f:
                tid = line.rstrip("\n")
                if tid:
                    units.setdefault(tid.split("::", 1)[0], []).append(tid)
        return units
    files = subprocess.run(["git", "ls-files", "-z", "tests"], capture_output=True, check=True,
                           text=True).stdout.split("\0")
    out = {}
    for path in files:
        if re.search(r"(^|/)test_[^/]*\.py$", path) and path not in _excluded():
            out[path] = [path]
    return out


def _weight(path: str, ids: list[str], whole: bool) -> int:
    if not whole:
        return len(ids)
    try:
        with open(path, encoding="utf-8") as f:
            return max(1, len(re.findall(r"^\s*(?:async\s+)?def test_", f.read(), re.M)))
    except OSError:
        return 1


def plan(selected: str) -> list[int]:
    units = _units(selected)
    whole = selected == "-"
    tests = sum(_weight(p, ids, whole) for p, ids in units.items())
    return list(range(1, min(runners_for(tests), len(units)) + 1)) or [1]  # no more runners than files


def pick(selected: str, shard: int) -> list[str]:
    units = _units(selected)
    shards = plan(selected)
    if len(shards) == 1:
        return [i for ids in units.values() for i in ids]
    whole = selected == "-"
    # longest first, each to the lightest shard (ties: the lowest number): the same on every runner
    load = [0] * len(shards)
    mine: list[str] = []
    for path in sorted(units, key=lambda p: (-_weight(p, units[p], whole), p)):
        k = min(range(len(shards)), key=lambda i: (load[i], i))
        load[k] += _weight(path, units[path], whole)
        if k + 1 == shard:
            mine.extend(units[path])
    return mine


if __name__ == "__main__":
    cmd, sel = sys.argv[1], sys.argv[2]
    if cmd == "plan":
        print(json.dumps(plan(sel)))
    elif cmd == "pick":
        ids = pick(sel, int(sys.argv[3]))
        if ids:  # nothing at all for an empty shard: an empty line would reach pytest as "" (everything)
            print("\n".join(ids))
    else:
        sys.exit(f"unknown command {cmd}")
