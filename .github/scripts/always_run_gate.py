#!/usr/bin/env python3
"""Fail when the Auryn that records this repository's coverage would mark its database tests "always run".

CI records with a *released* Auryn, the one the test-impact action pins, not with this checkout's. A test
that starts a process Auryn can't account for is marked, and then runs on every pull request. When the
embedded database's helper (embedded_watchdog.py) and the pinned Auryn's rule for it disagree, that is every
test with a database (#1429: 3,129 of 7,329). This records a few of them, as they are in this checkout, with
the pinned Auryn, and counts the marks. The graph isn't touched (`coverage collect --save`).

    always_run_gate.py AURYN TEST_FILE [TEST_FILE ...]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_SHARE = 0.1  # a test that really starts a process Auryn can't measure may be among them


def verdict(recording: dict) -> tuple[bool, str]:
    """(passed, why) of a saved recording."""
    listed, marked = recording.get("listed") or [], recording.get("unrecorded") or []
    if not listed:
        return False, "the recording listed no test: nothing was checked"
    line = f"{len(marked)} of {len(listed)} database tests would run on every pull request"
    if len(marked) <= MAX_SHARE * len(listed):
        return True, line
    return False, (f"{line}: the pinned Auryn can't account for a process they start. If this change touches what "
                   "the embedded database starts, or how Auryn recognises it, release an Auryn that knows the new "
                   f"form and pin it first. E.g. {', '.join(sorted(map(str, marked))[:3])}")


def main(auryn: str, files: list[str]) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "recording"
        env = {**os.environ, "AURYN_HOME": str(Path(tmp) / "home"),
               "PYTEST_ADDOPTS": " ".join([os.environ.get("PYTEST_ADDOPTS", ""), *files]).strip()}
        rc = subprocess.run([auryn, "coverage", "collect", "--path", ".", "--graph-name", "always_run_gate",
                             "--runner", "pytest", "--save", str(out)], env=env, timeout=600).returncode
        saved = out / "auryn-recording.json"
        if rc or not saved.is_file():
            print(f"::error::The pinned Auryn couldn't record {' '.join(files)} (exit code {rc})")
            return 1
        ok, why = verdict(json.loads(saved.read_text()))
    print(why if ok else f"::error::{why}")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2:]))
