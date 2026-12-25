"""Split a pytest run across CI runners, by test file, balanced by expected run time.

    shard_tests.py plan  SELECTED|-     ->  the new runners to start, as JSON: [] (run in place), [1] ... [1, 2, 3, 4]
    shard_tests.py pick  SELECTED|-  N  ->  runner N's test ids (or files), one per line (N=1 in place)

SELECTED is the selection, one test id per line; `-` means the whole suite (every tests/**/test_*.py and *_test.py, pytest's patterns,
less $EXCLUDED). Tests stay with their file, so a module's fixtures run on one runner only.

What a test is expected to take comes from $DURATIONS: the test-impact action's `durations-file`,
{test id: seconds} as Auryn's coverage recording on main measured them (an id without its
parameter case covers every case). A test it doesn't know counts the median of those it does
(DEFAULT_SECONDS without any). `runners_for` picks the runner count with the shortest expected
testing time: in place (on the job that selected them, already set up) or 1-4 new runners, each
paying a ~40 s start-up once, in parallel, then its share of the tests split by the same weights.

$IN_PLACE=false rules out running in place (at least one new runner): the selecting job then ends
right after the selection, which matters when another job waiting on it (the bench) is the slower
path. The workflow decides; the plan's log says which mode it took and why.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys

MAX_RUNNERS = 4        # never more, however long the run
WORKERS = 2            # pytest -n on each runner: each worker runs an embedded FalkorDB (tests.yml)
STARTUP_SECONDS = 40   # what a new runner costs before its first test: a checkout and a uv sync
DEFAULT_SECONDS = 0.2  # a test's run time when no run has timed any
MIN_GAIN_SECONDS = 5   # what one more runner must take off the expected time: estimates are no finer

_PARAMS = re.compile(r"\[.*\]$")  # a parameter case: test_x[1-a] -> test_x

Weights = dict[str, tuple[float, float]]  # {file: (its tests' seconds, its longest test's seconds)}


def _split(files: Weights, n: int) -> list[list[str]]:
    """n runners' files: longest first, each to the least loaded runner (ties: the lowest number)."""
    load, out = [0.0] * n, [[] for _ in range(n)]
    for path in sorted(files, key=lambda p: (-files[p][0], p)):
        k = min(range(n), key=lambda i: (load[i], i))
        load[k] += files[path][0]
        out[k].append(path)
    return out


def _runner_seconds(files: Weights, paths: list[str]) -> float:
    """One runner's test time: its tests spread over WORKERS processes (xdist hands out single tests),
    never shorter than its longest test."""
    return max(sum(files[p][0] for p in paths) / WORKERS, max((files[p][1] for p in paths), default=0.0))


def wall_seconds(files: Weights, n: int) -> float:
    """The expected testing time on n new runners (0: in place, on the job that selected them, already
    set up, so no start-up): the slowest runner's share, plus a new runner's start-up."""
    if n == 0:
        return _runner_seconds(files, list(files))
    return STARTUP_SECONDS + max(_runner_seconds(files, part) for part in _split(files, n))


def in_place_allowed() -> bool:
    """Whether the tests may run on the job that selected them ($IN_PLACE, default yes)."""
    return os.environ.get("IN_PLACE", "true").strip().lower() != "false"


def runners_for(files: Weights, in_place: bool = True) -> int:
    """How many new runners make the testing time shortest, by the tests' weights and a runner's
    start-up: 0 (in place) to MAX_RUNNERS, never more than files. A tie goes to fewer runners. A
    selection that runs in 5 s stays in place; one held up by one long file gets no runners that
    cannot shorten it. More runners must take MIN_GAIN_SECONDS off, or the fewer win. Without
    `in_place`, the fewest is one runner (none for no files)."""
    first = 0 if in_place or not files else 1
    best, best_wall = first, wall_seconds(files, first)
    for n in range(first + 1, min(MAX_RUNNERS, len(files)) + 1):
        wall = wall_seconds(files, n)
        if wall <= best_wall - MIN_GAIN_SECONDS:  # more runners only for a real gain
            best, best_wall = n, wall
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
    return {p: [p] for p in files if re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", p) and p not in _excluded()}


def _weights(units: dict[str, list[str]], whole: bool) -> Weights:
    known = _durations()
    typical = statistics.median(known.values()) if known else DEFAULT_SECONDS
    by_file: dict[str, list[float]] = {}
    for tid, sec in known.items():
        by_file.setdefault(tid.split("::", 1)[0], []).append(sec)
    out: Weights = {}
    for path, ids in units.items():
        if whole:
            # its recorded tests' times, plus the typical time for each test function more than
            # it has recorded (new ones; a new file has none recorded)
            secs = list(by_file.get(path, ()))
            try:
                with open(path, encoding="utf-8") as f:
                    defs = len(re.findall(r"^\s*(?:async\s+)?def test_", f.read(), re.M))
            except OSError:
                defs = 0
            secs += [typical] * max(0, defs - len(secs))
            secs = secs or [typical]
        else:  # the selected ids: a test's time (its parameter cases share it), or the typical one
            cases: dict[str, int] = {}
            for i in ids:
                bare = _PARAMS.sub("", i)
                cases[bare] = cases.get(bare, 0) + 1
            secs = [known[b] if b in known else typical * n for b, n in cases.items()]
        out[path] = (sum(secs), max(secs))
    return out


def plan(selected: str) -> list[int]:
    files = _weights(_units(selected), selected == "-")
    allowed = in_place_allowed()
    n = runners_for(files, allowed)
    for k in range(0, min(MAX_RUNNERS, len(files)) + 1):  # the log says why
        note = "  <- chosen" if k == n else ("  (not allowed: IN_PLACE=false)" if k == 0 and not allowed else "")
        print(f"{'in place' if k == 0 else f'{k} runner(s)'}: ~{wall_seconds(files, k):.0f} s{note}", file=sys.stderr)
    if not allowed and files and runners_for(files, True) == 0:
        print(f"mode: {n} runner(s), not in place: the selecting job ends now, for a slower job waiting on it",
              file=sys.stderr)
    return list(range(1, n + 1))  # []: in place


def pick(selected: str, shard: int) -> list[str]:
    units = _units(selected)
    files = _weights(units, selected == "-")
    n = runners_for(files, in_place_allowed())
    if n <= 1:  # in place, or one runner: everything
        return [i for ids in units.values() for i in ids]
    parts = _split(files, n)
    paths = parts[shard - 1] if 1 <= shard <= n else []  # a runner the plan didn't start: nothing
    return [i for p in paths for i in units[p]]


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "plan":
        print(json.dumps(plan(sys.argv[2])))
    elif cmd == "pick":
        ids = pick(sys.argv[2], int(sys.argv[3]))
        if ids:  # nothing at all for an empty shard: an empty line would reach pytest as "" (everything)
            print("\n".join(ids))
    else:
        sys.exit(f"unknown command {cmd}")
