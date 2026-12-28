"""pytest plugin for the benchmark's tia_collect stage (loaded through PYTEST_ADDOPTS): counts the
tests this pytest process runs, appended to $BENCH_TEST_RUNS when it ends."""

import os

_runs = 0


def pytest_runtest_call(item):
    global _runs
    _runs += 1


def pytest_unconfigure(config):
    path = os.environ.get("BENCH_TEST_RUNS")
    if path and _runs:
        with open(path, "a") as fh:
            fh.write(f"{_runs}\n")
