"""Measure one Auryn install: every harness stage, natively and under cachegrind, plus hook startup.

    python benchmarks/ci/run.py --python PATH/TO/venv/bin/python --corpus DIR --out result.json \
        [--stages ingest_cold,resync_noop,...]

`--python` is the interpreter whose installed Auryn is measured (the PR's or the base commit's);
this script itself can run under any Python 3.10+. Instruction counts need valgrind and a C
compiler (Linux; CI installs both). Without them -- e.g. on macOS -- the run still produces every
other metric and marks the instruction metrics as unavailable, so `compare.py` skips them.

`--stages` measures only those stages (a pull request's, from Auryn's test selection: see
.github/scripts/bench_stages.py); the result lists the others as `skipped`.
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
# Mirrors harness.STAGES / harness.UNMEASURED (this script runs under any Python, without Auryn).
STAGES = ("ingest_cold", "resync_noop", "resync_edit", "deep_prep", "deep", "embed", "queries",
          "tia_ingest", "tia_collect", "tia_select")
UNMEASURED = ("deep_prep",)
_PREVIOUS = dict(zip(STAGES[1:], STAGES[:-1]))  # each stage starts from the one before's snapshot
# Cachegrind start order, the critical path first. Every measured stage must appear here (.index
# raises if not).
_LONGEST_FIRST = ("tia_collect", "ingest_cold", "tia_select", "deep", "resync_edit", "tia_ingest", "startup",
                  "queries", "embed", "resync_noop")
# Stages whose child processes are measured too: tia_collect's test runs (pytest with coverage, Auryn's
# plugins, the coverage reader). Every child runs under valgrind with instrumentation off; Python ones
# switch it on themselves (tia_child/sitecustomize.py). Programs that never do are skipped outright,
# for speed: git, the Go toolchain and Go's test binaries, shells, the embedded database, and Maven
# with the JVMs it starts (a JVM under valgrind takes too long; tia.py says what that leaves out).
_TIA_STAGES = ("tia_ingest", "tia_collect", "tia_select")
_TRACE_CHILDREN = ("tia_collect",)
_CHILD_SKIP = ("*/git,*/git-*,*/go,*/pkg/tool/*,*.test,*/redis-server,*/redis-cli,*/sh,*/bash,*/dash,*/uname,*/env,"
               "*/mvn,*/mvnw,*/java,*/javac")
# The startup probe: what an agent pays on EVERY tool call, since the PreToolUse hook is a fresh
# `auryn` process each time. Run from a directory no graph covers, so it measures the floor every
# call pays -- interpreter, imports, dispatch, the "nothing to add" exit -- not a graph lookup
# (the queries stage covers lookups). The command is the one `auryn install` registers, so the
# probe takes the hook's own path (auryn/__main__.py runs it without the CLI).
_HOOK_EVENT = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Grep",
                          "tool_input": {"pattern": "no_such_symbol_anywhere"}, "cwd": "/"})
_HOOK_ARGS = ("-P", "-m", "auryn", "hook", "pre-tool-use")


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
        BENCH_REQUIRE_DEEP="1",      # the real corpus's deep projects must all go deep (harness.py)
    )
    return env


def _build_vgmark(out_dir: Path) -> Path | None:
    """The instrumentation switch; None when there's no valgrind (instruction metrics then marked
    unavailable). With valgrind present, a failed build is an error: silently dropping the
    instruction gate on CI would be worse than a red check."""
    cc = shutil.which("cc") or shutil.which("gcc")
    if not shutil.which("valgrind"):
        return None
    if not cc:
        raise SystemExit("valgrind is installed but there's no C compiler to build vgmark.c")
    lib = out_dir / "vgmark.so"
    res = subprocess.run([cc, "-O2", "-shared", "-fPIC", "-o", str(lib), str(HERE / "vgmark.c")],
                         check=False, capture_output=True, text=True)
    if res.returncode != 0:
        raise SystemExit(f"building vgmark.c failed (valgrind headers missing?):\n{res.stderr}")
    return lib


def _cachegrind_total(out_file: Path, *, child: bool = False) -> int:
    """Instructions executed while instrumentation was on, from a cachegrind output file. Only a
    child's file may have none (one that never switched instrumentation on, or exited before it
    could): a stage process's missing count is a broken measurement, not zero work."""
    if out_file.exists():
        for line in out_file.read_text(errors="replace").splitlines():
            if line.startswith("summary:"):
                return int(line.split(":", 1)[1].split()[0])
        if child:
            return 0
    raise RuntimeError(f"no instruction count in {out_file}")


