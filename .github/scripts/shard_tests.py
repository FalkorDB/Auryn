"""Split a pytest run across CI runners, by test file, balanced by expected run time.

    shard_tests.py plan  SELECTED|-     ->  the new runners to start, as JSON: [] (run in place), [1] ... [1, 2, 3, 4]
    shard_tests.py pick  SELECTED|-  N  ->  runner N's test ids (or files), one per line (N=1 in place)
    shard_tests.py durations JUNIT.xml  ->  {test id: seconds} as JSON, from a pytest run's JUnit report

SELECTED is the selection, one test id per line; `-` means the whole suite (every tests/**/test_*.py,
less $EXCLUDED). Tests stay with their file, so a module's fixtures run on one runner only.

What a test is expected to take comes from $DURATIONS (the `durations` JSON of main's last full run,
kept in the Actions cache), or for a test it doesn't know, the median of those it does
(DEFAULT_SECONDS without any). `runners_for` weighs running them in place, on the runner that
selected them, against starting runners (each pays a ~40 s start-up once, in parallel), and takes
the fastest.
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import subprocess
import sys
import xml.etree.ElementTree as ET

MAX_RUNNERS = 4        # never more, however long the run
WORKERS = 2            # pytest -n on each runner: each worker runs an embedded FalkorDB (tests.yml)
STARTUP_SECONDS = 40   # what a new runner costs before its first test: a checkout and a uv sync
WORTH_SECONDS = 10     # what one more runner must save to be started
DEFAULT_SECONDS = 0.2  # a test's run time when no run has timed any


def runners_for(seconds: float) -> int:
    """How many NEW runners tests expected to take `seconds` (in one process) should get: 0 runs them
    in place, on the runner that selected them (no start-up to pay). Each option's wall time:
    in place, seconds / WORKERS; on n runners, STARTUP_SECONDS + seconds / (WORKERS * n). The
    fastest wins, at most MAX_RUNNERS, and each runner beyond the first option must save
    WORTH_SECONDS: 5 s of tests run in place, never on a runner that takes 40 s to start."""
    def wall(n: int) -> float:
        return seconds / WORKERS if n == 0 else STARTUP_SECONDS + seconds / (WORKERS * n)
    best = 0
    for n in range(1, MAX_RUNNERS + 1):
        if wall(n) + WORTH_SECONDS <= wall(best):
            best = n
    return best


def _excluded() -> set[str]:
    return set(os.environ.get("EXCLUDED", "").split())


def _durations() -> dict[str, float]:
    path = os.environ.get("DURATIONS", "")
    try:
        with open(path, encoding="utf-8") as f:
            return {k: float(v) for k, v in json.load(f).items()}
    except (OSError, ValueError, AttributeError):
        return {}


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
    return {p: [p] for p in files if re.search(r"(^|/)test_[^/]*\.py$", p) and p not in _excluded()}


def _seconds(units: dict[str, list[str]], whole: bool) -> dict[str, float]:
    """{file: its tests' expected run time}."""
    known = _durations()
    typical = statistics.median(known.values()) if known else DEFAULT_SECONDS
    by_file: dict[str, float] = {}
    for tid, s in known.items():
        by_file[tid.split("::", 1)[0]] = by_file.get(tid.split("::", 1)[0], 0.0) + s
    out = {}
    for path, ids in units.items():
        if whole:
            if path in by_file:
                out[path] = by_file[path]
            else:  # never timed (a new file): its test functions at the typical time
                try:
                    with open(path, encoding="utf-8") as f:
                        n = len(re.findall(r"^\s*(?:async\s+)?def test_", f.read(), re.M))
                except OSError:
                    n = 1
                out[path] = max(1, n) * typical
        else:
            # a selected id: its time; a parameter case not timed: its siblings' typical one
            out[path] = sum(known.get(i, typical) for i in ids)
    return out


def plan(selected: str) -> list[int]:
    units = _units(selected)
    secs = _seconds(units, selected == "-")
    n = min(runners_for(sum(secs.values())), max(1, len(units)))
    return list(range(1, n + 1))  # [] : run in place


def pick(selected: str, shard: int) -> list[str]:
    units = _units(selected)
    secs = _seconds(units, selected == "-")
    n = min(runners_for(sum(secs.values())), max(1, len(units)))
    if n <= 1:  # in place, or one runner: everything
        return [i for ids in units.values() for i in ids]
    # longest first, each to the least loaded runner (ties: the lowest number): the same on every runner
    load = [0.0] * n
    mine: list[str] = []
    for path in sorted(units, key=lambda p: (-secs[p], p)):
        k = min(range(n), key=lambda i: (load[i], i))
        load[k] += secs[path]
        if k + 1 == shard:
            mine.extend(units[path])
    return mine


def durations(junit: str) -> dict[str, float]:
    """{pytest id: seconds} from a JUnit report written with `-o junit_family=xunit1` (which names
    each test's file). A parametrized test's cases each keep their own id."""
    out: dict[str, float] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        path, cls, name = case.get("file"), case.get("classname", ""), case.get("name")
        if not path or not name or not path.endswith(".py"):
            continue
        module = path[:-3].replace("/", ".")
        rest = cls[len(module) + 1:] if cls.startswith(module + ".") else ""
        tid = "::".join([path, *(rest.split(".") if rest else []), name])
        out[tid] = round(out.get(tid, 0.0) + float(case.get("time") or 0), 3)
    return out


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "plan":
        print(json.dumps(plan(sys.argv[2])))
    elif cmd == "pick":
        ids = pick(sys.argv[2], int(sys.argv[3]))
        if ids:  # nothing at all for an empty shard: an empty line would reach pytest as "" (everything)
            print("\n".join(ids))
    elif cmd == "durations":
        print(json.dumps(durations(sys.argv[2]), sort_keys=True))
    else:
        sys.exit(f"unknown command {cmd}")
