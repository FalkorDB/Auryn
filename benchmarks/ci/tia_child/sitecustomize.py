"""Imported at startup by every Python process the benchmark's tia_collect stage starts (this directory
is on their PYTHONPATH). Under cachegrind (run.py runs that stage with --trace-children=yes and
instrumentation off), switches instrumentation on for this process: what Auryn's test runs cost --
pytest with coverage, Auryn's plugins, the coverage reader -- counted apart from the stage's own
process. A no-op everywhere else."""

import os

_lib = os.environ.get("BENCH_CHILD_VGMARK")
if _lib:
    import atexit
    import ctypes

    _vg = ctypes.CDLL(_lib)
    _vg.bench_start()
    atexit.register(_vg.bench_stop)