def _valgrind(out_file: Path, *, at_start: bool, children: bool = False) -> list[str]:
    trace = ["--trace-children=yes", f"--trace-children-skip={_CHILD_SKIP}"] if children else ["--trace-children=no"]
    return ["valgrind", "--tool=cachegrind", "--cache-sim=no", "--branch-sim=no", *trace,
            f"--instr-at-start={'yes' if at_start else 'no'}", f"--cachegrind-out-file={out_file}", "-q"]


def _split_children(out_dir: Path, stage: str) -> tuple[int, int]:
    """(the stage process's instructions, its children's), from the per-process files of a traced run:
    the stage's own file is the one whose command is the harness."""
    own, children = None, 0
    for f in sorted(out_dir.glob(f"cg-{stage}.*.out")):
        cmd = next((ln for ln in f.read_text(errors="replace").splitlines() if ln.startswith("cmd:")), "")
        if "harness.py" in cmd:
            own = _cachegrind_total(f)
        else:
            children += _cachegrind_total(f, child=True)
    if own is None:
        raise RuntimeError(f"no cachegrind output of the {stage} process in {out_dir}")
    if children == 0:  # the test runs it started went unmeasured: that is no speedup
        raise RuntimeError(f"no test process of the {stage} stage was measured in {out_dir}")
    return own, children


MEASURED = (*(s for s in STAGES if s not in UNMEASURED), "startup")


