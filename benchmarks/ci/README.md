# CI benchmark gate

Every PR is measured against its base commit, on the same runner and the same pinned corpus. The
`bench` check fails if a **work count** got more than **10%** worse. It runs in parallel with the test
suite and takes about two minutes.

## What's measured

| Stage | What it does |
|---|---|
| Cold ingest | Ingest the corpus into an empty graph (fast pass, all languages, enrichments) |
| No-op resync | Re-ingest the unchanged corpus |
| One-commit resync | Edit two files (Python, Go), then re-ingest |
| Agent queries | ~30 MCP tool calls (`locate`, lexical `search_code`, `ask`, `related`, `path_between`, `get_entities`) through the real MCP server |
| Hook startup | One `auryn hook pre-tool-use` process: what an agent pays on every tool call |

| Metric | How | Gated |
|---|---|---|
| CPU instructions | valgrind cachegrind, per stage | yes |
| DB records read | `GRAPH.PROFILE` of every read query: records produced by each plan operator, summed. Catches slow query plans (an all-node scan) that cost the Python process nothing | yes |
| DB read / write queries, items written | Counted at the graph client | yes |
| Answer size | Bytes of MCP tool output, what an agent's context pays | yes |
| Python peak memory | tracemalloc | yes |
| Wall time | Shown and charted, **never gated**: it varies more than 10% between identical runs on shared runners | no |

## Why it doesn't flake

- **Only counts are gated, never time.** Instruction counts repeat to about 0.1% (worst stage 0.3%)
  with a fixed hash seed and no parse pool. The database counts and answer sizes repeat exactly.
- **Each metric has a noise floor**, an absolute change it must also exceed (`compare.py` `METRICS`),
  so 3 → 4 queries (+33%) isn't a failure.
- **The base is measured in the same job**, by the PR's harness and on the PR's corpus. A stored
  baseline would drift with runner images; this can't.
- **The corpus is pinned** to exact commits of small public repos (`corpus.py`): about 60 files of
  Python, Go, TypeScript, Rust, Java and C.

## When it fails

The job summary lists what moved. If the regression is an intended trade-off, add the
**`perf-regression-accepted`** label: the check re-runs and passes, still showing the regressions.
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
  cachegrind start order; a stage missing there raises), and give it a title in
  `compare.STAGE_TITLES`.
- **Change the corpus or the query list:** the PR gate is unaffected (it measures both sides on the
  PR's corpus and queries), but the history charts step, so do it in its own PR.
- `tests/benchmarks_ci/` runs in the normal suite. It checks that the counts repeat and that an
  injected regression fails the gate.

## Limits

- Instructions cover the Python process only. The database server's work is covered by the record
  counts, not by its CPU time.
- The corpus is small, so it doesn't exercise scale. A quadratic slowdown that only appears on large
  repos can pass. Scaling checks (1× vs 2× corpus) are a possible next step.
- Embeddings, deep (SCIP) passes and the viewer aren't measured. They need models or toolchains the
  runner doesn't have.
