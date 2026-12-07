"""Stand-ins for the SCIP indexers, so the deep stage measures Auryn's SCIP processing and not them.

The indexers (scip-go, rust-analyzer, scip-typescript) are external toolchains: big, version-drifting,
and not Auryn's code. Auryn finds each one through an env override (`AURYN_SCIP_GO`,
`AURYN_RUST_ANALYZER`, `AURYN_SCIP_TYPESCRIPT`), so the benchmark points those at a wrapper that:

  * replay (the benchmark): writes the pinned index from `benchmarks/ci/scip/<tool>.scip.gz` to the path
    Auryn asked for. Everything after that -- reading the index, resolving symbols, the overlay
    writes -- is Auryn's real deep pass.
  * record (by hand, when the deep corpus or an indexer changes): runs the real indexer and keeps a
    copy of its output in `benchmarks/ci/scip/`. See `python benchmarks/ci/scip_tool.py --help`.

The wrapper is a script invoked as `<python> scip_tool.py <tool> <indexer argv...>`.
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PINNED = HERE / "scip"
# tool -> the Auryn env override that locates it.
TOOLS = {"scip-go": "AURYN_SCIP_GO", "rust-analyzer": "AURYN_RUST_ANALYZER",
         "scip-typescript": "AURYN_SCIP_TYPESCRIPT"}


def _output_path(argv: list[str]) -> Path:
    """Where the indexer was told to write: `-o X`, `--output X` or `--output=X` (all three tools
    take one); else `index.scip` in the working directory, the indexers' default."""
    for i, arg in enumerate(argv):
        if arg in ("-o", "--output") and i + 1 < len(argv):
            return Path(argv[i + 1])
        if arg.startswith("--output="):
            return Path(arg.split("=", 1)[1])
    return Path.cwd() / "index.scip"


def wrappers(directory: Path, python: str = sys.executable) -> dict[str, str]:
    """Write one executable wrapper per tool into `directory`; return the env that points Auryn at
    them. (A file per tool because Auryn takes a path to run, not a command line.)"""
    directory.mkdir(parents=True, exist_ok=True)
    env = {}
    for tool, var in TOOLS.items():
        path = directory / tool
        path.write_text(f'#!/bin/sh\nexec "{python}" "{Path(__file__).resolve()}" {tool} "$@"\n')
        path.chmod(0o755)
        env[var] = str(path)
    return env


def _run(tool: str, argv: list[str]) -> int:
    out = _output_path(argv)
    record = os.environ.get("BENCH_SCIP_RECORD")
    if record:  # run the real indexer, keep its output
        real = os.environ[f"BENCH_SCIP_REAL_{tool.replace('-', '_').upper()}"]
        fallback = Path.cwd() / "index.scip"  # where an indexer that ignores --output writes instead
        fallback_existed = fallback.exists()
        code = subprocess.run([real, *argv], check=False).returncode
        produced = out if out.exists() else fallback if fallback.exists() and not fallback_existed else None
        if code == 0 and produced:
            target = Path(record) / f"{tool}.scip.gz"
            if target.exists():
                # One pinned index per tool: a second run (e.g. a second Go module) would replay the
                # wrong index for one of them, so refuse rather than measure the wrong work.
                print(f"{tool} ran twice while recording: the deep corpus must be one project per tool",
                      file=sys.stderr)
                return 1
            # mtime=0: the same index compresses to the same bytes, so a re-record diffs clean
            with open(target, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                gz.write(produced.read_bytes())
        return code
    pinned = Path(os.environ.get("BENCH_SCIP_DIR") or PINNED) / f"{tool}.scip.gz"
    if not pinned.exists():
        print(f"no pinned index for {tool}: {pinned}", file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(gzip.decompress(pinned.read_bytes()))
    return 0


# Recording runs here, whatever the machine: an index embeds the absolute path it was built at, and a
# pinned file in a public repo shouldn't carry someone's home directory.
RECORD_WORK = Path("/tmp/auryn-bench-scip")


def _record(corpus: Path, work: Path = RECORD_WORK) -> None:
    """Re-record benchmarks/ci/scip/ by running a deep ingest of the deep corpus with the real tools."""
    shutil.rmtree(work, ignore_errors=True)
    for tool, override in TOOLS.items():
        var = f"BENCH_SCIP_REAL_{tool.replace('-', '_').upper()}"
        # The indexer Auryn itself would use: its own override first, then PATH.
        found = os.environ.get(var) or os.environ.get(override) or shutil.which(tool)
        if not found:
            raise SystemExit(f"{tool} not found: put it on PATH or set {override}")
        if os.sep not in found:  # a bare name: search PATH, as Auryn's own lookup does
            found = shutil.which(found) or found
        os.environ[var] = str(Path(found).resolve())  # the wrapper runs from the indexed directory
    os.environ.update(wrappers(work / "bin"))
    staged = Path(tempfile.mkdtemp(prefix="scip-", dir=PINNED.parent))  # the pins change only on success
    try:
        env = dict(os.environ, BENCH_SCIP_RECORD=str(staged), BENCH_WORKDIR=str(work / "run"),
                   AURYN_HOME=str(work / "home"), PYTHONHASHSEED="0", AURYN_PARSE_WORKERS="1",
                   AURYN_AUTO_INSTALL="0", AURYN_EMBED="0",
                   BENCH_REQUIRE_DEEP="1")  # an index the deep pass can't use must not be pinned
        subprocess.run([sys.executable, str(HERE / "harness.py"), "native:deep", str(corpus),
                        str(work / "out.json")], env=env, check=True)
        missing = [t for t in TOOLS if not (staged / f"{t}.scip.gz").exists()]
        if missing:
            raise SystemExit(f"no index recorded for {missing} (did the indexer fail? see its output above)")
        shutil.rmtree(PINNED, ignore_errors=True)
        staged.rename(PINNED)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    for f in sorted(PINNED.iterdir()):
        print(f"{f.name}: {f.stat().st_size:,} bytes")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in TOOLS:
        sys.exit(_run(sys.argv[1], sys.argv[2:]))
    ap = argparse.ArgumentParser(description="Re-record the pinned SCIP indexes (benchmarks/ci/scip/).")
    ap.add_argument("--corpus", type=Path, required=True, help="a corpus from corpus.py")
    args = ap.parse_args()
    _record(args.corpus.resolve())
