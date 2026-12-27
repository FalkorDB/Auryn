"""The lines of Auryn's own code one benchmark stage runs, for stage_cov.py (test-impact analysis of the
bench: which stages a change can move).

Loaded by sitecustomize.py into every Python process stage_cov.py starts when BENCH_COV_DIR is set:
the stage's process (harness.py) and the processes it starts (the hook process of `startup`, the
test runs and the coverage reader of `tia_collect`). Records with `sys.monitoring` (Python 3.12+),
under its own tool id, so it runs beside coverage.py's tracer in the test runs. Only files under
BENCH_COV_ROOT (the checkout's packages/) are kept, plus the copy of Auryn's coverage reader the
collect runs (`auryn_covread.py`, kept as its source file).

What counts is the stage's measured window only, as cachegrind's count does: the harness switches
recording on and off around it (`patch`, installed through BENCH_PRELUDE); a child process records
from its start when it begins inside the window (BENCH_COV_STAGE, set while it is open). Each process
writes its lines to a file of its own in BENCH_COV_DIR when it exits.
"""

from __future__ import annotations

import os
import sys

_READER_COPY = "auryn_covread.py"  # test_collect._READER: a copy of auryn/core/coverage_reader.py
_TOOL_IDS = (4, 3)  # free ones: 0 debugger, 1 coverage.py, 2 profiler, 5 optimizer
_files: dict[str, set[int]] = {}
_tool: int | None = None


def _keep(filename: str, root: str) -> bool:
    return filename.startswith(root) or os.path.basename(filename) == _READER_COPY


def start() -> None:
    """Set the recorder up in this process; it records at once when a stage is open (a child)."""
    global _tool
    out_dir, root = os.environ.get("BENCH_COV_DIR"), os.environ.get("BENCH_COV_ROOT")
    mon = getattr(sys, "monitoring", None)
    if not out_dir or not root or mon is None or _tool is not None:
        return
    root = os.path.realpath(root) + os.sep
    for tool in _TOOL_IDS:
        try:
            mon.use_tool_id(tool, "auryn-bench-cov")
        except ValueError:  # taken
            continue
        _tool = tool
        break
    else:
        return
    disable = mon.DISABLE
    kept: dict[str, str | None] = {}  # co_filename -> its real path when kept, else None

    def line(code, lineno):
        fn = code.co_filename
        if fn not in kept:
            real = os.path.realpath(fn)
            kept[fn] = real if _keep(real, root) else None
        if kept[fn]:
            _files.setdefault(kept[fn], set()).add(lineno)
        return disable  # each line once per window: restart_events() re-arms them all

    mon.register_callback(_tool, mon.events.LINE, line)
    if os.environ.get("BENCH_COV_STAGE"):
        switch(True)

    import atexit

    atexit.register(_dump, out_dir)


def switch(on: bool) -> None:
    """Open (True) or close the stage's window; processes started while it is open record too."""
    if _tool is None:
        return
    mon = sys.monitoring
    if on:
        os.environ["BENCH_COV_STAGE"] = "1"
        mon.restart_events()
        mon.set_events(_tool, mon.events.LINE)
    else:
        os.environ.pop("BENCH_COV_STAGE", None)
        mon.set_events(_tool, 0)


def patch(harness) -> None:
    """Record harness.py's measured window: its cachegrind switch becomes this one."""
    harness._Marks.start = lambda self, stage: switch(True)
    harness._Marks.stop = lambda self, stage: switch(False)


def _dump(out_dir: str) -> None:
    import json

    root = os.path.realpath(os.environ["BENCH_COV_ROOT"]) + os.sep
    data = {}
    for fn, lines in _files.items():
        if os.path.basename(fn) == _READER_COPY:
            fn = os.path.join(root, "core", "src", "auryn", "core", "coverage_reader.py")
        data.setdefault(fn, set()).update(lines)
    # pid and a random part: a pid the system reuses must not overwrite an earlier process's file
    with open(os.path.join(out_dir, f"{os.getpid()}-{os.urandom(4).hex()}.json"), "w") as fh:
        json.dump({f: sorted(ls) for f, ls in data.items()}, fh)


if __name__ == "bench_prelude":  # this file as harness.py's BENCH_PRELUDE: run in its process, before any stage
    import bench_cov as _recorder  # the instance sitecustomize started

    _recorder.patch(sys.modules["__main__"])
