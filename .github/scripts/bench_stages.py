"""The bench stages a pull request's `bench` gate measures, from Auryn's own test selection.

    python3 .github/scripts/bench_stages.py --tests-file FILE --all true|false --base SHA --head SHA \
        [--run-all-files "FILE ..." --scoped-tests-file FILE --scoped-run-all true|false]

Prints a JSON list of stage names (run.py --stages): `[]` measures nothing. The bench's stages are
tests of the `bench` runner in .auryn/tests.toml (benchmarks/ci/stage_cov.py), so the test-impact
action's selection names the stages whose recorded code a change reaches. On top of it:

  * a change of only documentation or CI files measures nothing -- except one to the bench itself
    (bench.yml, benchmarks/), as before the selection existed;
  * every stage when the selection can't be used (the action failed, or the change needs the whole
    suite) or the change touches what every stage runs on: the dependency lock, a pyproject.toml,
    the bench (benchmarks/, bench.yml). When the whole suite is needed only because of files that
    concern other jobs (the action's run-all-files: the plugin's pyproject.toml, a test fixture's
    lockfile), the rest of the selection (its scoped tests) decides;
  * lineage: a selected stage brings every stage that starts from what it leaves -- the stages that
    go on with its graph (cold ingest -> resyncs -> embeddings -> queries; the TIA stages in turn).
    Their measured code may not have changed, but what they start from did;
  * a change to Auryn's Python code (packages/*/src) that selects no stage at all measures every
    stage: what a graph that hasn't recorded the stages yet (the runner is new, or its cache entry
    expired) answers, and the cheap side of a rare miss.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

STAGE_ID = "benchmarks/ci/stage_cov.py::"
# The measured stages by what each starts from (benchmarks/ci/run.py STAGES, less the unmeasured
# setup stage deep_prep, whose coverage is recorded with deep): a stage's change reaches every
# stage after it in its line.
LINES = (
    ("ingest_cold", "resync_noop", "resync_edit", "embed", "queries"),  # one graph, built then resynced
    ("deep",),                                                            # its own project and graph
    ("tia_ingest", "tia_collect", "tia_select"),                         # the TIA projects' graphs
    ("startup",),                                                         # a fresh process, no graph
)
STAGES = tuple(s for line in LINES for s in line)
# Every stage runs on these: their change measures all of them.
_FULL_RUN = re.compile(r"^(uv\.lock|pyproject\.toml|packages/[^/]+/pyproject\.toml|benchmarks/.*"
                       r"|\.github/workflows/bench\.yml)$")
# Not code, so not measured (bench.yml's own rule) -- unless _FULL_RUN says otherwise.
_NOT_CODE = re.compile(r"\.(md|markdown|mdx|rst)$|^docs/|^LICENSE$|^\.gitignore$|^\.github/")
_AURYN_PY = re.compile(r"^packages/[^/]+/src/.*\.py$")
_MAX_FILES = 3000  # the files API's limit: a longer list may be cut short, so it can't prove "no code"


def scoped(run_all_files: list[str], scoped_run_all: bool) -> bool:
    """Whether a whole-suite selection can be read through the action's scoped tests: the files that
    need the whole suite are known, none is one every stage runs on or Auryn's own (a new module no
    coverage knows yet may be anything's), and the rest of the change doesn't need the whole suite
    itself."""
    return bool(run_all_files) and not scoped_run_all and not any(
        _FULL_RUN.match(f) or f.startswith("packages/") for f in run_all_files)


def select(selected: list[str], run_all: bool, changed: list[str] | None) -> list[str]:
    """The stages to measure, in bench order. `changed`: the change's files, None when unknown.
    `run_all`: the selection can't be used."""
    if changed is not None and len(changed) < _MAX_FILES and not any(_FULL_RUN.match(f) for f in changed) \
            and all(_NOT_CODE.search(f) for f in changed):
        return []
    if run_all or changed is None or len(changed) >= _MAX_FILES or any(_FULL_RUN.match(f) for f in changed):
        return list(STAGES)
    hit = {rid[len(STAGE_ID):].split("[")[0] for rid in selected if rid.startswith(STAGE_ID)}
    if not hit & set(STAGES) and any(_AURYN_PY.match(f) for f in changed):
        return list(STAGES)
    out: set[str] = set()
    for line in LINES:
        first = next((i for i, s in enumerate(line) if s in hit), None)
        if first is not None:
            out.update(line[first:])
    return [s for s in STAGES if s in out]


def changed_files(base: str, head: str) -> list[str] | None:
    """The files the change touches, both sides of a rename; None when git can't tell."""
    # NUL-separated: no quoting of unusual names (git C-quotes a non-ASCII one otherwise)
    res = subprocess.run(["git", "diff", "--name-status", "-M", "-z", base, head], capture_output=True, check=False)
    if res.returncode != 0:
        return None
    fields = [f.decode("utf-8", "surrogateescape") for f in res.stdout.split(b"\0")]
    files: list[str] = []
    i = 0
    while i < len(fields) and fields[i]:
        n = 2 if fields[i][0] in "RC" else 1  # a rename or copy names both sides
        files += fields[i + 1:i + 1 + n]
        i += 1 + n
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tests-file", default="", help="the selected test ids, one per line")
    ap.add_argument("--all", default="false", help="true: the selection can't be used (run every stage)")
    ap.add_argument("--action-ok", default="true", help="false: the action failed (its outputs mean nothing)")
    ap.add_argument("--run-all-files", default="", help="the action's run-all-files (space-separated)")
    ap.add_argument("--scoped-tests-file", default="", help="the action's scoped-tests-file")
    ap.add_argument("--scoped-run-all", default="false", help="the action's scoped-run-all")
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="HEAD")
    args = ap.parse_args(argv)
    run_all = args.all == "true"
    tests = args.tests_file
    if run_all and args.action_ok == "true" and scoped(args.run_all_files.split(), args.scoped_run_all == "true"):
        run_all, tests = False, args.scoped_tests_file
    selected: list[str] = []
    if tests:
        try:
            with open(tests, encoding="utf-8") as fh:
                selected = [ln.strip() for ln in fh if ln.strip()]
        except OSError:
            run_all = True
    changed = changed_files(args.base, args.head) if args.base else None
    print(json.dumps(select(selected, run_all, changed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
