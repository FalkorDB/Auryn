"""The bench's stages as tests, for Auryn's own test-impact analysis: which stages a change can move.

    python benchmarks/ci/stage_cov.py --list              # the stage ids, one per line
    python benchmarks/ci/stage_cov.py ID OUT.lcov         # one stage's coverage of packages/*/src

`.auryn/tests.toml` runs this as a `command` runner, so `auryn coverage collect` records, for every
stage the bench gate measures (run.py), the lines of Auryn's code its measured window runs -- in the
stage's own process and in the processes it starts -- and `tests-for` then names the stages a pull
request's change reaches (.github/scripts/bench_stages.py turns those into the stages to measure).

A stage is recorded as cachegrind measures it: in a process of its own, restored from the snapshot
the previous stage left (run.py's chain), natively and without valgrind. The chain -- one native run
of every stage, saving each one's state -- is built once per checkout and corpus, into a cache folder
(BENCH_COV_CACHE, default <tmp>/auryn-bench-cov), under a lock, so stages recorded in parallel share
it. A setup stage that isn't measured (deep_prep) is recorded with the stage after it: a change to it
changes what that stage starts from.

The corpus is BENCH_CORPUS (default ~/bench-corpus), fetched there first if missing (corpus.py). The
test-impact stages need Go, a JDK and Maven, as in the bench job. Recording needs Python 3.12+
(sys.monitoring); the interpreter running this script is the one whose Auryn is recorded.

A stage that fails is, to `auryn coverage collect`, a failed test: recorded as failed, so it runs on
every pull request until it passes, and the recording still succeeds. With BENCH_COV_FAILURES set, a
failing stage also appends its name to that file, so CI can fail the job for it.

Each stage id names a function below (`benchmarks/ci/stage_cov.py::ingest_cold`): the node in Auryn's
graph its coverage is recorded on.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))
import run  # noqa: E402 -- the stage list, the snapshot chain and the measured environment are run.py's

CHILD = HERE / "tia_child"
ID_PREFIX = f"{HERE.relative_to(REPO).as_posix()}/{Path(__file__).name}::"
MEASURED = (*(s for s in run.STAGES if s not in run.UNMEASURED), "startup")


# One function per measured stage: the runner ids name them.
def ingest_cold(out): return record("ingest_cold", out)
def resync_noop(out): return record("resync_noop", out)
def resync_edit(out): return record("resync_edit", out)
def deep(out): return record("deep", out)
def embed(out): return record("embed", out)
def queries(out): return record("queries", out)
def tia_ingest(out): return record("tia_ingest", out)
def tia_collect(out): return record("tia_collect", out)
def tia_select(out): return record("tia_select", out)
def startup(out): return record("startup", out)


def stage_ids() -> list[str]:
    return [ID_PREFIX + s for s in MEASURED]


def stage_of(rid: str) -> str:
    stage = rid.rsplit("::", 1)[-1]
    if stage not in MEASURED:
        raise SystemExit(f"unknown stage {rid!r}: one of {', '.join(MEASURED)}")
    return stage


def segment(stage: str) -> list[str]:
    """The harness stages whose windows make up `stage`'s coverage: the setup stages just before it
    (unmeasured), then the stage itself."""
    if stage == "startup":
        return []
    i = run.STAGES.index(stage)
    j = i
    while j > 0 and run.STAGES[j - 1] in run.UNMEASURED:
        j -= 1
    return list(run.STAGES[j:i + 1])


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=False).stdout


def _corpus() -> Path:
    corpus = Path(os.environ.get("BENCH_CORPUS") or Path.home() / "bench-corpus").resolve()
    if not (corpus / "main").is_dir():
        # one fetch, whatever the number of stages recorded at once
        with _locked(corpus.parent / f".{corpus.name}.lock"):
            if not (corpus / "main").is_dir():
                subprocess.run([sys.executable, str(HERE / "corpus.py"), str(corpus)], check=True,
                               stdout=subprocess.DEVNULL)
    return corpus


def _env(home: Path, work: Path) -> dict[str, str]:
    env = run._env(home, work)
    # the measured run's own settings only: not the recording job's (its pytest options, coverage)
    for k in ("PYTEST_ADDOPTS", "COV_CORE_SOURCE", "COV_CORE_CONFIG", "COV_CORE_DATAFILE", "COVERAGE_PROCESS_START",
              "BENCH_COV_DIR", "BENCH_COV_STAGE", "BENCH_PRELUDE", "BENCH_RESTORE", "BENCH_SNAPSHOTS"):
        env.pop(k, None)
    # the project tests the TIA stages run use this interpreter's pytest and coverage (run.py)
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).absolute().parent), env.get("PATH", "")])
    env["BENCH_REQUIRE_TIA"] = "1"
    return env


@contextlib.contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        try:
            import fcntl
        except ImportError:  # no flock (Windows): run one stage at a time (`jobs = 1`)
            yield
            return
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def chain(corpus: Path) -> Path:
    """The snapshots of every stage, built once per checkout (commit and uncommitted changes),
    corpus and interpreter. A stage that fails in that run leaves the snapshots of the stages before
    it: those recordings still run (`snapshot`), and only the stages after it fail -- a late failure
    must not fail every recording, or the collect rejects the whole run, pytest's coverage too."""
    key = hashlib.sha256("\0".join([
        str(REPO), _git("rev-parse", "HEAD"), _git("diff", "HEAD", "--", "packages", "benchmarks"),
        str(corpus), sys.executable]).encode()).hexdigest()[:16]
    cache = Path(os.environ.get("BENCH_COV_CACHE") or Path(tempfile.gettempdir()) / "auryn-bench-cov") / key
    with _locked(cache.parent / f"{key}.lock"):
        if not (cache / "done").exists():
            shutil.rmtree(cache, ignore_errors=True)
            cache.mkdir(parents=True)
            env = _env(cache / "home", cache / "work")
            env["BENCH_SNAPSHOTS"] = str(cache / "snapshots")
            res = subprocess.run([sys.executable, str(HERE / "harness.py"), "native", str(corpus),
                                  str(cache / "native.json")], env=env, stdout=subprocess.DEVNULL)
            if res.returncode != 0:
                print(f"the native run that builds the snapshots exited with code {res.returncode}: the stages "
                      f"after the one that failed have no snapshot ({cache})", file=sys.stderr)
            shutil.rmtree(cache / "work", ignore_errors=True)  # the snapshots hold what the stages need
            shutil.rmtree(cache / "home", ignore_errors=True)
            (cache / "done").write_text(str(res.returncode))
    return cache / "snapshots"


