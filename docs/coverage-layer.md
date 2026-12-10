# Coverage layer (design and status)

Goal: attach test coverage to graph symbols, per test, for every language Auryn ingests, so a
blast-radius report can say which reached functions are covered, by which tests, and which tests
to run for a change. Unknown stays unknown: a function whose file is not in a report is never
reported as "not covered".

## Model

```
(:Test {id, name, granularity: case|file|suite|aggregate}) -[:COVERS {lines}]-> (symbol)
(:Test) -[:IS_FUNCTION]-> (the test's own function symbol, when it is in the graph)
```

Per-symbol totals (covered / total executable lines) are derived from all tests' reports.
`granularity` records what the report could resolve, so "this test covers it" is never claimed
when only "some test file covers it" is known.

## What this PR contains (pilot)

- `core/coverage.py`: lcov parser (`parse_lcov`, keeps `TN:` test names), line to symbol mapper
  (`attribute`, `covered_lines`, `symbols_with_spans`, `coverage_for_graph`), no graph writes yet.
- `core/impact.py`: fix. `symbols_in_ranges` did not follow `File -[:DEFINES]-> symbol`, which is
  how the Rust ingestor attaches functions and methods, so a changed Rust function could map to
  no symbol ("no graph symbols overlap") although the graph had callers. Regression test added.

## Pilot results (measured 2026-12-08, isolated embedded graphs)

Rust, FalkorDB `graph/src`, `cargo test -p graph --lib`, 933 tests each run in its own process
with its own profile and lcov (about 2 min on 8 parallel jobs):

| | |
|---|---|
| Symbols mapped to coverage | 4,067 of 4,943 |
| `Test` nodes / `COVERS` edges | 933 / 63,588 (avg 68 per test, max 696) |
| Test linked to its own function symbol | 893 of 933 (96%) |
| Per-test edges vs aggregate run | 3,052 covered functions both ways, 0 mismatches |
| Tests per covered function | median 3, p90 63, max 319; 1,152 covered by exactly one test |
| Tests to run for a change (changed + callers), 300 sampled | median 3.5 of 933 (0.4%), p90 118, max 317; 51 changes have no covering unit test |
| Name rule (`_looks_like_test`) found tests | 131 of 300 (counts only, not whether they are the right tests) |

Aggregate lcov, name rule vs coverage, 300 sampled changes:
Rust: the name rule says "no test coverage found" on 68 of 202 blast radii, and 59 of those have a
covered function. Python (Auryn `packages/`, `tests/core`): 262 of 262, and 254 of those have a
covered function (the tests live outside the ingested tree, so the name rule cannot see them).

Caveats: Rust is unit tests only (no flow tests), so "not covered" is overstated. The comparison
with the name rule is aggregate, not per-test precision. One test
(`parser::cypher::tests::non_literal_params_report_what_they_did_before`) fails when run alone: it
depends on state from other tests, so a per-test run must mark such a test unknown.

## Still to do, to finish the feature for all languages

1. **Parsers** (same `FileCoverage` record, nothing downstream changes): Cobertura/Clover XML (C#,
   PHP, Bash/kcov, C/C++ via gcovr), JaCoCo XML (Java, Kotlin), Go cover profile, coverage.py JSON
   with contexts (Python per-test). lcov covers Rust, Swift, C/C++/CUDA, TypeScript, Ruby, Julia.
2. **Per-test collection per language**, with test discovery and a runner that produces one report
   per test where the tool allows: Rust (one process per test; script exists only as a pilot),
   Python (dynamic contexts, one run), Go (`-run`), Java/Kotlin (JaCoCo per-test listener). File or
   suite granularity for TypeScript, C#, Ruby, PHP, Swift, C/C++, Julia. Aggregate only for Bash,
   SQL, Oracle. The Python contexts export was started but not finished.
3. **Persistence**: `Test` node and `COVERS` edge in `graph_model` (schema version bump and
   migration), index on `Test.id` (the pilot import took 80 s without one), batched writes,
   incremental resync behaviour (stale edges when a function changes), `delta == full` invariant.
4. **Test to own-symbol resolution** per language. Rust is a heuristic inside the pilot script, not
   in the module; Python tests outside the ingested tree do not resolve at all.
5. **Wire into `impact.py`, `auryn impact` and MCP**: `tests_covering` from `COVERS`, a
   covered / partial / not covered / unknown verdict per affected symbol, a tests-to-run list, an
   `evidence_of` or `tests_for` tool. Keep the name rule only as the fallback when no coverage is
   loaded.
6. **Import CLI** (for example `auryn coverage import`) with report path, root, format detection,
   and merging several reports.
7. **Robustness**: path normalisation (monorepo roots, Windows paths, symlinks, generated files),
   Rust generics and macros (several instantiations per line), reports whose commit differs from the
   graph's (warn), failed or order-dependent tests marked unknown, report size limits.
8. **Flow and integration tests** (for FalkorDB: server-side coverage across a suite): suite
   granularity first, per-case later.
9. **Validation**: one real project per language (16 plus SQL); ground truth for test selection by
   replaying historical PRs and checking that every test that failed is in the selected set;
   edge-count and size measurements on a large repo.
10. **Docs**: how to produce a report for each language, and a CI example.

## Decisions taken

Aggregate first but all languages through the parsers above; per-test is the target model;
tests identified and run one by one, the reports imported; Lean proofs and performance layers are
separate phases.
