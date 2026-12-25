# CI benchmark gate

Every PR is measured against its base commit, on the same runner image and the same pinned corpus. The
`bench / bench` check fails if a **work count** got more than **10%** worse, if test-impact analysis
**runs or selects more tests**, or if it **leaves out a test a change broke**. A PR measures only the
stages its change reaches (below); every push to main measures all of them.

## Which stages a PR measures

Auryn selects them, as it selects the PR's tests. Each measured stage is a test of the `bench` runner
in `.auryn/tests.toml`: `stage_cov.py` records the lines of Auryn's code the stage's measured window
runs (in a process of its own, restored from the previous stage's snapshot as under cachegrind,
natively), and the main branch's coverage recording keeps them up to date with the pytest suite's.
On a PR, `test-impact.yml` turns the action's selection into stages (`.github/scripts/bench_stages.py`)
and calls `bench.yml` with them:

- a selected stage brings the stages that start from what it leaves (cold ingest → resyncs →
  embeddings → queries; TIA ingest → collect → tests-for): their code may not have changed, but their
  starting graph did. The deep pass's setup step is recorded with it;
- every stage when the selection can't be used (the action failed, the change needs the whole suite),
  when the change touches `uv.lock`, a `pyproject.toml`, `benchmarks/` or `bench.yml`, or when it
  changes Auryn's Python code but selects no stage (a graph that hasn't recorded the stages yet);
- none for docs or CI files only.

The others are measured on neither side and listed as not measured. In the merge queue nothing is
measured (the PR was, against its base).

## What's measured

| Stage | What it does |
|---|---|
| Cold ingest | Ingest the corpus into an empty graph (fast pass, all languages, enrichments) |
| No-op resync | Re-ingest the unchanged corpus |
| One-commit resync | Edit two files (Python, Go), then re-ingest |
| Deep pass (SCIP) | The deep pass over a separate Go + Rust + TypeScript project (its own graph): reading each SCIP index, resolving symbols, the overlay writes. The indexers themselves are replayed (below) |
| Embeddings | Embed the graph (documents, batching, vector writes, the vector and full-text indexes) with a stand-in model (below) |
| Agent queries | ~30 MCP tool calls (`locate`, lexical, semantic and hybrid `search_code`, `ask`, `related`, `path_between`, `get_entities`) through the real MCP server |
| Hook startup | One `auryn hook pre-tool-use` process: what an agent pays on every tool call |
| TIA: ingest at a commit | `auryn ingest repo --ref` of two test-impact projects: toolz (pytest) and gorilla/mux (Go) |
| TIA: coverage collect | `auryn coverage collect`: each project's whole suite once, every test's coverage apart |
| TIA: tests-for per change | Per scenario (below): `auryn graph copy`, `auryn ingest repo --ref` the change, `auryn tests-for --json`, `auryn graph delete` -- the action's pull-request job |

| Metric | How | Gated |
|---|---|---|
| CPU instructions | valgrind cachegrind, per stage | yes |
| DB records read | `GRAPH.PROFILE` of every read query: records produced by each plan operator, summed. Catches slow query plans (an all-node scan) that cost the Python process nothing | yes |
| DB read / write queries, items written | Counted at the graph client, including queries the server rejects (an index create answered "already exists" is still a round trip) | yes |
| Answer size | Bytes of MCP tool output, what an agent's context pays | yes |
| Python peak memory | tracemalloc | yes |
| Test-runner CPU instructions | cachegrind, summed over the Python processes `coverage collect` starts (pytest with coverage, Auryn's plugins, the coverage reader): the coverage run's own cost | yes |
| Tests run | Tests pytest ran during `coverage collect` (a suite run twice shows here) | yes, **any** growth |
| Tests selected | Summed over the scenarios | yes, **any** growth |
| Failing tests not selected | Per scenario, the tests that fail at its commit (the suite run there, outside the measured window) that `tests-for` didn't select | **must be 0**, always |
| Wall time | Shown and charted, **never gated**: it varies more than 10% between identical runs on shared runners | no |

## Test-impact scenarios

`corpus.py` `TIA_SCENARIOS` lists the changes `tia_select` asks about, one commit each on top of the
project's corpus commit: injected bugs that break known tests (in a function, in a helper another
module uses, a narrowed `except`, an inverted flag) and harmless edits (a comment, a new function
nothing calls). The bugs check safety: every test that fails must be selected. The harmless edits
check cost: their selections should stay small, and any growth fails like a slowdown. The job
summary shows each scenario's selection, base and PR side by side.

The projects' tests run with the measured install's own `python` (its pytest and coverage.py), and
Go's with the workflow's pinned Go. The commands run in-process, against a second embedded FalkorDB
reached over a loopback port with `--host/--port`, as the action reaches a remote graph.

## Stand-ins for what isn't Auryn's code

The deep pass and embeddings each lean on something external and heavy. The benchmark replaces that
part, deterministically, and measures everything of Auryn's around it:

- **SCIP indexers** (scip-go, rust-analyzer, scip-typescript). Auryn finds each through its env
  override (`AURYN_SCIP_GO`, ...); the benchmark points those at `scip_tool.py`, which writes a pinned
  index from `scip/` instead of running the toolchain. The harness checks that every deep project
  really went deep, so a broken deep pass fails rather than looking fast. After changing the deep
  corpus, re-record (needs the three indexers):
  `python benchmarks/ci/scip_tool.py --corpus /tmp/bench-corpus`.
- **The embedding model.** A stub returns small vectors hashed from the text. The model's inference is
  third-party and far too slow under valgrind; what's measured is Auryn's embedding pipeline and the
  searches that use it.