def snapshot(snapshots: Path, stage: str) -> Path:
    """The snapshot the chain saved after `stage`; it fails the recording when the chain has none."""
    path = snapshots / stage
    if not (path / "home").is_dir():  # the last thing a snapshot copies (harness.py)
        raise SystemExit(f"no snapshot after {stage}: it (or a stage before it) failed in the native run "
                         f"that builds them; its log is above")
    return path


def _recording(env: dict[str, str], cov_dir: Path) -> dict[str, str]:
    env = dict(env)
    env.update(BENCH_COV_DIR=str(cov_dir), BENCH_COV_ROOT=str(REPO / "packages"),
               PYTHONPATH=os.pathsep.join(filter(None, [str(CHILD), env.get("PYTHONPATH")])))
    return env


def record(stage: str, out: str | Path) -> None:
    corpus = _corpus()
    with tempfile.TemporaryDirectory(prefix=f"auryn-bench-cov-{stage}-") as tmp:
        tmp = Path(tmp)
        cov_dir = tmp / "cov"
        cov_dir.mkdir()
        if stage == "startup":  # the whole hook process is the measurement (run.py)
            env = _recording(_env(tmp / "home", tmp / "work"), cov_dir)
            env["BENCH_COV_STAGE"] = "1"
            subprocess.run([sys.executable, "-c", run._HOOK_CODE], input=run._HOOK_EVENT, text=True, env=env,
                           cwd=tmp, stdout=subprocess.DEVNULL, check=True)
        else:
            parts = segment(stage)
            snapshots = chain(corpus) if any(p in run._PREVIOUS for p in parts) else None
            for part in parts:
                env = _recording(_env(tmp / f"home-{part}", tmp / f"work-{part}"), cov_dir)
                if part in run._PREVIOUS:  # else the first stage: from the corpus, as in the chain
                    env["BENCH_RESTORE"] = str(snapshot(snapshots, run._PREVIOUS[part]))
                env["BENCH_PRELUDE"] = str(CHILD / "bench_cov.py")
                # cachegrind's mode without valgrind: no database metering, only the stage's window
                subprocess.run([sys.executable, str(HERE / "harness.py"), f"cachegrind:{part}", str(corpus),
                                str(tmp / f"{part}.json")], env=env, check=True, stdout=subprocess.DEVNULL)
        lines = merge(cov_dir)
    if not lines:
        raise SystemExit(f"{stage}: no line of Auryn's code was recorded (Python 3.12+ needed)")
    Path(out).write_text(lcov(lines))


def merge(cov_dir: Path) -> dict[str, set[int]]:
    """Every process's lines, by repository-relative path, packages/*/src only."""
    repo = os.path.realpath(REPO)
    out: dict[str, set[int]] = {}
    for f in sorted(cov_dir.glob("*.json")):
        for path, lines in json.loads(f.read_text()).items():
            try:
                rel = os.path.relpath(path, repo).replace(os.sep, "/")
            except ValueError:  # another drive (Windows): not the checkout's
                continue
            if re.match(r"packages/[^/]+/src/", rel):
                out.setdefault(rel, set()).update(lines)
    return out


def lcov(lines: dict[str, set[int]]) -> str:
    parts = []
    for path in sorted(lines):
        ls = sorted(lines[path])
        parts += ["TN:", f"SF:{path}", *(f"DA:{n},1" for n in ls), f"LF:{len(ls)}", f"LH:{len(ls)}", "end_of_record"]
    return "\n".join(parts) + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--list"]:
        print("\n".join(stage_ids()))
        return 0
    if len(argv) != 2:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    stage = stage_of(argv[0])
    try:
        globals()[stage](argv[1])
    except BaseException:
        _note_failure(stage)
        raise
    return 0


def _note_failure(stage: str) -> None:
    """Append the stage to $BENCH_COV_FAILURES, if set (one line per failure)."""
    path = os.environ.get("BENCH_COV_FAILURES")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(stage + "\n")


if __name__ == "__main__":
    sys.exit(main())
