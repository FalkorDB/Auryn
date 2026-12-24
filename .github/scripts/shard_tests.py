"""Split a pytest run across CI runners, by test file, balanced by expected run time.

    shard_tests.py plan  SELECTED|-     ->  the shard numbers to run, as JSON ([1] ... [1, 2, 3, 4])
    shard_tests.py pick  SELECTED|-  N  ->  shard N's test ids (or files), one per line
    shard_tests.py durations JUNIT.xml  ->  {test id: seconds} as JSON, from a pytest run's JUnit report

SELECTED is the selection, one test id per line; `-` means the whole suite (every tests/**/test_*.py,
less $EXCLUDED). Tests stay with their file, so a module's fixtures run on one runner only.

What a test is expected to take comes from $DURATIONS (the `durations` JSON of main's last full run,
kept in the Actions cache), or for a test it doesn't know, the median of those it does
(DEFAULT_SECONDS without any). `runners_for` turns the total into a runner count: enough that each
runner's share takes about TARGET_SECONDS on its WORKERS processes, at most MAX_RUNNERS. A second
runner costs its start-up (a checkout and a uv sync, ~40 s) once, in parallel, so it pays as soon as
it takes more than that off the longest share.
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
TARGET_SECONDS = 20    # what each runner's tests should take
DEFAULT_SECONDS = 0.2  # a test's run time when no run has timed any


def runners_for(seconds: float) -> int:
    """How many runners tests expected to take `seconds` (one process) need: each runner's share should
    take about TARGET_SECONDS on its WORKERS processes. At least 1, at most MAX_RUNNERS."""
    return max(1, min(MAX_RUNNERS, math.ceil(seconds / (WORKERS * TARGET_SECONDS))))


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
    return list(range(1, min(runners_for(sum(secs.values())), max(1, len(units))) + 1))


def pick(selected: str, shard: int) -> list[str]:
    units = _units(selected)
    secs = _seconds(units, selected == "-")
    n = min(runners_for(sum(secs.values())), max(1, len(units)))
    if n == 1:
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