Python's deep pass (jedi) isn't covered: it isn't SCIP, it's in-process third-party inference, and it
alone would take minutes under valgrind.

## Why it doesn't flake

- **Only counts are gated, never time.** Coverage collection's time is gated through the
  instructions of the test-runner processes it starts, and the number of tests it runs. Instruction counts repeat to about 0.1% (worst stage 0.3%)
  with a fixed hash seed and no parse pool. The database counts and answer sizes repeat exactly.
- **Each metric has a noise floor**, an absolute change it must also exceed (`compare.py` `METRICS`),
  so 3 → 4 queries (+33%) isn't a failure.
- **The base is measured in the same run** (a parallel job on the same image), by the PR's harness and on the PR's corpus. A stored
  baseline would drift with runner images; this can't.
- **The corpus is pinned** to exact commits of small public repos (`corpus.py`): about 60 files of
  Python, Go, TypeScript, Rust, Java and C, plus about 30 for the deep project. So are the SCIP
  indexes and the embedding stand-in.

## When it fails

The job summary lists what moved. A failing test not selected can't be accepted by the label below:
it's a correctness bug in test selection, not a trade-off. Fix it, or, if the scenario itself is
wrong, fix `TIA_SCENARIOS` in a PR of its own. The project doesn't accept performance regressions,
so fix the others too. The **`perf-regression-accepted`** label exists for a maintainer's rare,
explicit exception: with it, a re-run of the `bench / bench` job (it reads the labels when it runs)
passes, still showing the regressions. Don't add it to get a PR through.
When the PR merges, its numbers become the new baseline.

The summary also notes when the resulting graph differs from the base's: any label, id, edge or
property, ignoring timestamps, embedding vectors and Auryn's internal `_`-prefixed bookkeeping. A big drop in work next
to an output change is usually an output change, not a speedup.

A measurement that breaks also fails the check: a tool call that errors, a query the profiler
can't take, or a metric the base had and the PR lost. A broken benchmark can't pass as a fast one.

If the base can't be measured (for example, an Auryn entry point the harness uses changed), the run
reports "no baseline" and passes.

## History

Every merge to main appends its numbers to the `gh-pages` branch (`bench/`).
[github-action-benchmark](https://github.com/benchmark-action/github-action-benchmark) renders them
as trend charts once GitHub Pages serves that branch (Settings → Pages → `gh-pages`, `/`). The charts
are at `https://falkordb.github.io/Auryn/bench/`.

## Run it locally

Database counts, answer size and memory need only the embedded FalkorDB, so they run wherever it
does: macOS and recent Linux, not native Windows or Linux older than glibc 2.39 (Ubuntu 22.04):

```bash
python benchmarks/ci/corpus.py /tmp/bench-corpus     # rebuilds itself if corpus.py's spec changed
python benchmarks/ci/run.py --python .venv/bin/python --corpus /tmp/bench-corpus --out head.json --no-valgrind
# The baseline: THIS checkout's run.py, with the other checkout's interpreter (as CI does -- an older
# checkout may not have benchmarks/ci at all).
python benchmarks/ci/run.py --python ../base/.venv/bin/python --corpus /tmp/bench-corpus --out base.json --no-valgrind
python benchmarks/ci/compare.py --base base.json --head head.json
```

Instruction counts need Linux, valgrind ≥ 3.22 and a C compiler (drop `--no-valgrind`). On macOS,
run inside `ubuntu:24.04` with `apt install valgrind gcc`.

## Changing it

- **Add a stage:** add it to `harness.STAGES`, `run.STAGES` and `run._LONGEST_FIRST` (the
  cachegrind start order; a stage missing there raises), give it a title in
  `compare.STAGE_TITLES`, a function in `stage_cov.py` (its test id) and a place in
  `bench_stages.LINES` (what it starts from).
- **Add a test-impact scenario:** add it to `corpus.TIA_SCENARIOS` (the corpus rebuilds; `old` must
  occur exactly once). A new runner (Jest, Cargo): add a project under `tia/` in `corpus.SPEC`,
  scenarios for it, anything its suite needs to the workflow, and to `tia.py` its detection (`_kind`)
  and how to read the tests that fail at a commit, named as Auryn names them (`_failing`). A runner
  whose test processes aren't Python (JUnit's JVMs) goes in `run._CHILD_SKIP`: cachegrind would take
  too long on them, so it is gated on tests selected and tests missed only.
- **Change the corpus or the query list:** the PR gate is unaffected (it measures both sides on the
  PR's corpus and queries), but the history charts step, so do it in its own PR.
- `tests/benchmarks_ci/` runs in the normal suite. It checks that the counts repeat and that an
  injected regression fails the gate.

## Limits

- Instructions cover the Python process only. The database server's work is covered by the record
  counts, not by its CPU time.
- The corpus is small, so it doesn't exercise scale. A quadratic slowdown that only appears on large
  repos can pass. Scaling checks (1× vs 2× corpus) are a possible next step.
- Test-runner instructions cover Python processes only: Go's test binaries run but aren't counted
  (their tests-run count isn't either). The other runners (Jest, Vitest, Cargo, JUnit) aren't in the
  TIA stages yet.
- Not measured: the viewer; embedding-model inference and Python's deep pass (jedi), for the reasons
  under "Stand-ins" above; and the C#, Java and C++ deep passes, which build the project (Roslyn needs the .NET SDK; Java and
  C++ run the project's own build, opt-in in Auryn too) -- not something to execute on every PR.
