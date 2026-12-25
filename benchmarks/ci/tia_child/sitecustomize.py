"""Imported at startup by every Python process the benchmark's tia_collect stage starts (this directory
is on their PYTHONPATH). Under cachegrind (run.py runs that stage with --trace-children=yes and
instrumentation off), switches instrumentation on for this process: what Auryn's test runs cost --
pytest with coverage, Auryn's plugins, the coverage reader -- counted apart from the stage's own
process. A no-op everywhere else.

Also the entry point of stage_cov.py's line recorder (bench_cov.py, beside this file), in every
Python process of a stage it records: on only when BENCH_COV_DIR is set."""

import os

_lib = os.environ.get("BENCH_CHILD_VGMARK")
if _lib:
    import atexit
    import ctypes

    _vg = ctypes.CDLL(_lib)
    _vg.bench_start()
    atexit.register(_vg.bench_stop)

if os.environ.get("BENCH_COV_DIR"):
    import bench_cov

    bench_cov.start()
