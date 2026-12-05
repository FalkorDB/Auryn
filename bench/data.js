window.BENCHMARK_DATA = {
  "lastUpdate": 1796467492204,
  "repoUrl": "https://github.com/FalkorDB/Auryn",
  "entries": {
    "Auryn benchmarks": [
      {
        "commit": {
          "author": {
            "email": "swilly22@users.noreply.github.com",
            "name": "Roi Lipman",
            "username": "swilly22"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "ca4b59c78b17a15a31d86bf48768b76e4e8a24b9",
          "message": "ci: performance regression gate on every PR (deterministic work counts, >10% fails) (#925)\n\n* ci: performance regression gate on every PR (deterministic work counts, >10% fails)\n\nAdds a `bench` workflow that measures the PR and its base commit side by side\non the same runner and a pinned multi-language corpus, and fails if a work\ncount got more than 10% worse:\n\n- CPU instructions per stage (valgrind cachegrind; repeat to <=0.4% even\n  under CPU contention -- GC is frozen/disabled per stage and collected once\n  at its end, since allocation-count-triggered collections drift with timing)\n- DB records read (GRAPH.PROFILE records produced, summed per read query --\n  catches slow plans such as an all-node scan), DB read/write queries and\n  items written, MCP answer bytes, Python peak memory -- all exact or ~0.1%\n\nStages: cold ingest, no-op resync, one-commit resync, ~30 agent MCP tool\ncalls, and `auryn hook pre-tool-use` startup. Wall time is shown and charted,\nnever gated. Each metric also has an absolute noise floor. A\n`perf-regression-accepted` label passes an intended trade-off; a base that\ncan't be measured means no baseline, not a failure. Merges to main append to\ngh-pages (bench/) for github-action-benchmark trend charts.\n\ntests/benchmarks_ci runs in the normal suite: the counts repeat exactly and an\ninjected all-node-scan regression fails the gate.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): compile bytecode; measure native alone first, then cachegrind longest-first\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): smaller corpus (~60 files), cold-ingest cachegrind first\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): record per-process timings in the result env\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): start each cachegrind stage from a snapshot instead of replaying earlier stages\n\nThe native pass saves the state (graph file, parse cache, corpus, home) after\nevery stage; each cachegrind process restores the previous stage's snapshot and\nruns only its own stage -- cold, like a real `auryn sync` process. Removes ~25B\nuninstrumented instructions per side.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): a broken measurement fails the check instead of passing as a cheap one\n\nFrom review: tool errors, unprofilable queries, a crashed startup probe, a\nmissing cachegrind count, a failed vgmark build and a metric the base had but\nthe PR lost now all fail. Growth from a zero baseline past the noise floor\nregresses. The graph hash covers properties (path-normalized; corpus commit\ndates pinned). corpus.py builds atomically, records its spec, never deletes a\nforeign directory, confines archive paths and rejects empty entries. Workflow:\ncompile the editable workspace sources, queue (not cancel) runs on main, pin\ngithub-action-benchmark to a SHA. Tests: zero baseline, lost metric, and a\nrestored stage in another directory measuring what it did in place.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): don't count index-readiness polls; README: local baseline, stage order, hash scope\n\nawait_indexes polls db.indexes() until a background index build finishes, so\nthe poll count depends on server timing (114 vs 115 read queries on a loaded\nCI runner). Not work: the meter skips it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): tagged corpus marker; growth from zero renders; count setup_schema's index read\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): own the corpus staging dir; a caught profiling failure or a failed language still fails the run\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): a failed post-ingest hook fails the run too\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-05T12:42:41+02:00",
          "tree_id": "036bdfff1fcca8a28d86e41f618c87090b26f3d3",
          "url": "https://github.com/FalkorDB/Auryn/commit/ca4b59c78b17a15a31d86bf48768b76e4e8a24b9"
        },
        "date": 1796467491728,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 25560,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49019,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 318,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6635805210,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 20984672,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.8325,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 97499,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 160,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 46639,
            "unit": "records"
          },
          {
            "name": "Agent queries (MCP) — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "Agent queries (MCP) — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — CPU instructions",
            "value": 609998157,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4032445,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5198,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 42199,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 89,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 2018297150,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3339464,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1621,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 52,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 21326,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 51,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 747315714,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 201837,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.2107,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 957809024,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1875,
            "unit": "s"
          }
        ]
      }
    ]
  }
}