def measure(python: str, corpus: Path, scratch: Path, *, valgrind: bool, tia_optional: bool = False,
            only: tuple[str, ...] | None = None) -> dict:
    """`only`: the stages to measure (None: all of them). Each is still measured from the snapshot of
    the stage before it, so the native pass runs every stage up to the last one measured; the
    others are reported as `skipped` -- measured on neither side, so compare.py doesn't gate them."""
    only = MEASURED if only is None else tuple(s for s in MEASURED if s in only)
    scratch.mkdir(parents=True, exist_ok=True)
    # The test-impact stages run the projects' tests with `python` from PATH, as CI would: the
    # measured install's own (its pytest, coverage.py and Auryn's plugins). Not resolved: a venv's
    # python is a link to the base interpreter, whose directory has none of them.
    os.environ["PATH"] = os.pathsep.join([str(Path(python).absolute().parent), os.environ.get("PATH", "")])
    vgmark = _build_vgmark(scratch) if valgrind else None

    def native() -> dict:
        out = scratch / "native.json"
        env = _env(scratch / "home-native", scratch / "work-native")
        env["BENCH_SNAPSHOTS"] = str(scratch / "snapshots")
        harness_stages = [s for s in only if s != "startup"]
        if harness_stages:
            env["BENCH_LAST_STAGE"] = harness_stages[-1]
        if tia_optional:
            env["BENCH_TIA_OPTIONAL"] = "1"
        else:  # the PR's side: the real corpus's TIA stages must run, not silently drop out
            env["BENCH_REQUIRE_TIA"] = "1"
        stages = {}
        if harness_stages:
            # stderr passes through: a failing stage's traceback belongs in the CI log.
            subprocess.run([python, str(HERE / "harness.py"), "native", str(corpus), str(out)],
                           env=env, check=True, stdout=subprocess.DEVNULL)
            timings["native"] = round(time.perf_counter() - t0, 1)
            stages = {s: m for s, m in json.loads(out.read_text())["stages"].items() if s in only}
        if "startup" not in only:
            return stages
        started = time.perf_counter()
        # check=True: the hook always exits 0; a crash must not pass as a fast startup.
        subprocess.run([python, *_HOOK_ARGS], input=_HOOK_EVENT, text=True, env=env,
                       stdout=subprocess.DEVNULL, check=True)
        stages["startup"] = {"wall_s": round(time.perf_counter() - started, 4)}
        timings["startup"] = round(time.perf_counter() - started, 1)
        return stages

    timings: dict[str, float] = {}

    def stage_instructions(stage: str) -> tuple[str, int]:
        t0 = time.perf_counter()
        try:
            return _stage_instructions(stage)
        finally:
            timings[f"cachegrind:{stage}"] = round(time.perf_counter() - t0, 1)

    def _stage_instructions(stage: str) -> tuple[str, int | tuple[int, int]]:
        if stage == "startup":  # the whole hook process IS the measurement
            out = scratch / "cg-startup.out"
            subprocess.run([*_valgrind(out, at_start=True), python, *_HOOK_ARGS], input=_HOOK_EVENT,
                           text=True, env=_env(scratch / "home-cg-startup", scratch / "work-cg-startup"),
                           stdout=subprocess.DEVNULL, check=True)
            return stage, _cachegrind_total(out)
        children = stage in _TRACE_CHILDREN
        out = scratch / (f"cg-{stage}.%p.out" if children else f"cg-{stage}.out")
        env = _env(scratch / f"home-cg-{stage}", scratch / f"work-cg-{stage}")
        env["BENCH_VGMARK"] = str(vgmark)
        if children:
            env["BENCH_CHILD_VGMARK"] = str(vgmark)  # read by tia_child/sitecustomize.py in each child
        previous = _PREVIOUS.get(stage)
        if previous:  # start from the state the native pass saved after the previous stage
            env["BENCH_RESTORE"] = str(scratch / "snapshots" / previous)
        subprocess.run([*_valgrind(out, at_start=False, children=children), python, str(HERE / "harness.py"),
                        f"cachegrind:{stage}", str(corpus), str(scratch / f"cg-{stage}.json")], env=env, check=True,
                       stdout=subprocess.DEVNULL)
        return stage, (_split_children(scratch, stage) if children else _cachegrind_total(out))

    # Native first, ALONE: its wall times feed the history charts, and they mean nothing measured on a
    # CPU shared with valgrind. Then every cachegrind process at once (instruction counts don't care
    # about contention), longest first. Each starts from the snapshot the native pass saved after the
    # stage before it, so none replays earlier stages under valgrind. (A restored stage runs in its own
    # directory, so the graph's recorded source path differs from the native run's; that changes no
    # read or query count, only the couple of properties that record the path. tests/benchmarks_ci.)
    t0 = time.perf_counter()
    stages = native()
    with ThreadPoolExecutor(max_workers=8) as pool:
        order = sorted((s for s in only if s in stages or s == "startup"), key=_LONGEST_FIRST.index)
        f_instr = [(st, pool.submit(stage_instructions, st)) for st in order] if vgmark else []
        instr = {}
        for st, f in f_instr:
            try:
                instr.update([f.result()])
            except Exception as e:
                # the base side's TIA stages are optional (--tia-optional) under valgrind too: a failure
                # drops them from the baseline, as in the native pass, not every other stage
                if not (tia_optional and st in _TIA_STAGES):
                    raise
                print(f"bench: {st} failed under cachegrind on the base side; TIA stages dropped: {e}",
                      file=sys.stderr)
                for tia_stage in _TIA_STAGES:
                    stages.pop(tia_stage, None)
        instr = {st: n for st, n in instr.items() if st in stages or st not in _TIA_STAGES}
    for stage, n in instr.items():
        if isinstance(n, tuple):  # a stage whose test-runner processes were measured too
            n, stages.setdefault(stage, {})["runner_instructions"] = n
        stages.setdefault(stage, {})["instructions"] = n
    return {
        "env": {"python": subprocess.run([python, "-c", "import sys; print(sys.version.split()[0])"],
                                         check=False, capture_output=True, text=True).stdout.strip(),
                "machine": platform.machine(), "instructions": bool(vgmark),
                "valgrind": subprocess.run(["valgrind", "--version"], check=False, capture_output=True,
                                           text=True).stdout.strip() if vgmark else None,
                "seconds": timings},
        "stages": stages,
        "skipped": [s for s in MEASURED if s not in only],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--python", required=True)
    ap.add_argument("--corpus", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--scratch", type=Path, default=None)
    ap.add_argument("--no-valgrind", action="store_true")
    ap.add_argument("--stages", default="all",
                    help="comma-separated stages to measure (the rest are reported as skipped), or 'all'")
    ap.add_argument("--tia-optional", action="store_true",
                    help="the base side: a failing test-impact stage drops those stages, not the whole baseline")
    args = ap.parse_args()
    only = None
    if args.stages != "all":
        only = tuple(s for s in args.stages.split(",") if s)
        unknown = sorted(set(only) - set(MEASURED))
        if unknown:
            ap.error(f"unknown stage(s) {', '.join(unknown)}: of {', '.join(MEASURED)}")
    scratch = args.scratch or Path(tempfile.mkdtemp(prefix="auryn-bench-run-"))
    result = measure(args.python, args.corpus.resolve(), scratch.resolve(), valgrind=not args.no_valgrind,
                     tia_optional=args.tia_optional, only=only)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
