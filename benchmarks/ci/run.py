"""Measure one Auryn install: every harness stage, natively and under cachegrind, plus CLI startup.

    python benchmarks/ci/run.py --python PATH/TO/venv/bin/python --corpus DIR --out result.json

`--python` is the interpreter whose installed Auryn is measured (the PR's or the base commit's);
this script itself can run under any Python 3.10+. Instruction counts need valgrind and a C
compiler (Linux; CI installs both). Without them -- e.g. on macOS -- the run still produces every
other metric and marks the instruction metrics as unavailable, so `compare.py` skips them.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGES = ("ingest_cold", "resync_noop", "resync_edit", "queries")  # mirrors harness.STAGES
_PREVIOUS = dict(zip(STAGES[1:], STAGES[:-1]))  # each stage starts from the one before's snapshot
# The startup probe: what an agent pays on EVERY tool call, since the PreToolUse hook is a fresh
# `auryn` process each time. A Grep that names nothing in any graph -- the common case.
_HOOK_EVENT = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Grep",
                          "tool_input": {"pattern": "no_such_symbol_anywhere"}, "cwd": "/"})
_HOOK_CODE = "import sys; sys.argv = ['auryn', 'hook', 'pre-tool-use']; from auryn.cli import cli; cli()"


def _env(home: Path, workdir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        PYTHONHASHSEED="0",          # fixed dict/set iteration order
        AURYN_PARSE_WORKERS="1",     # no parse pool: one process, one deterministic schedule
        AURYN_AUTO_INSTALL="0",
        AURYN_EMBED="0",
        AURYN_TELEMETRY="0",
        AURYN_HOME=str(home),
        BENCH_WORKDIR=str(workdir),
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def _build_vgmark(out_dir: Path) -> Path | None:
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc or not shutil.which("valgrind"):
        return None
    lib = out_dir / "vgmark.so"
    res = subprocess.run([cc, "-O2", "-shared", "-fPIC", "-o", str(lib), str(HERE / "vgmark.c")],
                         check=False, capture_output=True, text=True)
    return lib if res.returncode == 0 else None


def _cachegrind_total(out_file: Path) -> int | None:
    """Instructions executed while instrumentation was on, from a cachegrind output file."""
    if not out_file.exists():
        return None
    for line in out_file.read_text(errors="replace").splitlines():
        if line.startswith("summary:"):
            return int(line.split(":", 1)[1].split()[0])
    return None


def _valgrind(out_file: Path, *, at_start: bool) -> list[str]:
    return ["valgrind", "--tool=cachegrind", "--cache-sim=no", "--branch-sim=no", "--trace-children=no",
            f"--instr-at-start={'yes' if at_start else 'no'}", f"--cachegrind-out-file={out_file}", "-q"]


def measure(python: str, corpus: Path, scratch: Path, *, valgrind: bool) -> dict:
    scratch.mkdir(parents=True, exist_ok=True)
    vgmark = _build_vgmark(scratch) if valgrind else None

    def native() -> dict:
        out = scratch / "native.json"
        env = _env(scratch / "home-native", scratch / "work-native")
        env["BENCH_SNAPSHOTS"] = str(scratch / "snapshots")
        subprocess.run([python, str(HERE / "harness.py"), "native", str(corpus), str(out)],
                       env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stages = json.loads(out.read_text())["stages"]
        started = time.perf_counter()
        subprocess.run([python, "-c", _HOOK_CODE], input=_HOOK_EVENT, text=True, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        stages["startup"] = {"wall_s": round(time.perf_counter() - started, 4)}
        return stages

    timings: dict[str, float] = {}

    def stage_instructions(stage: str) -> tuple[str, int | None]:
        t0 = time.perf_counter()
        try:
            return _stage_instructions(stage)
        finally:
            timings[f"cachegrind:{stage}"] = round(time.perf_counter() - t0, 1)

    def _stage_instructions(stage: str) -> tuple[str, int | None]:
        if stage == "startup":  # the whole hook process IS the measurement
            out = scratch / "cg-startup.out"
            subprocess.run([*_valgrind(out, at_start=True), python, "-c", _HOOK_CODE], input=_HOOK_EVENT,
                           text=True, env=_env(scratch / "home-cg-startup", scratch / "work-cg-startup"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            return stage, _cachegrind_total(out)
        out = scratch / f"cg-{stage}.out"
        env = _env(scratch / f"home-cg-{stage}", scratch / f"work-cg-{stage}")
        env["BENCH_VGMARK"] = str(vgmark)
        previous = _PREVIOUS.get(stage)
        if previous:  # start from the state the native pass saved after the previous stage
            env["BENCH_RESTORE"] = str(scratch / "snapshots" / previous)
        subprocess.run([*_valgrind(out, at_start=False), python, str(HERE / "harness.py"), f"cachegrind:{stage}",
                        str(corpus), str(scratch / f"cg-{stage}.json")], env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return stage, _cachegrind_total(out)

    # Native first, ALONE: its wall times feed the history charts, and they mean nothing measured on a
    # CPU shared with valgrind. Then every cachegrind process at once (instruction counts don't care
    # about contention), longest first. Each starts from the snapshot the native pass saved after the
    # stage before it, so none replays earlier stages under valgrind.
    t0 = time.perf_counter()
    stages = native()
    timings["native"] = round(time.perf_counter() - t0, 1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        order = ("ingest_cold", "resync_edit", "startup", "queries", "resync_noop")
        f_instr = [pool.submit(stage_instructions, st) for st in order] if vgmark else []
        instr = dict(f.result() for f in f_instr)
    for stage, n in instr.items():
        if n is not None:
            stages.setdefault(stage, {})["instructions"] = n
    return {
        "env": {"python": subprocess.run([python, "-c", "import sys; print(sys.version.split()[0])"],
                                         check=False, capture_output=True, text=True).stdout.strip(),
                "machine": platform.machine(), "instructions": bool(vgmark),
                "seconds": timings},
        "stages": stages,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--python", required=True)
    ap.add_argument("--corpus", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--scratch", type=Path, default=None)
    ap.add_argument("--no-valgrind", action="store_true")
    args = ap.parse_args()
    scratch = args.scratch or Path(tempfile.mkdtemp(prefix="auryn-bench-run-"))
    result = measure(args.python, args.corpus.resolve(), scratch.resolve(), valgrind=not args.no_valgrind)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    sys.exit(main())
