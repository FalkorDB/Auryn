window.BENCHMARK_DATA = {
  "lastUpdate": 1797341865148,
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
      },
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
          "id": "7c2a4f43c27119fa838c1ddaa6a28c0a7b976a6c",
          "message": "chore(deps): require falkordblite>=0.13.1 so embedded mode works on Ubuntu 22.04 (#926)\n\n* chore(deps): require falkordblite>=0.13.1 so embedded mode works on Ubuntu 22.04\n\nfalkordblite 0.13.1 ships manylinux_2_34 wheels that bundle FalkorDB's RHEL 9\nmodule (glibc 2.34). Embedded mode now works on Ubuntu 22.04, Debian 12,\nRHEL 9 and Amazon Linux 2023. Before it, pip fell back to the sdist there and\nthe server failed to load the module (GLIBCXX_3.4.31 not found).\n\nRaises the floor in the embedded extra, the dev dependency group, and both\nauto-install specs. The lock moves from falkordblite 0.10.0 (FalkorDB 4.x) to\n0.13.1 (FalkorDB 6.2), so CI now tests the engine that fresh installs get.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): upgrade an installed optional dependency older than its floor\n\nensure_importable only installed a missing module, so an existing\nfalkordblite 0.10 (which can't start its server on Ubuntu 22.04) was never\nupgraded to 0.13.1. A plain `name>=X` spec is now checked against the\ninstalled distribution before the import. An older version is upgraded\nunder the same opt-out as auto-install, or kept with a warning that names\nthe upgrade.\n\nAlso corrects the platform notes in the root pyproject and README:\nembedded runs on glibc >= 2.34 Linux and Apple-silicon macOS.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(deps): skip falkordblite on Intel macOS; upgrade hint targets Auryn's env\n\nfalkordblite 0.13.1 has no Intel-macOS wheel and refuses to build there, so\nan unconditional dependency broke `uv sync` (and `[embedded]` installs) on\nIntel Macs. The 0.10 wheel installed there but held arm64-only binaries.\nThe dev dependency and the embedded extra now skip Intel macOS.\n\nThe keep-old-version warning now prints the install command for Auryn's own\ninterpreter (uv pip --python / python -m pip), not a bare `pip` that can hit\nanother environment, e.g. under `uv tool install`.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): gate embedded mode to where falkordblite ships; PEP 440 floor\n\n- falkordblite markers: Linux or Apple-silicon macOS. `sys_platform !=\n  'darwin'` also matched native Windows, which has no falkordblite build.\n- Intel macOS is gated like native Windows (IS_INTEL_MAC): install,\n  ensure_server, serve and quickstart stop with a message that points to a\n  remote FalkorDB, instead of attempting an install that can't succeed.\n- The version floor treats a pre-release or dev build of the floor release\n  (0.13.1rc1 for >=0.13.1) as below it, as PEP 440 does.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test: skip DB-backed tests wherever there's no embedded FalkorDB\n\nThe embedded test fixture skipped only on native Windows. With falkordblite\nnow absent on Intel macOS, it uses local_backend_supported() so DB-backed\ntests skip there too, instead of raising RuntimeError. The keep-old-version\nwarning test now asserts the full interpreter-targeted install command.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): name the real unsupported platform; gate old-glibc Linux\n\n- platform_support.unsupported_platform() names why the local backend can't\n  run: native Windows, an Intel Mac, an x86_64 Python under Rosetta (it\n  suggests a native arm64 Python), or Linux with glibc older than 2.34. The\n  install prompt, quickstart and server_manager all use it. Before, the\n  install prompt said \"Native Windows\" and suggested WSL2 on Intel Macs.\n- Old-glibc Linux (Ubuntu 20.04, RHEL 8) is gated with a friendly message\n  instead of falling back to a source build. glibc is read via\n  os.confstr(\"CS_GNU_LIBC_VERSION\"), and an unknown libc is never gated.\n- A version-floor upgrade whose installer can't start (OSError) keeps the\n  importable old version instead of failing the import.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: interactive install on Windows still offers WSL2; ask for a restart after upgrading a loaded module\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: quote the printed upgrade command so >= isn't a shell redirect\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: quote the upgrade command's spec for cmd.exe/PowerShell too\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-05T12:53:40+02:00",
          "tree_id": "789a7ed1cecf2f893b046f06357e5097e7972ab4",
          "url": "https://github.com/FalkorDB/Auryn/commit/7c2a4f43c27119fa838c1ddaa6a28c0a7b976a6c"
        },
        "date": 1796468143912,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 26902,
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
            "value": 6336113553,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21206252,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.1614,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 99501,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 160,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 46899,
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
            "value": 468112885,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4035733,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4757,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 43945,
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
            "value": 1679005231,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3373313,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1199,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 52,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 22947,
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
            "value": 708915383,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 224620,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.2212,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 957994022,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2327,
            "unit": "s"
          }
        ]
      },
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
          "id": "21e34307d31dd330dd127301d3f0b16f20378625",
          "message": "ci(bench): cover the deep (SCIP) pass and embeddings (#929)\n\n* ci(bench): cover the deep (SCIP) pass and embeddings\n\nDeep: a separate Go+Rust+TypeScript project (real manifests, its own graph)\ngets a fast pass (unmeasured setup), then the measured deep pass. The SCIP\nindexers are replayed from pinned, gzipped indexes (scip_tool.py, recorded\nonce with the real tools from a neutral path) through Auryn's own\nAURYN_SCIP_* overrides, so everything Auryn does with an index is measured\nand the toolchains aren't. On the real corpus every deep project must reach\ndepth=deep, so a broken deep pass fails instead of reading as a speedup.\n\nEmbeddings: embed_graph with a deterministic stub embedder (16-d vectors\nhashed from the text); semantic and hybrid search_code join the queries.\n\nThe DB meter now also counts queries the server rejects (e.g. ~160 'already\nexists' index creates per no-op resync, #928).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): return to the commit after creating gh-pages (detached checkout has no previous branch)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): measure the PR and the base on two runners in parallel\n\nWith the deep and embed stages each side is ~7 cachegrind processes; on one\n4-core runner the job took 199s. Two measure jobs (matrix) + a compare job\nnamed bench (the required check).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): harden the deep/embed stages and recording (review)\n\nDeep: the expected project set must all reach depth=deep. Embed: must embed\nand bring its index up. Semantic/hybrid search must find something.\nRecording: staged and swapped in only on success, under the same depth\nguard, honours Auryn's own indexer overrides, accepts the cwd fallback\noutput, refuses a tool running twice. Workflow: fail-fast off; instruction\ncounts aren't compared across valgrind versions. Setup steps check for\nunprofiled reads too; readiness polls are skipped on the error path.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(bench): review nits (test name, README C# wording, absolute indexer path)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* scip_tool: resolve a bare indexer override through PATH\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-05T13:56:04+02:00",
          "tree_id": "644a8c9c4574fb2ce2072ee37445da6b49f959e9",
          "url": "https://github.com/FalkorDB/Auryn/commit/21e34307d31dd330dd127301d3f0b16f20378625"
        },
        "date": 1796471877788,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 168,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 21125,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 259,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2162387559,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2272579,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2009,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329532662,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2844,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 288,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 26902,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49019,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 424,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6334388531,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21330588,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4587,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487954934,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4080887,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4214,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 43945,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 380,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1683166689,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3371657,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9449,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 52,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 22947,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 215,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 708066193,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223471,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1759,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958138902,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1862,
            "unit": "s"
          }
        ]
      },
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
          "id": "7c8986d561a26bb9e902e05503f1f8dc69e6b526",
          "message": "perf(core): a no-op resync writes nothing and reads a few dozen records (#930)\n\n* perf(core): a no-op resync writes nothing and reads a few dozen records (#928)\n\n- Pure post hooks: GraphEnrichment(pure=True) on the 13 built-in hooks; a\n  verified no-op (no language delta, no cleanup) whose stamp matches skips\n  them and the lexical backfill. Stamp (a file under AURYN_HOME/run, not the\n  graph): tree sha, hook set + toggles + plugin versions, graph totals;\n  written only after a fully successful pass. Local/third-party hooks still\n  run unless pure. --force-hooks / AURYN_FORCE_HOOKS=1 / --only-hook run all.\n- Stale-language probe: this project's Project node (index seek) instead of\n  an all-node prefix scan that also let other repos trigger a cleanup.\n- C/C++ empty-Project sweep only for a language that took the cleanup path.\n- setup_schema: one catalog read, create only what's missing.\n- purge_git_info: no DETACH DELETE for an empty label.\n- Tests: per-test AURYN_HOME moves outside tmp_path (runtime state written\n  between two ingests of tmp_path showed up as a tree change).\n\nBenchmark corpus vs main: no-op 51 -> 0 writes, 22,947 -> 47 records read;\none-commit resync -37% records; identical graphs. No schema change.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: address review (#930)\n\n- A pure hook ordered after a non-pure one runs (the non-pure one may have changed its input).\n- Pending (background) or failed deep work is never a no-op and is never stamped; neither is a\n  failed language pass. The stamp is cleared before hooks run, so a failed forced run is retried.\n- The stamp also covers the source filter, a hash of each pure hook's module (edited local hooks),\n  and the index catalog (a dropped lexical index is rebuilt).\n- The lexical index's readiness result is passed through, not assumed.\n- --force-hooks is process-local (no env var for spawned daemons to inherit).\n- docker/orm/grpc hooks raise on a database or listing failure instead of returning nothing.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* tests: --force-hooks through the CLI callback; docker/orm failure propagation\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: async deep, impure-hook lexical, deps policy, guarded catalog read, loaded-code digest\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: discover hooks once per sync; plugin versions from the dist-info name\n\nThe stamp's extra entry-point scans and METADATA parsing put the no-op resync's CPU over the\nbench gate (+11%). Hooks are now discovered once and shared by the stamp, the hook run and the\nlexical check; plugin versions reuse the discovered entry points.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: identity-keyed hook digests (any callable); explicit deps policy in its test\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: digest a callable object's class module; egg-info plugin versions\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: stamp keyed by server (host:port) and records each pure hook's phase\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: generated-file policy in the stamp; prune month-old stamps\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* no-op resync: log a failed stamp prune\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-05T15:31:26+02:00",
          "tree_id": "add398fab00c772cedcc383b0ac84b9f1b365def",
          "url": "https://github.com/FalkorDB/Auryn/commit/7c8986d561a26bb9e902e05503f1f8dc69e6b526"
        },
        "date": 1796477620936,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16171,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2138440964,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2272365,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5884,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329624433,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3997,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 278,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23504,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49019,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6323051217,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21294578,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.6828,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487929084,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4080355,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.588,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 180,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1642564886,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355005,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2429,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 671644659,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217120,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1484,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958759196,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2641,
            "unit": "s"
          }
        ]
      },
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
          "id": "59f5cb6ddb35582189a6f8dc9908f2ffab7ab84e",
          "message": "docs(readme): state the required Python version next to the install command (#931)\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-05T19:44:09+02:00",
          "tree_id": "38f11153683632c7e41053c39a4a0fb1ddc517c8",
          "url": "https://github.com/FalkorDB/Auryn/commit/59f5cb6ddb35582189a6f8dc9908f2ffab7ab84e"
        },
        "date": 1796492803326,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16171,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2140312467,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2270178,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3812,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329714730,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3649,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 278,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23504,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49019,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6322591110,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21293901,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.1487,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487979305,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4079637,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5109,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 180,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1645921916,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3354909,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0266,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 671689784,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216854,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1178,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958756882,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2215,
            "unit": "s"
          }
        ]
      },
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
          "id": "3555e81895e412e24fe806499bd945db36b32b09",
          "message": "feat(grpc): cross-language handlers via indirect, external, and registration patterns (#937)\n\nThe gRPC contract stitch links `caller ─CALLS_RPC→ RpcMethod ←IMPLEMENTS_RPC─ handler` so reachability\ncrosses the language boundary. On a real 10-service polyglot app (Online Boutique: Go/C#/Python/Node/Java)\nonly 5/10 handlers resolved -- three detection gaps, now closed:\n\n- Transitive inheritance: a handler reached through an intermediate project base resolves, via EXACT\n  inheritance-edge targets (same-named bases in different packages can't cross-link).\n- External supertype names: a build-generated `*ImplBase`/`*Servicer` outside the repo is preserved as a\n  property and matched by name (Java), as a leaf (never traversed into a lookalike).\n- Object-literal registration (Node `server.addService(X.service, {charge: handler})`): recorded on the\n  REGISTRAR's Module node as a `handler_registrations` list -- the re-emitted side, so an incremental\n  resync stays correct -- with NO new edge type and NO new label. The agent-facing edge stays IMPLEMENTS_RPC.\n\nNet: 10/10 services, every rpc implemented, completing the SCA-blind chain\n`checkoutservice chargeCard (Go) → Charge → ChargeServiceHandler (Node)`.\n\nHardened across five review rounds (Copilot, cubic, CodeRabbit): combined method+function uniqueness,\nmarker-authoritative service descriptor, `.bind`-only reference unwrap, TS transparent-wrapper/comment/\nspread/duplicate-key handling, deduped report count. 139 tests; TS incremental-equivalence oracle green.",
          "timestamp": "2026-12-05T23:24:32+02:00",
          "tree_id": "873fdb36ae06c5c44d9b1da73580005443b87f29",
          "url": "https://github.com/FalkorDB/Auryn/commit/3555e81895e412e24fe806499bd945db36b32b09"
        },
        "date": 1796505983340,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16171,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2150052107,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2300421,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.179,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329620475,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3022,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 278,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23504,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6347636579,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21308929,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.6409,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487927621,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4079122,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4284,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 180,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1642126205,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355323,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.889,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 672962184,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217208,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0975,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958758587,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1928,
            "unit": "s"
          }
        ]
      },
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
          "id": "fe98c504ab94cc684cbc261ad817159645d3bb37",
          "message": "feat(python): capture HTTP-client calls (requests/httpx) as CALLS_API (#938)\n\nAdds the Python caller side of the HTTP seam (ADR 0006): requests/httpx calls become route-keyed CALLS_API, so a Python service calling another service's endpoint is now visible to cross-service reachability. Precise detection (import-bound receiver, param-shadow aware, position-aware URL resolution, single-pass so no ingest-CPU regression). Validated on OWASP crAPI: the cross-language chain _validate_jwt (Python) -> /identity/api/auth/verify -> verifyJwtToken (Java) stitches, plus 5 more Python->Java/Go links. 147 python+http tests.",
          "timestamp": "2026-12-06T10:06:03+02:00",
          "tree_id": "85ad4ceb490edbe67b153d6cee35fd239648b7ac",
          "url": "https://github.com/FalkorDB/Auryn/commit/fe98c504ab94cc684cbc261ad817159645d3bb37"
        },
        "date": 1796544495368,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16171,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2150153518,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2302445,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.4905,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329682415,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3671,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23504,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6364073796,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21483095,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.4927,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487938152,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4081101,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5436,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1650758147,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355377,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.101,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 676682515,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216753,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1226,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958756882,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2465,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "b6f2c42a586f554de7352d337ebccbc0190c8d0d",
          "message": "fix(rust): one label per extern placeholder, so no call edge misses it (#939)\n\nA path call `Arc::clone(&a)` made its `extern://rust/Arc::clone` placeholder a\nFunction while a method call `self.a.clone()` on an Arc receiver made the same\nid a Method. The node is written once with whichever label came first, so the\nother call sites' CALLS edges failed the writer's endpoint MATCH and were\nskipped (\"had a missing endpoint\" warnings).\n\nThe label of a path call's placeholder now comes from the path alone: Method\nwhen the segment before the name is a type (capitalized or a primitive), and\nFunction when it is a module. On FalkorDB this restores 26 CALLS edges and\nclears every missing-endpoint warning of the Rust pass.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-06T10:17:18+02:00",
          "tree_id": "2ee0159dcdf9db624b3e20ac4c8db3e567767f75",
          "url": "https://github.com/FalkorDB/Auryn/commit/b6f2c42a586f554de7352d337ebccbc0190c8d0d"
        },
        "date": 1796545156635,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16179,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2150716694,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2302123,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2239,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329610792,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3044,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23496,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6362194798,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21652870,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.7301,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487985156,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4078714,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4542,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1648093417,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355651,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9195,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 676563612,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216392,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0989,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958758576,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2085,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "938abd2061a097cca819d77bb8034ffd92b07ce5",
          "message": "fix(rust): exclude nested functions from SCIP caller attribution (#935)\n\n* fix(rust): exclude nested functions from SCIP caller attribution\n\n* perf(scip): binary-search merged exclusion ranges\n\n* refactor(rust): collect nested SCIP spans during macro scan\n\n* docs(changelog): add the #935 entry (nested-fn SCIP caller attribution)\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-06T11:41:55+02:00",
          "tree_id": "26218fab9b0992b64c0763ea88b2d6bf60b8c235",
          "url": "https://github.com/FalkorDB/Auryn/commit/938abd2061a097cca819d77bb8034ffd92b07ce5"
        },
        "date": 1796550252952,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16179,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2142282928,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2305261,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5101,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329701365,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3614,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23496,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6354451031,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21654299,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5382,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487876451,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4080843,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5501,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1651356118,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355662,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.166,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 677315913,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217090,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1433,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958756884,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2458,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "47faad1dd89cd49868082fadab6fef916bfd11bc",
          "message": "fix(rust): a turbofish path call no longer binds to the caller's own method (#942)\n\n`Vec::<u8>::new()` parsed its owner (a generic_type) to no qualifier, which\nresolution reads as `Self::`, so inside `impl Pool` the call became an edge\nto `Pool::new`. The parser now drops the owner's type arguments: the call\nresolves against `Vec` like `Vec::new()` does. On FalkorDB this removes 24\nwrong CALLS edges, resolves calls such as `Matrix::<bool>::new` to\n`Matrix::new`, and folds 15 turbofish placeholder ids into their plain form.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-06T11:49:35+02:00",
          "tree_id": "68ee0841d37cff993bad6dcd56354d552e1ed201",
          "url": "https://github.com/FalkorDB/Auryn/commit/47faad1dd89cd49868082fadab6fef916bfd11bc"
        },
        "date": 1796550684795,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16179,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2142196455,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2305010,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.177,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329617102,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2863,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23496,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6356142292,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21613437,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4362,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487986100,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4077194,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4178,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1649277128,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355390,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.86,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 677204825,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216820,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0946,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958758583,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1931,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "6f5a1949696ca374059786c10ec8ae39683b76be",
          "message": "fix(rust,csharp): an unavailable deep tool leaves the fast graph at this commit alone (#940)\n\nWhen rust-analyzer or Roslyn couldn't run, the deep phase fell back to a full\ntree-sitter recompute even when the graph already was the fast pass at the\ntarget commit -- exactly what that recompute produces. Every resync on a\nmachine without the tool re-parsed the project, rewrote every extern://\nplaceholder (outside the id prefix, so always counted new) and, for Rust,\ndeleted and re-created the cargo DEPENDS_ON edges. Go, Java, C++ and\nTypeScript already returned a no-op here (their `_fall_back`); Rust and C#\nnow do too.\n\nOn FalkorDB an unchanged-tree Rust deep phase drops from 39 write and 43\nread queries to 0 writes and 4 reads (1.6 s -> 0.6 s).\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-06T11:50:40+02:00",
          "tree_id": "90f1e5c24ab88c611eba5f44fe1f0b398feaf90d",
          "url": "https://github.com/FalkorDB/Auryn/commit/6f5a1949696ca374059786c10ec8ae39683b76be"
        },
        "date": 1796550822059,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16179,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2143831750,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 2303970,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.4913,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329681924,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3525,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23496,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6356708965,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 21614450,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.4984,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487850570,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4078722,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5393,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1650601160,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355290,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1764,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 677297177,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217149,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1309,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958756881,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2447,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "9ebd6b7382a3b2a41f32e74b60147c7fd7892896",
          "message": "fix(rust): respect local let callback shadowing (#934)\n\n* fix(rust): respect local let callback shadowing\n\n* fix(rust): handle competing imports with linear binding storage\n\n* fix(rust): scope local items and control-flow bindings\n\n* test(rust): verify shadowed calls are still counted\n\n* docs(changelog): add the #934 entry (local let-shadowing call resolution)\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-06T11:52:23+02:00",
          "tree_id": "9f8291fa0b8f983bd4b1afe4c4ddbbeee6af08a5",
          "url": "https://github.com/FalkorDB/Auryn/commit/9ebd6b7382a3b2a41f32e74b60147c7fd7892896"
        },
        "date": 1796550947341,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16179,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2156917203,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3684017,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.4907,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329659684,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3686,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23496,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6371182941,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23013067,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5491,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487938135,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4079466,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5349,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1649478083,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355635,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1169,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 677328744,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216753,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1234,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958758585,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2398,
            "unit": "s"
          }
        ]
      },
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
          "id": "563db3baf8c5620b662910c4c3efb4d3ac936b9b",
          "message": "ci: require a CHANGELOG entry for package-source PRs (skip-changelog label to opt out) (#944)\n\nFour external contributions in a row quietly shipped a package-source fix with no CHANGELOG entry\n(#934/#935/#936/#940). This fails a PR that touches packages/*/src/** without updating CHANGELOG.md,\nwith a 'skip-changelog' label escape hatch for the rare change that doesn't warrant one. Test-only,\ndocs, and tooling PRs don't trigger it.\n\nCo-authored-by: Claude Opus 4.8 <noreply@anthropic.com>",
          "timestamp": "2026-12-06T11:55:16+02:00",
          "tree_id": "124b2cd0cd56b8ed2f772b762bbd50cf381b423a",
          "url": "https://github.com/FalkorDB/Auryn/commit/563db3baf8c5620b662910c4c3efb4d3ac936b9b"
        },
        "date": 1796551056827,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 159,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16179,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2158662749,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3685729,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.1606,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329629702,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3014,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 280,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23496,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6370941431,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23015054,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4635,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487892786,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4079993,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4114,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 183,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27633,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1649286210,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3355229,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8586,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 677538046,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216626,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0944,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958756890,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.189,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "083fe597ae48a278f1d93934154d46fda04ef2c2",
          "message": "feat(rust): type aliases are nodes; calls and impls resolve through them (#943)\n\n* feat(rust): type aliases are nodes, and calls and impls resolve through them\n\n`type CowBTree<..> = PageTree<..>;` was invisible to the fast pass, so\n`CowBTree::from_sorted()` became a fake `extern://rust/CowBTree::from_sorted`\nplaceholder and `impl Default for CowBTree` landed on a foreign-type stub.\n\n- A `TypeAlias` node (with its right-hand side as `aliased`) and a\n  DEPENDS_ON to the project type it names.\n- Path calls, typed receivers and impls on an alias of a project type\n  bind to the aliased type's methods.\n- A call through an alias of an external type is named by that type\n  (`Map::new()` with `type Map = HashMap<..>` -> `HashMap::new`); a\n  non-path alias (tuple, raw pointer) names nothing and is dropped.\n- A real type wins a name tie over a same-named alias, so an alias in\n  an unrelated module cannot capture a real type's impl.\n- Incremental: callers and impl methods bound through an alias carry a\n  DEPENDS_ON to it, and an alias always counts as changed (its id\n  survives a retarget), so retargeting it re-resolves them. The Rust\n  differential corpus gains c26-c33 covering edit, retarget, delete,\n  impl-through-alias and foreign-alias retarget.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): aliases bind only through a type path; every alias link is a dependency\n\nReview fixes for the TypeAlias support:\n\n- A composite alias (`(Pool, u8)`, `[Item; 2]`, `*mut Wrapper`) no longer\n  binds calls, receivers or impls to its element/pointee type: an alias\n  binds only when its right-hand side is a type path. A qualified target\n  (`crate::pool::Pool`) resolves by its last segment; a leading `::` is\n  accepted; a non-project-rooted path stays foreign.\n- Every alias in a chain (`A = B = Pool`) is a DEPENDS_ON of what binds\n  through it, so retargeting the inner link re-resolves on a resync.\n- A receiver bound to a local impl on a foreign alias records its alias\n  dependency too.\n- New Rust displaced_caller_files hook: pulls the impl files of an emitted\n  alias's old target (methodless `impl Marker for R {}`), and the referencers\n  of an alias whose name a newly added real type takes.\n- Core read-back claims every type_impl_rels edge an emit file authored,\n  even when the source type's file is not re-emitted. This also fixes an\n  existing gap on main: moving a methodless impl to another type left the\n  old IMPLEMENTS edge (reproduced with differential steps c41-c42).\n- Differential corpus gains c34-c42; drop an unused import.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): a call through an alias depends on it even when it resolves to nothing\n\nA call whose path qualifier or receiver type names an alias now carries a\nDEPENDS_ON to every alias of the chain whatever it resolves to, so\n`type P = (u8, u8); P::default()` (dropped) re-resolves when P is\nretargeted to a real type. This replaces the per-return `_via_alias`\nplumbing. The turbofish alias call is tested on its own (with\nunresolved_calls == 0), and the differential corpus gains c43-c44.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): alias projections, parameters and placeholder callers\n\nSecond round of review fixes:\n\n- `Foo<T>::Assoc<U>` (an associated-type projection) and `type Identity<T> = T`\n  (the alias's own parameter) bind nothing.\n- A chain into a foreign alias (`Alias = Map`, `impl Tally for Map`) reaches\n  the local impl's stub method for path calls and typed receivers.\n- The displacement hook also considers the aliases emit files defined\n  BEFORE the edit (a renamed alias's methodless impl loses its edge),\n  traverses alias chains without a hop cap, and pulls the callers of an\n  `extern://rust/<Name>::..` placeholder when a type named <Name> is added.\n- Differential corpus gains c45-c50.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-06T13:02:12+02:00",
          "tree_id": "74f1b63bd3153cde2739e55baeab98bb34787a54",
          "url": "https://github.com/FalkorDB/Auryn/commit/083fe597ae48a278f1d93934154d46fda04ef2c2"
        },
        "date": 1796555065340,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 161,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16221,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2171694854,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3700535,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5225,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329697580,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3473,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 282,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23518,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6383536858,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23134315,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5608,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 487932229,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4079993,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5341,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 185,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27699,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1657390409,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3364858,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.154,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 682811356,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217041,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1348,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958756883,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2361,
            "unit": "s"
          }
        ]
      },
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
          "id": "d1b673024265b23d44cc75cd4eb5dd14eb30de3e",
          "message": "feat(cve): reachable-CVE analysis — SBOM → OSV → reachability, CLI + MCP (#946)\n\nOn-demand reachable-CVE layer: reads the tree's dependency manifests, looks each up in the public OSV database, and keeps only the CVEs whose package is reachable from an entrypoint in the ingested graph. Report-time only; nothing CVE-specific is persisted. crAPI: 1661 deps → 540 known CVEs → 7 reachable (~99% noise cut). Three AI-review rounds addressed.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)",
          "timestamp": "2026-12-06T14:08:35+02:00",
          "tree_id": "23569f764ffbd851f2c1d2eb400716f9081d1039",
          "url": "https://github.com/FalkorDB/Auryn/commit/d1b673024265b23d44cc75cd4eb5dd14eb30de3e"
        },
        "date": 1796559010651,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 161,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16221,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2170616744,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3686471,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0058,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329664868,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2317,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 282,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23518,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6387362127,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23008777,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 2.9158,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 494788166,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4123630,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3594,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 185,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27699,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1654665954,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3364820,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.7171,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 682771639,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 216626,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0772,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958914848,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1594,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "b67aad9d2d947b02748af99c84e96deda38e95d4",
          "message": "fix(mcp): a read of a never-built graph returns the empty-graph hint (#948)\n\nA read of a never-written graph key (fresh install, or a FLUSHALL that wiped it) now returns the empty-graph hint naming the recovery step, instead of FalkorDB's raw 'Invalid graph operation on empty key'. Review fixes folded in: match the full error phrase (so a symbol named 'empty key' still surfaces its real error) + test isolation.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)",
          "timestamp": "2026-12-06T15:12:44+02:00",
          "tree_id": "25b20caf07a833bd707cf8c7c7741cdab6e51b6f",
          "url": "https://github.com/FalkorDB/Auryn/commit/b67aad9d2d947b02748af99c84e96deda38e95d4"
        },
        "date": 1796562859111,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 161,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16221,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2171698961,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3688285,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 0.9917,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329728930,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2542,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 282,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23518,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6386787191,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23092903,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 2.9897,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 494787325,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4123366,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3738,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 185,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27699,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1657658675,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3365072,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.7541,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 682619588,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217334,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0793,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958914232,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1689,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "18a2ff996bc16d71c06a521ddff12a735bb83b46",
          "message": "fix(ask): resolve a node id passed back to ask as a whole (#949)\n\nThe ambiguity reply tells the user to 'call again with ... (or id)'; pasting that id back previously gave a confident answer about a DIFFERENT symbol (the tokenizer split the id at '(' and matched a word from its parameter list). ask now extracts a written-out scheme:// id whole and resolves it as the top candidate, including ids wrapped in backticks or (...).\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)",
          "timestamp": "2026-12-06T15:20:10+02:00",
          "tree_id": "d8182fd2d657fe992d6024c3eb18233c34aa92ec",
          "url": "https://github.com/FalkorDB/Auryn/commit/18a2ff996bc16d71c06a521ddff12a735bb83b46"
        },
        "date": 1796563311864,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 161,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16221,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2170238934,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3686764,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0265,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329787395,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2604,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 282,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23518,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6385244159,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23051455,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.0818,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 494803410,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4124816,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3949,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 185,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27699,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1654828278,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3364624,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.7716,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 682563171,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217049,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0801,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 958917701,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1838,
            "unit": "s"
          }
        ]
      },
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
          "id": "d2c60cf2da8603f4909b3055f057a79ce467f3d1",
          "message": "feat(graphql): GraphQL seam linking client operations to resolvers across languages (#952)\n\n* feat(graphql): GraphQL seam linking client operations to resolvers across languages\n\nNew `auryn-graphql` plugin (hook `graphql-schema`) that maps each GraphQL schema\nroot field onto the HTTP seam's vocabulary -- no new labels or relationship types:\n\n  client -CALLS_API-> APIEndpoint {route: Query.user, protocol: graphql} <-EXPOSES_ENDPOINT- resolver\n  client -INVOKES {via: graphql}-> resolver\n\n- core/graphql_seam.py: dependency-free SDL / operation / embedded-`gql` parsing.\n- Schema from .graphql/.gql/.graphqls files and `gql` literals; clients from inline\n  or module-level `gql` documents (constant credited to the functions that use it);\n  resolvers from methods on root types (Strawberry, graphql-ruby, Graphene,\n  gqlgen), Ariadne decorators and graphql-js/Apollo resolver maps.\n- Module-level text is read only when a repo-level gate sees GraphQL (SDL file,\n  gql in a body, GraphQL import, or GraphQL in a manifest) -- non-GraphQL repos\n  pay no file reads.\n- http stitch: skip protocol-tagged endpoints so the two seams own their layers.\n\nCloses #951\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): multi-repo ownership, parser correctness, resolver conventions (review)\n\nAddresses the AI review on #952:\n- Links are rebuilt graph-wide from facts stored in the graph; module-level\n  facts (document constants, resolver maps) are persisted on the Module node\n  (`graphql_facts`), so stitching one repo never drops another repo's links,\n  and a client ingested before its schema links once the schema arrives.\n- The contract is reconciled per owner (`declared_by`): endpoints are MERGEd\n  in place, deleted only once no owner declares them; a partial SDL read keeps\n  the previous contract. Everything is computed before anything is written.\n- Parser: directive/argument contents are not fields; SDL detection uses\n  top-level definitions only; operation type from the leading keyword;\n  variable-default braces skipped; root-level fragments expanded (cycle-safe);\n  escaped quotes and commented-out documents handled; assignments split across\n  lines recognized.\n- Matching is exact (case-sensitive) for documents; resolver conventions add\n  snake_case->camelCase, `QueryType`/`Types::QueryType`, and fold case only\n  when unambiguous. Resolver-map entries naming a function (incl. shorthand)\n  link that function. Document constants resolve per module; an ambiguous\n  name links nothing. Module lookup is scoped to this source's project.\n- Hook order 300 (after HTTP) so a pair linked via both protocols keeps a\n  GraphQL-owned INVOKES; coexistence test asserts both after every stitch.\n- CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(graphql): no GraphQL work for repos that don't use GraphQL\n\nThe hook runs after every ingest of every repo; the bench gate caught it\nreading ~10k records per ingest on a GraphQL-free corpus (a graph-wide\nIMPORTS scan + an all-node callable scan). Gate first on signals that cost\nno graph reads -- a schema file in the listing, or a GraphQL library named\nin a dependency manifest -- and otherwise only clean up what this source\ncontributed before. Callables are fetched with per-label scans. Bench corpus:\nstitch reads 9,999 -> 70 records.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): review round 2 -- fresh graphs, read failures, cleanup, atomic ownership\n\n- Schema setup runs before the first read, so a schema-only repo on a fresh\n  graph mints its contract.\n- SDL: the type body brace is found past balanced directive arguments\n  (`@auth(config: {..})`).\n- Host text: a small lexer masks comments and ordinary strings (trailing `//`,\n  `\"src/*\"`, a tag inside a string), keeping `${...}` interpolations live.\n- Fragment expansion is memoized (linear for shared fragments).\n- An unreadable host file or manifest never shrinks a source's contribution:\n  ownership/facts are left as is.\n- Stale module facts are excluded from the link build in the same run; a repo\n  that drops GraphQL is cleaned up via a prior-contribution probe (owner,\n  facts, or links from its nodes), still with no scans for GraphQL-free graphs.\n- `declared_by` is updated in one Cypher statement relative to stored state,\n  so concurrent stitches can't overwrite each other's owners.\n- Project ties are treated as unknown (no fact writes); \"inside a callable\" is\n  decided by position; named resolver targets are looked up by name; Unicode\n  identifiers in object keys.\n- Docs reference the current MCP tools.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): review round 3 -- atomic endpoint writes, host-aware brace scan, retries\n\n- Endpoints are created and their owners updated in ONE statement; owner-less\n  endpoints are deleted only among the rows that statement touched (no global\n  sweep), so a concurrent stitch's fresh endpoint can't be deleted under it.\n- Unreadable manifest or files: the hook now fails (after doing only the safe\n  part), so it isn't stamped and the next sync retries.\n- Resolver maps are matched over host text with comments/strings blanked (a\n  `}` in a string or a map in a comment no longer cuts/fakes a block);\n  quoted keys are read; a bare reference never resolves to a class member.\n- Lexer tracks nested braces inside `${...}`; SDL headers skip interface names\n  after `implements`/`&`.\n- Tests: concurrent owner injected between read and write; a real memo DAG.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): review round 4 -- comment-aware map entries, regex literals, fail on unreadable files\n\n- Resolver-map entries are parsed with comments blanked (quoted keys kept).\n- The host lexer recognizes JS regex literals, so /\\/*$/ isn't a comment.\n- An unreadable file fails the hook on every path, including the early exit.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): module-level map entries never bind class members; regex after keywords\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): only drop fn: owners seen stale; bare map entries bind module functions only\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(graphql): drop callable-schema owners per endpoint (a callable that stops declaring a field)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-06T20:54:34+02:00",
          "tree_id": "b37d509fa22ad6836a7220bb1548133937132d47",
          "url": "https://github.com/FalkorDB/Auryn/commit/d2c60cf2da8603f4909b3055f057a79ce467f3d1"
        },
        "date": 1796583407547,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 163,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16244,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2194022928,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3702217,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5351,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329585848,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3639,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23588,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6405160732,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23011991,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5673,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 495131795,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4161270,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5479,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 187,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27769,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1677570276,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3383769,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1385,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 702408695,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218163,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1319,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960808254,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2443,
            "unit": "s"
          }
        ]
      },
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
          "id": "38922ae077a1fd651d050d08a360453882c71582",
          "message": "docs: keep an unannounced command out of the docs (#953)\n\nRemoves a not-yet-announced command from the CHANGELOG, docs/cli.md and\n`auryn --help` (hidden; still callable).\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-06T21:03:05+02:00",
          "tree_id": "4e5efe1d21b78b543be06f5f20cfc64d86e2a35a",
          "url": "https://github.com/FalkorDB/Auryn/commit/38922ae077a1fd651d050d08a360453882c71582"
        },
        "date": 1796583916448,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 163,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16244,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2190941814,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3691468,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5711,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329574814,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3576,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23588,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6406093063,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23054513,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.6073,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47551,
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
            "value": 495207109,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159955,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5548,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 187,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27769,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1676836795,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3365017,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1215,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 702421161,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217994,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.132,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960809981,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.246,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "95b221c6be6ee3ef9769aec2eff6512b25efa4c6",
          "message": "fix: auryn_status says why a project is stuck at fast depth (#941)\n\n* fix: auryn_status says why a project is stuck at fast depth\n\nWhen a deep tool can't run, the project stays at depth=\"fast\", but the reason\nonly reached the ingest log (or ~/.auryn/run/deepen/daemon.log for the default\nasync pass) while the status note told agents a deep pass was usually still\nlanding and to poll. Rust, Go, Java, C++, TypeScript and C# now record the\ntool's message on the Project (`deep_unavailable`); while the project is\n\"fast\" the note lists it and, when every shallow project has one, says \"fast\"\nis final until it is fixed instead of asking to poll.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: the deep-unavailable reason is scoped to the commit it was recorded at\n\nReview fixes:\n\n- GraphWriter.record_deep_unavailable(project_id, reason, commit_sha) writes\n  `deep_unavailable` with `deep_unavailable_sha`; all six ingestors use it.\n- auryn_status honors a reason only while the Project is still at that\n  commit. A reason from an earlier commit no longer makes the note say\n  \"fast is final\" while a re-index's async deep pass is still running,\n  and a concurrent ingest that moved the Project past a failing attempt\n  never inherits that attempt's reason.\n- C#: a standalone Roslyn sync on a fresh graph records the reason again\n  after the tree-sitter fallback creates the Project.\n- Go: when scip-go is installed but no module indexes, the per-module\n  errors are recorded as the reason.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: a plugin on an older auryn-core still falls back when its deep tool is missing\n\nThe six two-phase ingestors called GraphWriter.record_deep_unavailable, which an\nauryn-core from before this change doesn't have. A plugin-only upgrade then raised\nAttributeError on exactly the missing-deep-tool path; for a standalone C# sync it\npre-empted the tree-sitter fallback. Each plugin now goes through a local guard that\nskips the record when the method is absent; the Cypher stays in core's helper.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(status): a same-commit deep retry, or a partial Go pass, no longer misreports depth\n\n- A deep attempt now clears the deep_unavailable reason recorded at its own\n  commit before it starts (GraphWriter.clear_deep_unavailable, called once\n  in ingest._run_deep_phase, the seam inline, background and the deepen\n  daemon's replay all pass through). Re-indexing the same commit after\n  installing the tool used to keep the old reason while the retried pass\n  ran, so status said \"fast is final, don't poll\" as it landed. It reads\n  before writing, so the usual no-reason case issues no write query.\n- Go records the failing modules' errors when only some modules index.\n  That partial result stays at depth \"fast\" and nothing re-runs it, so\n  without a reason agents were told to poll indefinitely.\n- The six plugin wrappers log a failed reason write instead of raising,\n  as their docstring promised: the hint must never cost the fallback.\n- record_deep_unavailable writes through _write (write timeout, NUL-safe).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(status): clear a deep-unavailable reason only for the languages being deepened\n\n- clear_deep_unavailable now takes Project ids and rechecks the commit in\n  its write, so a reason a concurrent ingest recorded for a newer commit\n  is never erased.\n- _run_deep_phase clears only the Projects of the languages in to_deepen\n  (ids from a core-side scheme map, like the existing cleanup map), not\n  every Project sharing the name: a language whose fast pass failed this\n  run keeps a reason that still holds.\n- A standalone C# sync() clears the reason before its Roslyn attempt,\n  through the same older-core-tolerant guard, so a same-commit retry\n  outside core's deep phase doesn't show the last attempt's reason while\n  Roslyn runs.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-06T22:31:34+02:00",
          "tree_id": "df8e69d0cea76d6505aea9600275ea8b94b74a84",
          "url": "https://github.com/FalkorDB/Auryn/commit/95b221c6be6ee3ef9769aec2eff6512b25efa4c6"
        },
        "date": 1796589230243,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16250,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2191787477,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3691611,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6086,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7317,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329724760,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3768,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23588,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49029,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6409713965,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23058036,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.801,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47528,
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
            "value": 497065249,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4160491,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5827,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 187,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27769,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1677060716,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3364828,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.201,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 702512672,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218340,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1426,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960839168,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2571,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "acdfc871d8f64035ad8c0cf3adea3d885fd8ed74",
          "message": "fix(rust): a path call binds a project free function only through a project qualifier (#947)\n\n* fix(rust): a path call binds a project free function only through a project qualifier\n\n`fs::write()`, `env::var()` or `PH::make()` fell back to any project function\nwith the same name (`tests::write`, `widgets::make`), whatever the qualifier\nsaid. The name-only fallback now applies only when the qualifier is\n`crate`/`self`/`super`, a project module, or the candidate's own crate; any\nother qualifier goes to the external-path placeholder.\n\nAn incremental resync now also pulls the callers of an\n`extern://rust/<mod>::..` placeholder when a module of that name is added, the\nsame displacement it already did for added types. The differential oracle's\nnew c51/c52 steps fail without it.\n\nOn FalkorDB: 89 wrong internal CALLS edges gone; internal precision against\nrust-analyzer 0.941 -> 0.949, recall unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): decide a path call by its leading segment; a module qualifier stays in its module\n\nReview follow-up. `_qualified_function_candidates` keyed on the immediate qualifier while\n`_external_path` keys on the leading segment, so `othercrate::util::write()` bound a project\n`write` whenever the project had a `util` module. It now decides by the leading segment, and a\nproject-module qualifier only keeps functions in a module named like the immediate qualifier or\nat a crate root. That also closes the module-removal full != incremental gap: the edge can only\npoint into the removed module, so its id disappears and the reverse-dep closure re-resolves the\ncaller (differential step c53; c51's unrelated module renamed to `qa` so it sorts first).\n\n`_external_path` no longer names a placeholder after a fully qualified `<T as Trait>` segment.\n\nFalkorDB: internal precision vs rust-analyzer 0.941 -> 0.950 (was 0.949), recall flat.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): re-resolve a path call when its module goes; keep crate paths in the caller's crate\n\n- Removing the last module named `qf` left an untouched `qf::write()` stale: the call was dropped\n  (qf had no `write`) or bound to a crate-root `write` that survives, so no closure reached the\n  caller while a full ingest names `extern://rust/qf::write`. Each callable now records the\n  project-module names its path calls lead with (`_module_refs`, internal), and the displaced-caller\n  hook pulls those callers when a name vanishes. The engine passes the removed files' ids to the hook,\n  since a deleted file's modules are only visible in the pre-edit graph. Corpus c54-c57.\n- `crate::`/`self::`/`super::` and project-module paths prefer the caller's own crate over another\n  workspace crate's same-named function (kept only as a fallback: path-derived crates put the files\n  `src/main.rs` loads in the library). `crate::a::f()` gets the same module filter as `a::f()`.\n- A leading `use` alias of project code is spelled out (`use crate::util as u; u::helper()`).\n- Scope ids are parsed anchored on the target kind, so a package directory named `module` is not\n  read as a module scope.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): one invalidation key for path calls a resync must re-decide\n\nA free-function path call can be dropped or bound to a fallback, leaving no removed id or placeholder\nfor a resync to follow, so per-case hooks (module added / module removed) kept leaking cases.\nReplace `_module_refs` with `_path_refs`: the names the call was decided by -- the project module it\nleads with, the head of a `use` it spells out (even before that module exists), and the called name\nwhenever project functions were in play. The displacement hook pulls those callers when this project\ngains or loses a module of that name, or gains a free function of that name; a function added to a\nworkspace crate also re-resolves that crate's matching placeholders. Refs of a callable id several\nfiles define are merged; the vanished-module survivor query is scoped to the project.\n\nAlso: candidates match the whole written module path (`util::sub::helper()` is not\n`other::sub::helper`); `use crate as c; c::f()` reads as `crate::f()`; the scope-id parser no longer\nreads a module named like a target kind (`lib.dep/module/lib.util`) as a crate.\n\nCorpus c58-c68 + cross-repo a8/a9, each mutation-checked.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): workspace-crate paths fit their module path; types and crates invalidate path calls\n\n- The workspace-crate branch now applies the module-path fit to the rest of the path\n  (`native_deps::util::helper()` no longer binds `native_deps::other::helper`).\n- Scope ids split the `/module/` suffix off first, so `.../crate/lib.p/module/lib.bar` is module\n  `lib.bar` of crate `p` (and a package dir named `module` is still a directory).\n- `use dep::util as u` / `use dep as d` for a workspace crate `dep` are spelled out (regressions vs\n  main); foreign aliases keep their written placeholder names. The seed carries the crate names.\n- `_path_refs` records the leading name whenever it decided the call (module, crate it bound in, a\n  project type suppressing the placeholder); the hook also fires on a type name's last definition\n  going away and on a crate gaining its first / losing its last file.\n\nCorpus c69-c74, each mutation-checked.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): crate-rooted paths compare from the root; root aliases and dropped type definitions invalidate\n\n- `crate::util::f()` / `dep::util::f()` start at the crate root: a function in `outer::util` no\n  longer fits (only a file module's missing outer segments are allowed); relative module paths keep\n  the suffix match.\n- A touched type definition that disappears invalidates its name even when a same-named one survives\n  (removing `struct PT` hands the name to `type PT = ..`).\n- A root alias records its head (`use wd as d` -> `wd`) before crate `wd` exists; the placeholder\n  keeps its written name until then.\n- `use ::dep::util as u` / `use ::dep as d` drop the leading `::`.\n\nCorpus c75-c78, each mutation-checked.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-07T00:20:21+02:00",
          "tree_id": "57842af6da2577edaa566ee6d61695e16a6ca3fb",
          "url": "https://github.com/FalkorDB/Auryn/commit/acdfc871d8f64035ad8c0cf3adea3d885fd8ed74"
        },
        "date": 1796595757918,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2200624384,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3679272,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5332,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7316,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329683546,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3523,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23578,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49037,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6414970723,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23083974,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.6576,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47514,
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
            "value": 497048021,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4161707,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5579,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27942,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1681637018,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3381849,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1282,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 704500522,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217868,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1322,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960839157,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.238,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "44fe598f2c9900ecc3de162a22f1d0fb20f453e7",
          "message": "fix(rust): attribute SCIP calls using source columns (#959)\n\n* fix(rust): attribute SCIP calls using source columns\n\n* fix(scip): keep same-line definition conflicts order-independent\n\n* fix(scip): retain evidence from overlapping definition spans\n\n* docs(scip): say what the same-line definition veto records\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(scip): column pins that disagree across documents stay ambiguous\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(scip): a column-pinned symbol whose documents disagree is ambiguous in any document order\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T09:01:47+02:00",
          "tree_id": "96e63f78cba2d644531a48ba961bbbaae041ecf4",
          "url": "https://github.com/FalkorDB/Auryn/commit/44fe598f2c9900ecc3de162a22f1d0fb20f453e7"
        },
        "date": 1796627040324,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2204005166,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3693669,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5561,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7316,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329640088,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.385,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23578,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49037,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6415739356,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23169541,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5734,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47514,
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
            "value": 497020816,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4160316,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5639,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27942,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1682714445,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3380427,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1335,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 705126280,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217809,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1268,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960839162,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2543,
            "unit": "s"
          }
        ]
      },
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
          "id": "0fa361341a6bb8f222ac54aba6e6abe4dcf08773",
          "message": "refactor(core): one shared resolution-refs resync handle for every ingestor (#965)\n\n* refactor(core): one shared resolution-refs resync handle for every ingestor\n\nLift Rust's `_path_refs` into core/incremental_scoped as a neutral,\nlanguage-agnostic mechanism: `RESOLUTION_REFS = \"_resolution_refs\"`,\n`resolution_refs_value(keys)` for the writer side, and\n`resolution_ref_caller_files(writer, proj_id, keys, prefixes, labels)` for\nthe resync side. Keys stay opaque and language-defined. Rust now writes\nthe shared property and calls the core query; behaviour is unchanged.\n`_path_refs` was never released, so it is renamed without a compat read.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(core): resolution-ref lookups seek the Entity.id range index; empty labels query nothing\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): anchor resolution-ref lookups on the defining file's id range\n\nA callable's id need not sit under proj_id + '/' (Java default-package types, C++ global-namespace\nsymbols use '<proj>.'), but every File id does. Still an Entity.id range-index scan.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(core): plan the exact resolution-ref query and assert the Entity.id index seek\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T10:00:55+02:00",
          "tree_id": "fea563a25b075fa67f41d77c548585b25d6964bf",
          "url": "https://github.com/FalkorDB/Auryn/commit/0fa361341a6bb8f222ac54aba6e6abe4dcf08773"
        },
        "date": 1796630570153,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2202728694,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3696455,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0881,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7316,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329752856,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2837,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23578,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49037,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6411309993,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23049689,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.2592,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47514,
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
            "value": 496986614,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4161306,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4139,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27942,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1682911393,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3380870,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8281,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 726659263,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217531,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.087,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960840353,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2007,
            "unit": "s"
          }
        ]
      },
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
          "id": "0b1113be8cb8dc85efbcf6efeb3301d71cf1a95e",
          "message": "fix(cve): reachable-CVE says \"unknown\" when it could not look, not \"unreachable\" (#961)\n\n* fix(cve): reachable-CVE says \"unknown\" when it could not look, not \"unreachable\"\n\nA CVE now gets one of three verdicts: reachable, unreachable (a path was\nlooked for and none exists), or unknown with a reason. An ecosystem with\nno call mapping yet (Maven, NuGet, ...) and a graph with no entrypoint\n(a library, or handlers in an undetected framework) are now unknown\ninstead of silently filtered as unreachable, since \"unreachable\" can be\nfiled as \"not affected\". The CLI counts and warns about them, --json adds\nstatus and unknown_reason, and the MCP tool returns an unknown list.\n\nAlso: C# Main is an entrypoint (case-insensitive match), and the text\nreport no longer crashes with a NameError when nothing is reachable.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cves): unknown verdicts reach JSON consumers; only a project callable named main is an entrypoint\n\n- the per-reason 'not analysed' warning is emitted before the --json branch, and the default\n  report (text and JSON) lists unknown rows next to reachable ones; --all adds the unreachable\n- 'No CVEs were confirmed reachable' when some could not be analysed\n- a class named Main or an extern:// placeholder no longer counts as an entrypoint\n- MCP: docstring describes unknown; the no-manifest response keeps the full shape\n- tests: JSON/stderr, text wording, entrypoint filter, MCP unknown vs unreachable\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cves): unreadable manifests mark an empty scan incomplete instead of clean\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cves): an empty scan says no dependencies were found, not that no manifest exists\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cves): a main.py script module is an entrypoint; only C# spells the entry Main\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cves): only a Python script module named main is an entrypoint module\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T10:01:02+02:00",
          "tree_id": "b97b66174206dcfebeed05b85042b7f3efc4ca01",
          "url": "https://github.com/FalkorDB/Auryn/commit/0b1113be8cb8dc85efbcf6efeb3301d71cf1a95e"
        },
        "date": 1796630688537,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2204324913,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3696295,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2008,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7316,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329573374,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999861,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2897,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23578,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49037,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6418794104,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23133360,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.6653,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47514,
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
            "value": 497170089,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159998,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4268,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 27942,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1683863253,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3380981,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8859,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 726745222,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218002,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0984,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960833626,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1892,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "af83c35f60f4e8b04de1800fa4b67daa79058018",
          "message": "fix(rust): keep specialized impl methods distinct (#960)\n\n* fix(rust): distinguish specialized impl methods\n\n* docs: record Rust impl method identity fix\n\n* fix(rust): distinguish reference-only impl targets\n\n* fix(rust): scope specialization rebuilds to candidate changes\n\n* fix(rust): preserve candidate order in specialization routing\n\n* fix(rust): avoid rebuilds for unchanged working-tree declarations\n\n* fix(rust): re-decide specialized calls incrementally instead of rebuilding\n\nAn edit that adds or removes a specialized impl candidate used to force a\nfull project rebuild, gated by per-file declaration digests stored on File\nnodes and a separate working-tree comparison. Use the displacement hook\n#947 introduced instead: callers record what decided them, and the hook\npulls them when that changes.\n\n- A call that specialized impls tie on records `Owner::name` in the\n  caller's `_path_refs` (_specialized_tie; also the unknown-receiver\n  name-based tie).\n- _specialized_caller_files: for each (owner, method) group the edit\n  touches that has or had a specialized candidate, pull the callers bound\n  to a sibling (CALLS edge) and the callers that recorded the tie. An impl\n  through an alias also stands for the alias chain's targets.\n- Drop the force_full_on_changes override, rust_declarations,\n  declaration_digests and the File.rust_declaration_digests_v1 property.\n\nThe PR's parity tests pass unchanged and now re-parse only the edited file\nand the re-decided callers (e.g. [4, 4, 0, 4] -> [4, 2, 0, 2]). Corpus\nc79-c81 adds a sibling and removes it; each hop fails with the hook or\nthe tie record disabled.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): lowercase specialized id components, no trailing separator\n\nMethod ids lowercase the name and parameter types; the `#impl=`\ncomponents now follow suit. An impl with Self arguments and no trait\narguments ended its id in `:` (`read()#impl=%3Cu8%3E:`), which `ask`\ntrims as sentence punctuation, so a pasted id missed its node. Trailing\nempty components are dropped; positions stay unambiguous.\n\nCHANGELOG: describe the incremental re-decision and follow the type-alias\nentry's precedent for adopting new ids (picked up as files change, or\n`auryn forget` + ingest to refresh at once).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): keep specialized id arguments in their written case\n\nLowercasing the `#impl=` components folded `impl Value<'A'>` and\n`impl Value<'a'>` (and `Slot<U8>`/`Slot<u8>`) onto one id. Names and\nparameter types are lowercased elsewhere because they never decide\nbetween two Rust items (no overloading); these arguments are the only\ndiscriminator, so they stay as written. The trailing-separator fix stays.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): re-decide unknown-receiver calls and foreign-stub spellings incrementally\n\nReview follow-up. Two incremental != full cases:\n\n- A method call on a receiver of unknown type is decided by every project\n  method of its name, across owners. Adding UrA<bool>::ur while UrB::ur is\n  bound (or a plain UrC::ur), or removing a non-specialized sibling, left\n  the caller stale: the owner-keyed hook never looked at other owners. Such\n  a call now records `*::name` in `_path_refs`, and\n  _unknown_receiver_caller_files pulls those callers when a touched file\n  adds, removes or reshapes a method of that name (per-file multiset of\n  takes_self/arity over distinct ids; body edits pull nothing). This also\n  closes the plain-owner case, which predates this PR.\n- A foreign-type stub is named after its first impl's spelling\n  (`use std::vec::Vec as Bytes`). An impl written `std::vec::Vec<u16>`\n  missed the group, and the stub's other definer was not re-authored. An\n  impl now also keys the stub id its path names, and the stub's definer\n  files are pulled.\n\nRecorded ties of every touched group are re-decided, specialized or not.\nCorpus c82-c89; c84, c85/c86 and c88 each fail with the matching piece\ndisabled.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: state the same-spelling limit and unknown-receiver re-decision\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(core): one shared resolution-refs resync handle for every ingestor\n\nLift Rust's `_path_refs` into core/incremental_scoped as a neutral,\nlanguage-agnostic mechanism: `RESOLUTION_REFS = \"_resolution_refs\"`,\n`resolution_refs_value(keys)` for the writer side, and\n`resolution_ref_caller_files(writer, proj_id, keys, prefixes, labels)` for\nthe resync side. Keys stay opaque and language-defined. Rust now writes\nthe shared property and calls the core query; behaviour is unchanged.\n`_path_refs` was never released, so it is renamed without a compat read.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(core): resolution-ref lookups seek the Entity.id range index; empty labels query nothing\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): anchor resolution-ref lookups on the defining file's id range\n\nA callable's id need not sit under proj_id + '/' (Java default-package types, C++ global-namespace\nsymbols use '<proj>.'), but every File id does. Still an Entity.id range-index scan.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): key unknown-receiver invalidation on method identity\n\nReview follow-up.\n\n- The before side grouped rows by (file, name, shape) with no method id,\n  so two same-named, same-shaped methods in one file collapsed into one row\n  and a body edit there pulled every `*::name` caller. Each side now counts\n  (owner, id below the owner, takes_self, arity) per distinct method; the\n  after side computes the id as the emitter does (written owner followed\n  through aliases, which add their specialization arguments).\n- cfg alternatives respelled onto one id (`impl Cs<u16>` -> `Cs<u8>` beside\n  an untouched `impl Cs<u8>`) kept the same shapes, so `*::cm` callers were\n  not re-decided. Identity keys catch it. The merged node is also written\n  by its first definer in path order, and the engine's co-definer closure\n  sees only ids a file defined before the edit, so the other definers of a\n  newly taken method id are pulled too.\n- The PR's ref lookups use core resolution_ref_caller_files directly;\n  the alias table is shared by both hooks.\n\nCorpus c90-c92 (fails with identity keys or the co-definer pull disabled);\na routing test pins the body edit beside same-shaped methods to one\nre-parsed file (fails with the collapsed before side).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): resolve post-edit method owners from post-edit aliases only\n\nReview follow-up. The unknown-receiver identity comparison followed an\nemitted impl's owner through the union of the graph's (pre-edit) and the\nemit files' aliases, picking the smallest target. Retargeting\n`RaAlias = RaBar` to `RaFoo` thus still resolved to RaBar, the method's\nidentity looked unchanged, and `*::ram` callers were not re-decided. The\npost-edit alias and real-type tables now drop what the touched files\ndefined in the graph and add what the emit files define; the pre-edit\nside keeps reading owners from the graph.\n\nCorpus c93-c95 retargets an alias across owners onto a cfg alternative's\nid; c94 fails with the old owner_of (stale caller).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T10:27:11+02:00",
          "tree_id": "0f553405391b6c9de8a8031fe51de4aa0b7865e4",
          "url": "https://github.com/FalkorDB/Auryn/commit/af83c35f60f4e8b04de1800fa4b67daa79058018"
        },
        "date": 1796632142351,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2207319273,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3760654,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2097,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7316,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329572150,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3266,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23578,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49041,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6421960165,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23159280,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.5373,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47514,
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
            "value": 497118859,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4157845,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5028,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28074,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1684615368,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3404586,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9774,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 728042869,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217986,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1002,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 960832432,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2264,
            "unit": "s"
          }
        ]
      },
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
          "id": "bab39d1906facc4d2d8a4ac1114d2d26fa08d506",
          "message": "fix(csharp): type local variables in the fast pass; no more variable-name placeholders (#963)\n\n* fix(csharp): type local variables in the fast pass; no more variable-name placeholders\n\nThe tree-sitter pass infers local and parameter types from declarations\n(Foo x, var x = new Foo<T>(), target-typed new(), casts, foreach, using,\ncatch, out, is-patterns, typed lambdas) with scoping, and resolves x.M() on\nthat type. External ids are namespace-qualified through usings for a\ncurated table of well-known BCL types (bcl.py), converging with the ids\nRoslyn emits; unknown namespaces stay bare rather than guessed. Untyped\nreceivers bind only when one project type fits by arity and the name is\nnot a common BCL method (Rust #884/#919 precedent). Parse cache bumped to 3.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): parse C# scoping the resolver needs (review of #963)\n\n- A namespace block's `using`s (and aliases) are recorded on the types\n  declared in that block, not on the whole file, so sibling blocks that\n  import different same-named types no longer overwrite each other.\n- `global using Alias = T;` is recorded as a project-wide alias.\n- A query expression opens a scope: its range variables (from/join/let)\n  expire with the query, and are bound only after the clause's source,\n  so `from client in client.Items` reads the outer `client`.\n- A local function's generic type parameters join the method's\n  type_parameters, so a receiver typed `T` there is a type variable.\n- A `dynamic` parameter (method, lambda, local function) is untyped.\n- Parse cache bumped to v4 (RawType/RawFile shape changed).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): bind typed receivers by full name, scope and arity (review of #963)\n\n- Each type declaration resolves with its own visible usings: file\n  top-level + its namespace block(s) + `global using` (incl. aliases) +\n  SDK implicit usings; a partial type's parts each keep their file's.\n- Receiver types are alias-expanded before the project lookup, and a\n  dotted type must match a project type's qualified name, so\n  `System.Text.StringBuilder` never binds to `Acme.StringBuilder` and\n  `using R = Acme.Repo; R.Create()` / `R r; r.Save()` resolve.\n- An inherited field/property type is read in its declaring type's\n  namespace and usings. `dynamic` members are untyped.\n- `int?`/`DateTime?`/a project struct `S?` is `System.Nullable`, as in\n  Roslyn; `string?` stays `System.String`.\n- A project extension method counts only when its namespace is visible\n  to the caller and its `this` type can hold the receiver (rejects only\n  on proof of a mismatch).\n- A typed or static call skips a nearer same-named overload that can't\n  take the argument count and continues to the base types.\n- An HttpClient-shaped call that binds a project method is a CALLS edge,\n  not a route (matches the Roslyn pass, which detects HttpClient by type).\n- HttpClient method names join the untyped-receiver BCL guard;\n  `Parse`/`TryParse` guard only a receiver that may be a type name.\n\neShopOnWeb and MediatR fast-pass output is unchanged by these fixes.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): placeholders are for external receivers only (review of #963)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): scope local-function type parameters per call; keep base refs as written (review of #963)\n\n- A local function's generic type parameters are in scope only inside it:\n  the walker marks a call whose local receiver is typed with one\n  (RawCall.receiver_type_variable) instead of adding them to the whole\n  method's type_parameters, which hid same-named types elsewhere in it.\n- RawType.base_refs keeps each base reference as written (`Alpha.Base<int>`)\n  so receiver lookup can resolve it in the declaring scope, by arity.\n- Parse cache bumped to v5.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): no edge beats a wrong edge -- drop fast-pass extension binding (review of #963)\n\nRemoved (left to the Roslyn deep pass):\n- Project extension-method binding on a receiver (`x.Ext()`), typed or\n  untyped, with its applicability heuristics. A call whose name a project\n  extension declares gets no external placeholder either, unless the\n  receiver names a known type (`Int32.TryParse`).\n- The \"nearest by name\" fallback when no method fits the call; an\n  instance call no longer binds a static overload (or vice versa).\n- The static-only BCL guard list (no longer reachable).\n\nFixed:\n- Scopes are per type declaration, so two partial parts in one file keep\n  their own namespace-block usings.\n- Static receivers (`Repo.Create()`) and base types use the import-aware\n  lookup; bases are resolved as written in the declaring part's scope; a\n  name that could mean two project types binds nothing.\n- A dotted receiver type must be reachable from the caller's namespace or\n  imports; a visible catalogued external type beats an unimported project\n  type of the same name; the receiver's generic arity must match.\n- `System.Int32?`, `System.DateTime?` and aliases of value types are\n  System.Nullable, like `int?`.\n- A lowercase `using` alias receiver is a type name.\n- A `dynamic` member still shadows an inherited typed one; members of all\n  parts of a partial type are seen.\n- A bare HttpClient-shaped call keeps its route unless it binds on the\n  caller's own type chain.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): extension calls left to the deep pass; refreshed counts (review of #963)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): MediatR Roslyn-matching placeholders are 82 of 160 (review of #963)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): settle type-variable status where a local is declared (review of #963)\n\nA local function's type parameter marks the bindings declared with it\n(and `T.Create()` on it), not every receiver whose type text matches at a\ncall inside the function -- a captured outer `StringBuilder b` keeps its type.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): no edge on ambiguous overloads, interfaces or names (review of #963)\n\nWrong-edge fixes:\n- Overloads still fitting after the argument-count filter bind nothing,\n  for typed and untyped receivers alike.\n- A class receiver follows only base classes; base interfaces only for an\n  interface receiver.\n- A constructed generic alias (`using R = Repo<int>;`) takes its arity\n  from the alias target, for instance, static, base and placeholder lookup.\n- Enclosing namespaces are searched nearest-first, then the global\n  namespace, then imports; a visible catalogued external type imported\n  alongside a project type of that name is ambiguous (no edge, no\n  placeholder).\n- `T.Create()` on a generic type parameter binds nothing.\n- Commas inside tuple/array type arguments don't count toward arity.\n- `dynamic?` is untyped.\n- Nullable project structs are recognised by resolved kind, so\n  `Acme.Money?` is System.Nullable like `Money?`.\n- A bare HttpClient-shaped call keeps its route unless its own-chain\n  target can take the call's arguments.\n\nRecall fixes:\n- An alias receiver naming a type keeps its placeholder.\n- Only a project extension visible to the caller and taking the call's\n  arguments suppresses an external placeholder.\n\nTests: per-spelling nullable reference assertions, plus a regression test\nper fix.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): ambiguous overloads bind nothing; MediatR project CALLS 525 -> 490 (review of #963)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): no edge or route for ambiguous receivers, overloads and scopes (review of #963)\n\n- A receiver type name that denotes two project types binds nothing,\n  instance and static calls alike; an ambiguous nullable project type is\n  not System.Nullable.\n- Competing overloads at the same inheritance distance (two base\n  interfaces) bind nothing.\n- The untyped rule ignores another type's private/protected methods.\n- A switch-expression arm scopes its pattern variable.\n- HTTP: a bare call binds the caller's own fitting method (class bases\n  only for a class); several fitting -> nothing; none -> the route. An\n  unresolved call on a project-typed or type-variable receiver is not a\n  route.\n- Extension visibility for placeholder suppression uses the caller's\n  imports, not the inherited member's.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): interface receivers search base interfaces (review of #963)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(csharp): bare/this HTTP-shaped calls take the nearest reachable own method (review of #963)\n\n- Nearest inheritance level first, so an override wins over its base\n  method instead of making the call look ambiguous; one fitting method ->\n  CALLS, several at that level -> nothing, none -> the route.\n- A base class's private method is not reachable and doesn't hide the\n  route; `this.` considers instance methods only.\n- A member with no access modifier is private in a class/struct/record\n  (public in an interface) for the untyped-receiver accessibility check.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T10:56:20+02:00",
          "tree_id": "97b79745d27e5abb36a10656729e8aca8102f7f1",
          "url": "https://github.com/FalkorDB/Auryn/commit/bab39d1906facc4d2d8a4ac1114d2d26fa08d506"
        },
        "date": 1796633919291,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2208280945,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3699252,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5845,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7316,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329596197,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3578,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 23578,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49041,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6421216341,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23201285,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.6929,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 117244,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 47514,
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
            "value": 497138081,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4157133,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5651,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28074,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1685663630,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3405242,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1647,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 728064268,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217758,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1375,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 978990129,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2486,
            "unit": "s"
          }
        ]
      },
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
          "id": "ea26fa4804e20b5ceee21b645d90cbda630eadd7",
          "message": "fix(java): resolve calls on local variables and parameters by their declared type (#962)\n\n* fix(java): resolve calls on local variables and parameters by their declared type\n\nInfers the static type of locals and parameters (typed declarations, var\nwith new/cast, for-each, catch, try-with-resources, typed lambdas,\ninstanceof/case patterns) with block scoping and shadowing, and resolves\nx.m() on that type: the project method, else an extern placeholder\nqualified via imports. Unknown types get no edge instead of a guess at a\nsame-named project method. Static Type.m() resolves on the type.\n\nIncremental: a caller on a bare-named placeholder is re-resolved when that\ntype is added to the project (pre-existing gap, reproduced on main).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): bind each local receiver only where Java puts it in scope\n\nThe receiver-typing walk bound some names too widely, so a call on a\nsame-named field could be typed from a local that was no longer in scope:\n\n- a pattern variable (`o instanceof Cache s`, `case Foo f`, record pattern\n  components) is now flow-scoped: the true branch, the right side of `&&`,\n  the ternary's true arm, and after an `if` whose other branch exits;\n- an old-style `case` local ends with its switch block;\n- a try resource is not in scope in `catch` / `finally`;\n- a for-each variable is not in scope in its own iterable;\n- a local is bound at its own declarator, after the earlier declarators'\n  initializers;\n- an anonymous or local class's fields are visible in all its methods;\n- two calls on one line with different receiver bindings are both kept.\n\nRawCall's new fields now follow `line`, so the positional order is unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): a typed receiver honours its import, finds inherited methods\n\n- A receiver type pinned by a single-type import or written qualified\n  (`import a.Store`, `java.util.List<..>`, `Map.Entry` with `Map` imported)\n  binds only the project type of that fqcn, never a same-named type the\n  simple-name bias prefers; otherwise it becomes the fqcn's placeholder.\n- A typed local, parameter, field or static receiver whose own type lacks\n  the method now finds it on the nearest project supertype (the superclass\n  chain first, then interfaces, cycle-safe), restoring edges the old name\n  match found for inherited methods.\n- A CONSTANT_CASE receiver (an inherited `LOG` / `STORE` field) is no longer\n  taken for a type, so it keeps the old name match instead of an\n  `extern://java/STORE#m` placeholder.\n- `Outer<String>.Inner` resolves on `Inner`; `$` and Unicode type names are\n  accepted; an enclosing class's type variable names no type for a field.\n- Each Method records the `Type#member` keys its typed receivers were\n  decided by in an internal `_recv_refs` property, for incremental resync.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): incremental resync re-resolves typed receivers with no edge to follow\n\nA typed-receiver call can change without any edge the reverse-dependency\nclosure would follow: `s.put()` on a `Store` that lacks `put` has no edge,\nand `c.save()` bound through `Child extends Base` has none to `Child`. The\ndisplacement hook now pulls callers whose `_recv_refs` name a type the edit\nadds, removes or re-parents, or a method name a surviving type gains or\nloses. Seeded type stubs carry their supertype names so the incremental\nsupertype walk matches the full one. Callers on an fqcn placeholder\n(`extern://java/com.lib.Client#Client`) are re-resolved when that type is\nadded, like the bare-named ones, and a `new X()` dropped for a missing\nconstructor is re-resolved when X is removed.\n\nThe delta test now covers field, static, inherited, imported and\ndisplaced receivers, a type gaining the member, and asserts every hop took\nthe delta path. The CHANGELOG entry is corrected (inherited fields are not\ntyped; imports are honoured) and extended.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(core): one shared resolution-refs resync handle for every ingestor\n\nLift Rust's `_path_refs` into core/incremental_scoped as a neutral,\nlanguage-agnostic mechanism: `RESOLUTION_REFS = \"_resolution_refs\"`,\n`resolution_refs_value(keys)` for the writer side, and\n`resolution_ref_caller_files(writer, proj_id, keys, prefixes, labels)` for\nthe resync side. Keys stay opaque and language-defined. Rust now writes\nthe shared property and calls the core query; behaviour is unchanged.\n`_path_refs` was never released, so it is renamed without a compat read.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(core): resolution-ref lookups seek the Entity.id range index; empty labels query nothing\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(java): record typed-receiver refs on the shared core resolution refs\n\nJava's typed-receiver resync handle now uses the shared core mechanism\n(#965) instead of its own: Methods store their `Type#member` keys on\nRESOLUTION_REFS via resolution_refs_value, and the incremental pull goes\nthrough resolution_ref_caller_files(labels=(\"Method\",)) with `Name#` as the\nprefix for added, removed or re-parented types. The Java-specific\n`_recv_refs` property and query are gone.\n\n- core: resolution_ref_caller_files anchors on the defining File's id range.\n  A callable id need not sit under `proj_id + \"/\"` (a Java default-package\n  type at a project root is `java://<proj>.class...`), so the callable-id\n  range skipped root-level callers.\n- java: a surviving type's method diff is by method id, so a new overload\n  of an existing name (which a full resolve may now pick) pulls its callers.\n- core: GRAPH_SCHEMA_VERSION 2. Graphs ingested before resolution refs\n  existed (Java) or under the old name (Rust `_path_refs`) are rebuilt once\n  on upgrade, so no delta runs against a graph without the refs it needs.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): narrow typed-receiver lookups Java semantics would decide differently\n\n- A colon-style `case Foo f:` binds `f` in its own statement group only (a\n  forwarding scope); the group's ordinary locals still span the switch.\n- A `break` inside a nested loop/switch/lambda/class no longer stops a\n  `while`'s negated pattern variable from binding after the loop.\n- A nested receiver type (`Outer1.Inner`, `p.Outer1.Inner`) matches only a\n  type whose whole enclosing chain matches, read from the type ids so\n  seeded stubs nest like parsed types. A project `Outer` without that\n  nested type gives no edge.\n- The inherited-method walk follows a supertype only when its name names\n  exactly one project type; telling `p.Base` from `q.Base` needs imports\n  the seed doesn't carry, so an ambiguous name ends the walk (no edge).\n- The untyped name-match fallback records `Name#member`, so adding a\n  project type of that name (`URLS.open()`) re-resolves the caller.\n\nThe delta test gains independent claims: a full ingest at each of 12\ncommits must produce exactly the CALLS targets a hand-written table lists\nfor the caller. New hops (a root default-package caller, an overload whose\nid sorts first, a CONSTANT_CASE type added, a nested type added) each fail\nwithout their fix.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): anchor resolution-ref lookups on the defining file's id range\n\nA callable's id need not sit under proj_id + '/' (Java default-package types, C++ global-namespace\nsymbols use '<proj>.'), but every File id does. Still an Entity.id range-index scan.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* revert(core): keep GRAPH_SCHEMA_VERSION 1; re-ingest refreshes an older graph\n\nThe schema version is for label / relationship-type renames: bumping it\ndeletes and rebuilds every local graph in every language. A graph built\nbefore this resolver change is like one built before any resolver\nimprovement: it picks up the new resolution as its files change, and\n`auryn forget` + ingest refreshes it all at once, as the CHANGELOG now says\n(the form the Rust type-alias entry uses). Rust's `_path_refs` was never\nreleased, so its rename needs no migration.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): a nested type's method linkage key names its enclosing types\n\nA consumer names a nested type by its canonical name (`import p.Outer.Inner`,\nor written `p.Outer.Inner`), so its placeholder is\n`extern://java/p.Outer.Inner#m`; the real method's linkage_key was\n`p.Inner#m`, so ingesting the defining repo never healed it. `_flatten` now\nrecords each type's canonical name and both the emitted linkage_key and the\nincremental satisfied-key set use it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): type variables, overriding interfaces, member types, shared method ids\n\n- Type variables follow their declaration: a local class's or generic\n  method's own `T` is unknown in its subtree (no `extern://java/T#run`), and\n  a qualified `p.Store` is the type even beside a `<Store>` type parameter.\n- When no class declares the method, an interface method another declaring\n  interface overrides is skipped; unrelated declaring interfaces -> no edge\n  (was: whichever the `implements` order reached first).\n- An unqualified receiver type prefers a member type of the calling class\n  or its enclosing classes before the package-wide lookup.\n- `run()` and `Run()` share a lowercased Method id: their calls and\n  resolution refs are merged on that id instead of the later body\n  replacing the earlier.\n- The inherited-lookup test asserts the interface-typed call on its own.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): resync judges an edit by the definition full resolve keeps\n\n- Where two files define one type id, the ref diff now takes the first\n  by path, the definition _resolve keeps, instead of change-set order.\n- A case-only type rename (`Foo` -> `FOO`, same lowercased id) re-resolves\n  callers under both names.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): no wrong edge from a qualified `new`, a private super method or a shadowed import\n\n- `new Outer.Inner()` / `new p.Foo()` keep the written type: the nested or\n  packaged type is created, never a same-named other one, and an external\n  one gets its qualified placeholder (gson: `new java.sql.Date(..)` now goes\n  to `java.sql.Date#Date`, not the imported `java.util.Date`).\n- A simple type name means a member type in scope before an import.\n- A superclass's private method is not inherited: the class-chain lookup\n  gives no edge rather than binding it (method index entries, parsed and\n  seeded, carry the private flag).\n- `run()` / `Run()` share an id: one Method node, the first declaration's,\n  is emitted (calls and refs were already merged).\n- The incremental placeholder seek uses the path-order winner's spelling\n  for a type id two files define.\n- Tests: the unrelated-interfaces caller is asserted on its own.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(java): delta tests assert what binds, take the delta path, cover cached nested types\n\n- Full-ingest oracles beside equality: `Make.make`'s constructor\n  placeholder and its drop, the c2 targets of the duplicate-winner and\n  case-rename tests, and (c13) new callers of a cached nested type.\n- Every sequence keeps its reports and asserts the delta path\n  (an untouched bystander file makes a cached file observable).\n- New: a private superclass method in the corpus (seeded must match\n  parsed), and an import-qualified placeholder whose type arrives as two\n  case-different duplicates.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(java): resolve Outer before Outer.Inner, re-resolve on visibility edits, one spelling per method id\n\n- An unpinned `Outer.Inner` resolves `Outer` in scope first (member type, else top-level), then\n  matches `Inner` under it only; no suffix match across packages / enclosing types.\n- A superclass's private overloads are not candidates; a visible sibling overload still binds.\n- `new p.@A Foo()` is `p.Foo`: type-use annotations are dropped before reading the type.\n- An external nested `new Outer.Inner()` records `Outer#Inner`, so adding `Outer` re-resolves it.\n- The incremental method change key carries accessibility; a method turned private clears its\n  stale `linkage_key` (None, not absent).\n- `run()` / `Run()`: the method index keeps the first spelling only, as the node and the seeded\n  index do, so incremental == full.\n- Test: the own-private case is called from inside `Base`.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(java): a non-public method's linkage_key is present and None, not absent\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T11:34:54+02:00",
          "tree_id": "e52fdb8a7429dd269a6ee63831972ff99684396d",
          "url": "https://github.com/FalkorDB/Auryn/commit/ea26fa4804e20b5ceee21b645d90cbda630eadd7"
        },
        "date": 1796636207843,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2209191888,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3699353,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2043,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7367,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329595341,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2999,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49851,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6536499301,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23443923,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.5704,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497144133,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4156403,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4313,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28431,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1688085396,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411431,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8914,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 730481133,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217927,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0953,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 978990122,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1916,
            "unit": "s"
          }
        ]
      },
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
          "id": "a022cf1f1992290293e4168b126de2fba8543f87",
          "message": "feat(cpp): resolve member and constructor calls by the receiver's declared type (#964)\n\n* feat(cpp): resolve member and constructor calls by the receiver's declared type\n\nx.m() / p->m() resolve through the static type of locals, parameters,\nfields, lambda/catch params, range-for variables and casts: a project\nclass reaches its method, an outside class becomes an\nextern://cpp/<Type>::m placeholder (std ones tagged origin=stdlib), and\nan outside constructor extern://cpp/<Type>::<Type>. Unknown types get no\nedge instead of falling through to a same-named method or a bare\nplaceholder. Incremental: callers on a placeholder are re-resolved when\nthat class enters the project.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): declarations bind and construct the way C++ reads them\n\nReview-thread fixes on the parser side of receiver typing:\n- `Foo s();`, `Foo f(int);`, `Foo g(Bar b);` declare a function: no local, no\n  constructor call. A parameter list still counts as an initializer when every\n  \"parameter\" also reads as an argument (`Slice k(buf)`, `Random r(seed())`).\n- Each declarator binds right after its own initializer (`Foo a{}, b{a.m()}`),\n  and a range-for variable after the range expression (`for (Item x : x.items())`).\n- A `using` / namespace alias in a body holds from where it appears to the end\n  of its block. It rides on the calls it affects (`RawCall.usings`); a local\n  keeps the context of its declaration. A later declaration wins.\n- A class records the context its body was written in, for its fields' types.\n- `mine::make_unique<T>()` no longer types a local as `std::unique_ptr<T>`.\n- Defaulted and variadic template type parameters (`class T = int`,\n  `typename... Ts`) are template parameters.\n- RawUsings / RawCall docs describe the implemented policy.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): resolve receiver types in their own scope; bind constructor temporaries\n\n- A type is canonicalized with the `using` context it was written in: the call's\n  or the local's for a body `using`, the class's for a field. A template\n  parameter shadows an import of the same name.\n- `::Client` must match the whole path, so it never binds `app::Client` from\n  inside `app`. The placeholder key drops the leading `::`.\n- A bare or qualified `Foo(..)` that names a project class (and no free function)\n  calls its constructor, or nothing for an implicit one, instead of an\n  `extern://cpp/Foo` placeholder. This covers `auto x = Foo(args)`.\n- A qualified free call's placeholder expands a namespace alias\n  (`fs::exists` -> `extern://cpp/std::filesystem::exists`).\n- A callable gets a DEPENDS_ON to every project class its calls resolve through,\n  even when that class lacks the member, so a resync can find the caller.\n- Tests no longer let one caller's edge mask another's.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): resync re-resolves callers a class's new or moved members rebind\n\nThe reverse-dep closure follows only REMOVED ids, and the import closure only\ndirect includers. Neither finds an untouched caller whose binding changes\nbecause a symbol was ADDED. `_rebinding_caller_files` (in the displacement\nhook) pulls three groups of callers:\n- the DEPENDS_ON dependents of an existing class that gains a method,\n  constructor or overload;\n- the dependents and subclasses of a same-named class, when a new class\n  appears in a caller's namespace (`app::Gadget` next to `::Gadget`);\n- the callers of a same-named function, when a new free function appears\n  (`app::helper` next to `::helper`).\nThe body-level DEPENDS_ON also lets the reverse-dep closure find a member-less\ncaller when its class leaves the project.\n\nThe differential corpus gains c13-c17. These cover a transitive include, a\nremoved class with a member-less caller, a namespace displacement, and an\naliased class that enters the project. A new test checks that a full ingest\nbinds what each hop claims, so incremental==full can't pass vacuously.\nCHANGELOG lists the new behaviour and the known gaps.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(cpp): record receiver-type lookups in hidden _recv_refs, not DEPENDS_ON\n\nThe DEPENDS_ON edges from a callable to every project class its calls go\nthrough were resync bookkeeping, not structure: they cluttered queries,\npath-finding and the viewer, and blurred what DEPENDS_ON means. They are gone.\nDEPENDS_ON is back to signature, field and base types only, as on main.\n\nEach C++ Method / Function now carries `_recv_refs`: the sorted ids of the\nproject types its calls were resolved through (not its own class). It is\nNone when there are none, so a resync clears a stale list. The pattern\nmirrors Rust's `_path_refs`, and the `_` prefix hides it from query output.\nCalls are resolved before the nodes are emitted so each node can carry its\nrefs. The CALLS items are still yielded at their pass-2 position, in the\nsame order.\n\n`_rebinding_caller_files` queries `_recv_refs` for three cases: a class\nthat gains a member, a class that leaves the project (this used to ride the\nreverse-dep closure over the edge), and a same-named rival of a new class.\nThe rival case also keeps the existing DEPENDS_ON/EXTENDS pulls for\nparameter, field and base references. The corpus gains `app2.cc`, a caller\nlinked to `::Gadget` only through `_recv_refs`, so hop c16 exercises the\nrival lookup on its own.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(cpp): write resolution refs through one replaceable seam\n\nThe core is about to gain a shared resolution-refs mechanism, lifted from\nRust's `_path_refs`, that Java will adopt as well. C++ must not grow its\nown copy. The C++ key computation (`receiver_type_keys`) is now separate\nfrom the property (`RESOLUTION_REFS` + `resolution_refs_value`) and from\nthe query (`incremental._callers_by_resolution_refs`). Adopting the shared\nAPI swaps those definitions and nothing else. The property is named\n`_resolution_refs` for now, and C++ adds no `_recv_refs` name of its own.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(core): one shared resolution-refs resync handle for every ingestor\n\nLift Rust's `_path_refs` into core/incremental_scoped as a neutral,\nlanguage-agnostic mechanism: `RESOLUTION_REFS = \"_resolution_refs\"`,\n`resolution_refs_value(keys)` for the writer side, and\n`resolution_ref_caller_files(writer, proj_id, keys, prefixes, labels)` for\nthe resync side. Keys stay opaque and language-defined. Rust now writes\nthe shared property and calls the core query; behaviour is unchanged.\n`_path_refs` was never released, so it is renamed without a compat read.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* refactor(cpp): adopt core resolution refs; core helper takes an optional id range\n\nC++ now writes the core `RESOLUTION_REFS: resolution_refs_value(keys)`\nproperty, where the keys are the project type ids a callable's calls were\nresolved through. It pulls callers with the core `resolution_ref_caller_files`\nand has no property or query of its own.\n\nThe core helper anchors on `proj_id + \"/\"`. C++ global-namespace symbols are\n`<proj>.func.f()`, so that range missed them: `wuse()` in hop c14 would not be\npulled. The helper gains an optional `id_range=(lo, hi)`. Its default is\nunchanged, so Rust keeps the same behaviour.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): second review round on receiver typing\n\n- A qualified call keeps its whole written qualifier (`RawCall.qualifier`), so\n  `lib::net::Client::create()` names `extern://cpp/lib::net::Client::create`,\n  not `Client::create`. The two no longer dedup into one call either.\n- A using-declaration also qualifies a bare call (`using lib::helper; helper()`)\n  and the head of a qualified name (`Client::create()`, `Client::Handle&`).\n- Lambda and catch parameters carry the body-`using` context they were\n  written in.\n- `auto [x, y] = p` leaves the elements untyped instead of typing them as\n  `p`'s class.\n- A namespace's own usings come back when it is reopened later in the file,\n  and stay inside it.\n- A namespace-alias target is expanded through the earlier aliases when it is\n  declared (`namespace b = a::filesystem;` after `namespace a = std;`).\n- `T()` of a template parameter constructs nothing, instead of binding a\n  same-named project class.\n- Resync: the first project function named `helper` takes over an untouched\n  caller's `extern://cpp/helper` (or `x::helper`) placeholder. A full resolve\n  binds a free call by name, and the exact-linkage closure can't name that key.\n  Differential hop c16 now covers it (`app3.cc`).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(core): resolution-ref lookups seek the Entity.id range index; empty labels query nothing\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): anchor resolution-ref lookups on the defining file's id range\n\nA callable's id need not sit under proj_id + '/' (Java default-package types, C++ global-namespace\nsymbols use '<proj>.'), but every File id does. Still an Entity.id range-index scan.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): final review round -- C++ name lookup, functor locals, ctor-vs-function resync\n\n- A qualified call `Q::m()` finds its class by the whole canonical qualifier\n  (`std::string::size()` and `lib::net::Client::create()` no longer land on a\n  project `app::string` / `app::Client`). A dependent `T::m()` finds none.\n- A qualified type name resolves the way C++ looks it up: relative to the\n  caller's enclosing namespaces and classes, innermost first, then globally.\n  A global caller's `std::string` no longer binds `vendor::std::string`.\n- `f()` / `auto x = Foo()` on a local or parameter (a functor, lambda or\n  function pointer) names no callee and guesses no constructor.\n- `using fs::path;` with `fs` a namespace alias imports\n  `std::filesystem::path`.\n- A field's type uses the CLASS's template scope, not the method's. This\n  restores a `field.go()` edge lost under `template<class T> Owner::run()`.\n- `namespace app::ui` sees `app`'s own aliases.\n- Resync: a `Foo(..)` that bound a constructor only because no function was\n  named `Foo` records `ctor-call:Foo` in its resolution refs. A new function\n  of that name pulls the caller back. Differential hop c18 covers it.\n- `param_bindings`' `out` annotation.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): qualified, rooted and aliased names look up like C++; ambiguous calls bind nothing\n\n- A qualified call resolves its qualifier from the caller's scopes, innermost first: a class\n  there gives its method (or nothing), a namespace its function. It never binds a same-named\n  function elsewhere by bare name. A dependent T::m() and an undeclared this->m() bind nothing.\n- A leading :: is kept on calls and using-declarations. A namespace-scope alias or\n  using-declaration is anchored to the scope that declared it.\n- An unqualified type searches the enclosing scopes first. If it is still ambiguous, it gives\n  no edge and depends on every candidate.\n- auto x = Widget(1) is typed only when the initializer constructs Widget.\n  Widget make(Arg) with a project type Arg constructs nothing.\n- Incremental: a qualified free-function definition counts as an added function. A new class\n  pulls the callers recorded under its type-name key (Q::f() bound to a namespace function, or\n  a vexing-parse argument). New differential hops c19-c21.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): reproducible leveldb figures for C++ receiver-typed calls\n\nRe-measured with a full fast-pass ingest that counts CALLS edges in the graph, on main and on\nthis branch. Also notes that DB::Open calls name a placeholder until export-macro classes are\nparsed.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): out-of-line definitions attach by their whole owner scope; ::f() stays global\n\n- A qualified definition is a class's member only when its whole owner scope names that class,\n  with template arguments dropped, looked up from where it is written.\n  - If the owner scope is a namespace, it is that namespace's free function\n    (void app::Widget3(int) is app::Widget3, not ::Widget3).\n  - If the scope runs through a class that isn't modelled, it stays in the namespace where it\n    is written.\n  Full resolve, incremental resolve and the incremental added-function scan share one helper.\n- Incremental: an out-of-line definition that adds a member makes its class GROW. The owner check\n  ignores classes held only by the emit set or removed files. The owner-file pull now includes\n  global-namespace classes.\n- A rooted ::f() keeps its root and binds only a global f.\n- New differential hops c22 and c23. c19 claims app::Widget3. The CHANGELOG leveldb figures are\n  re-measured with a full ingest.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(cpp): a qualified definition is a namespace's function only when the project declares that namespace\n\n- An out-of-line definition through a class that isn't a project class (ExternalOuter::Inner::run,\n  or an export-macro class the parser can't read) now stays in the namespace where it is written.\n  It is no longer filed under a made-up namespace. A namespace counts as declared when a project\n  type or function is declared in it. A definition records the namespace its owner scope names in\n  its resolution refs, so that namespace appearing or going re-resolves it on resync. New\n  differential hops c24 and c25.\n- Tests: Box<K>::put leaves no free-function duplicate, and a definition through an unknown class\n  stays in its namespace.\n- The CHANGELOG leveldb figures are re-measured.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T12:03:50+02:00",
          "tree_id": "9756323e00ab9fecc3eefb82ae06fa72c32fca98",
          "url": "https://github.com/FalkorDB/Auryn/commit/a022cf1f1992290293e4168b126de2fba8543f87"
        },
        "date": 1796637964619,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 679,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2208206792,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3714194,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2838,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7367,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329580687,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3182,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 49851,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6534652365,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23362154,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.7839,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497106503,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4158129,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4669,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28431,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1689152577,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411416,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9378,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 730489871,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218694,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1002,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 978990740,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2111,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "63da5ed4772d5812e311c7d7dc4743f0b5ad7fe9",
          "message": "feat: every language's CALLS edge carries its call-site lines (#950) (#969)\n\n* feat: every language's CALLS edge carries its call-site lines (#950)\n\nOnly the Python ingestor wrote `lines` (the call-site evidence ask, compact\nlocate and get_context cite as `call L<n>: <code>`), so every other\nlanguage's callers had no site to cite. Each fast pass now records the\n1-based line of every call's callee identifier and unions them per\n(caller, target) onto one edge, capped at 20: Rust, Go, Java, Kotlin,\nTypeScript, C#, PHP, C, C++ (and CUDA through it), Bash, Julia, Ruby, Swift\nand PL/SQL (which also stores site_code, its routines having no\nline_start). The deep passes keep them too: the shared SCIP resolver\nrecords each gated reference's line, and the Roslyn extractor each\ninvocation's callee name.\n\nA caller id defined in more than one file (Rust's collapsed mod-tests fns,\nGo init, C# partials, a C function defined twice) gets `lines: null`: a\nline means nothing without its file. Explicit null, not an omitted key,\nbecause the writer merges props (SET r += ...) and only a null clears lines\nan edge kept from when the id had one definer.\n\nIncremental: a changed file that newly defines an existing symbol id now\npulls that id's existing definers into the emit set (they were reachable\nonly through DEFINES edges the new file doesn't have yet), so the shared\nnode re-reduces as a full build does. Found by a new Rust corpus step.\n\nAlso: Swift no longer drops a call on the right of a binary operator\n(`return a + helper()`), which the shared fixture exposed; the C# parse\ncache is bumped for RawCall.line.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: address AI review findings on call-site lines (#969)\n\nWrong or lost evidence:\n- C# Roslyn: one edge per emitted (caller, target), unioning direct + DI-resolved\n  lines; multi-file decided by emitted caller id; unwrap parenthesized callees.\n- C# fast pass, Bash, Swift: union sites across same-id definitions; Swift\n  multi-file callers get lines: None.\n- C++: inline method bodies counted across type entries; deep pass (SCIP) honours\n  a multi_file flag so a reduced location list can't re-add lines.\n- PL/SQL: multi-line parameter defaults keep their newlines (later lines no\n  longer shift); Julia parametrized callee uses the type name's line.\n\nIncremental == full:\n- Go: receiver methods are in the defined-symbol set (build-tag twins).\n- Java: a losing duplicate-type file still DEFINES the type, so the co-definer\n  closure finds it.\n\nTests: tighter Java/TS/Bash fixtures, PL/SQL forced onto the Python path,\naccelerator parity ignores position-only fields, new differential steps.\nCHANGELOG: Swift entry under Fixed, C++ template gap, refresh note.\n\nRecall-only follow-ups tracked in #971.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix: Go method co-definer ids cover every kind and grouped generic arity; review round 2 (#969)\n\n- Go incremental: list a method's id per type kind and per arity up to the\n  receiver's (a twin may declare another kind; grouped [K, V any] records one\n  name); receiver arity ignores comments.\n- Java test can no longer pass on an empty location list; parity docstring\n  states the call_sites exclusion.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(plsql): a param default starting on the next line keeps its newline (#969)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core,go): guessed method ids seek co-definers only, never mask a removal (#969)\n\nRound-2 listed Go method id candidates in defined_symbol_ids, which also\ndrives removal detection: a type gaining a type parameter kept its old\nmethod id 'defined', so callers weren't re-resolved. New optional\nScopedSpec.co_definer_candidate_ids feeds only the late co-definer seek;\nGo methods leave defined_symbol_ids again (conservatively 'changed').\nCandidates span every kind and arities 0..max(receiver, 4) so a twin of a\ndifferent arity is found; receiver unwrap skips comments.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-07T15:19:47+02:00",
          "tree_id": "725b54e91b9497ba4ee79782fae3fd4ddaa59087",
          "url": "https://github.com/FalkorDB/Auryn/commit/63da5ed4772d5812e311c7d7dc4743f0b5ad7fe9"
        },
        "date": 1796649711073,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2232123579,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3769301,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3317,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7367,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329585704,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3221,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6594746942,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23454700,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.8574,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497102492,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4164369,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4854,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28431,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1695225798,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3412305,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9635,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 732315384,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 217887,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1003,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 980050428,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2116,
            "unit": "s"
          }
        ]
      },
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
          "id": "8003f3120fe0ba9619ea43ece67a02fd15961bb1",
          "message": "docs: credit VivaGraphJS and ship its bundled libraries' licenses (#973)\n\n* docs: credit VivaGraphJS and ship its bundled libraries' licenses\n\nThe viewer vendors VivaGraphJS 1.0.0-alpha.3 (BSD-3-Clause, Andrei Kashcha).\nIts LICENSE + upstream notices were already shipped verbatim; the bundle also\ncontains ngraph.forcelayout, w-gl, amator, ngraph.merge (MIT) and ngraph.graph,\nngraph.events, ngraph.random (BSD-3-Clause), which upstream names but whose\nlicense texts must travel with redistributed copies.\n\n- vendor/vivagraph.bundled-licenses.txt: those seven licenses, verbatim\n  (included in the auryn-core wheel and sdist).\n- THIRD_PARTY_NOTICES.md: vendored code, version, licenses, where the texts are.\n- README: Acknowledgements crediting VivaGraphJS / Andrei Kashcha.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: bundled licenses from the exact versions VivaGraph 1.0.0-alpha.3 resolves; full upgrade checklist\n\nEach license is now taken from the version in VivaGraph's package-lock.json at\nthe release (forcelayout at its pinned commit), not each repo's current branch,\nso the copyright years match what's bundled. The notices table lists those\nversions, and the upgrade note names all four files.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: list w-gl's nested ngraph.events 1.2.1 and exact gl-matrix / bezier-easing versions\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-07T17:50:07+02:00",
          "tree_id": "73728ef4ef75c66389137c2b8c4fbfabb86e6a99",
          "url": "https://github.com/FalkorDB/Auryn/commit/8003f3120fe0ba9619ea43ece67a02fd15961bb1"
        },
        "date": 1796658744548,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 68,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2234881665,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3758398,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7572,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7367,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329584352,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3678,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 305,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6595319238,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23455735,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.919,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497022021,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4162467,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5702,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28431,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 78,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1693394203,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411996,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2805,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 732304659,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218062,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1347,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 980050434,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2539,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "5e07248c9fa560fd3d18f09a197c858842151d91",
          "message": "feat(lean): Lean 4 support -- scanner + Lake deep pass, incremental resync, namespaces (#972)\n\n* feat(lean): Lean 4 support -- scanner + Lake deep pass, incremental resync, namespaces\n\nA new plugin, auryn-lean. Each declaration is a node (Theorem, Function, Struct, Class,\nInductive); a use of another is CALLS / DEPENDS_ON with the lines it is written on.\n\n- Fast pass: a line scanner (no grammar, no toolchain) that binds names as Lean does:\n  namespaces, `open`, a dotted declaration's own prefix, private visibility, `T.ctor`.\n- Deep pass: `lake build` per Lake project, then a bundled exporter (Export.lean) reports\n  every constant each declaration uses; auxiliaries fold into their declaration.\n- Namespace nodes: every name prefix, chained by HAS_NAMESPACE / HAS_SUBNAMESPACE.\n- Incremental resync on the authored-shared engine. `_resolution_refs` on declarations\n  and modules find the untouched files a new name, a type's changed members, a kind\n  change or a new module rebinds; a Lake-roots change falls back to full. A Lean corpus\n  in the differential oracle and the blast-radius gate; every mechanism's mutant fails it.\n- A git source's deep pass builds in a checkout kept under the cache (lean-builds/),\n  brought to each commit by the new GitRepoCache.checkout_into, so Lake rebuilds only\n  what changed.\n\nMeasured on FalkorDB's proofs (718 files):\n- Incremental == full at 2 real commit hops (0 diffs).\n- Incremental vs full: 6.5 s vs 16.9 s and 8.7 s vs 18.1 s.\n- Deep pass with the build cache: 88 s for the next commit, against 382 s without it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): review fixes -- binding correctness, incremental==full, deep-pass robustness\n\nAddresses the AI review on #972 (wrong edges, incremental != full, tests that\ncouldn't fail; recall-only items go to a follow-up issue).\n\nScanner\n- `noncomputable section` (any modifiers) is a section, so `end` no longer pops\n  the enclosing namespace.\n- `open X in` applies to the next command only, and a declaration on the same\n  line is scanned.\n- `open N hiding ..` / `open N (..)` / `open N renaming a → b` keep their\n  restrictions.\n- Locally bound names (parameters, binder groups, fun/let/have/intro, pattern\n  variables) are not references: no false CALLS to a same-named global.\n- A literal-only body line stays in the declaration's range and source.\n- Only a structure/class gets `mk` (or the constructor it names).\n\nBinding / resolution\n- Names bind only to modules the declaring module imports (transitively).\n- A shared public name keeps every declarer ordered by file path; members are\n  per declaration; `_root_.` resolves at the root.\n- Exported modules are keyed by (Lake root, module): two projects' `Main` no\n  longer swap declarations. An authored `def instX.helper` is not folded.\n\nIncremental\n- Base index read per declaring file in path order, with module imports.\n- Member changes compare the WINNING declarer's members (no union).\n- A module whose imports change pulls its transitive importers.\n- Corpus c7 follows the module move with its import; c14-c18 add an earlier\n  and a later co-declarer, a winner dropping a member, and a dropped import.\n  Each new mechanism's mutant fails the oracle.\n\nDeep pass\n- Module names honour each library's `srcDir` (part of the roots signature).\n- `lake` runs in its own process group; a timeout kills its workers too.\n- A module counts as built only if everything it imports is fresh.\n- Malformed exporter output falls back for that project.\n- Partial exports keep depth \"fast\" (so a retry runs), with the reason\n  recorded; a same-commit run that exported nothing short-circuits.\n\nCore\n- `clean_git_env()` shared by git_info and `GitRepoCache.checkout_into`,\n  which now raises GitCommandError with git's stderr.\n- `.lean` auto-installs auryn-lean like every other language.\n\nDocs: language counts, cache opt-out, \"the deep pass runs the project's build\"\ntrust note, graph-model callable-label exceptions, deep pass optional, grammar.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): review round 2 -- binder regressions, incremental visibility cases, deep coverage\n\nScanner\n- `⟨..⟩` is a binder only in a binding pattern: a constructor term `⟨g, 0⟩`\n  uses g. Tactics contribute only the names they introduce (`using r` keeps\n  r). The `fun`/`∀` binder regex is a plain class: no backtracking blow-up.\n\nIncremental (each new hop's mutant fails the oracle)\n- The resync base reads each declarer's module from its own file, not the\n  shared node's winner (c19: binding through a non-winning declarer).\n- A removed module pulls its transitive importers (c20).\n- A module NEWLY declaring an existing name pulls the files naming it (c22).\n- An added module pulls importers of its importers, transitively (c24).\n\nResolution / deep pass\n- Scanner declarations and exported uses are keyed by Lake root too; only the\n  winner's uses become edges.\n- A built module the exporter returned nothing for (but that has\n  declarations) isn't covered, and its root stays incomplete.\n- Any exception during `lake` (incl. Ctrl-C) kills the process group.\n- The freshness import map is per Lake root.\n\nTests: zombie-safe liveness, reported skip off POSIX, no bare except. Docs:\nthe deep pass is on by default for `auryn ingest`; `--deep off` skips it;\nCALLABLE_LABELS wording; c7 comment.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): review round 3 -- bracket-aware binders, per-declarer members, shared-name loss\n\n- Binders after fun/λ/∀/∃ run to the first terminator OUTSIDE brackets, so\n  `fun ⟨a, b⟩` / `fun (x, y)` keep every name (linear scan). A tactic's\n  binding pattern stops at the next tactic keyword.\n- Each declarer's own members are kept on the type node as hidden\n  `_declarer_members` (\"<module>\\t<member>\") and restored per declarer on\n  resync (c26), and a non-winning declarer's member change pulls its users\n  (c27). A module that stops declaring a name others still declare pulls the\n  files writing it (c28). Each mutant fails the oracle at its hop.\n- Instance-method folding is keyed by Lake root.\n- The process-group test also skips when `ps` is unavailable.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): review round 4 -- deep pass is opt-in (runs the repo's build); binder types; per-file members\n\n- Security: `lake build` executes the project's lakefile and Lean code (for a\n  git URL, code from that remote), yet `auryn ingest` runs the deep pass by\n  default. Like deep Java/C++ (scip_runner.resolve_trusted_tool, which=None),\n  Lean's deep pass now runs only when AURYN_LEAN_LAKE points at a `lake`; no\n  PATH / ~/.elan auto-discovery, and a `lake` inside the indexed tree is\n  refused. LeanUnavailable subclasses ScipIndexerUnavailable. Test: a `lake`\n  on PATH is never run without the opt-in (a PATH-discovery mutant fails it).\n- Binders: a bracketed group's type annotation is not a binder\n  (`fun (x : Box)` keeps the Box reference).\n- `_declarer_members` keyed by declaring file path, not module (two Lake roots\n  may share a module name).\n- The shared-name-loss check builds each file's id set once (was quadratic).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): opt-in runs the elan launcher as given; launch errors fall back; cons patterns\n\n- find_lake validates AURYN_LEAN_LAKE through resolve_trusted_tool but runs the\n  path AS GIVEN: elan's ~/.elan/bin/lake is a symlink to a proxy that picks the\n  tool by argv[0], so its realpath would run `elan`. The containment check\n  still realpaths it. A non-executable opt-in is LeanUnavailable.\n- A toolchain that can't launch (Popen OSError) is LeanUnavailable, so the\n  ingest keeps the fast pass instead of aborting.\n- `::` inside a bracketed binder is the cons pattern, not a type annotation.\n- The opt-in test asserts the recorded reason names AURYN_LEAN_LAKE.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): renamed opens record what they stand for; POSIX-only tests skip on Windows\n\n- `_resolution_refs` also records, for a name written through a renaming open\n  (`open N renaming x → y`, then `y`), the last component of what it stands\n  for (`x`), so a later-added `N.x` pulls the file (corpus c29/c30; the mutant\n  without it fails at that hop).\n- The elan-symlink and fake-lake-on-PATH tests are POSIX-only (Windows CI).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-08T11:13:26+02:00",
          "tree_id": "fbd69c20865ff35f3ec4973952c796604944405a",
          "url": "https://github.com/FalkorDB/Auryn/commit/5e07248c9fa560fd3d18f09a197c858842151d91"
        },
        "date": 1796721305820,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2237601086,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3765714,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 0.943,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7367,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 329925095,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 2999884,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2171,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6598777023,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23379951,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.0574,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497609052,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4160254,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3439,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 197,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28431,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1697586187,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3412612,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.7112,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735345727,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219187,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.077,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765133,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1612,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "avi.avni@gmail.com",
            "name": "Avi Avni",
            "username": "AviAvni"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "c0f6875f7ebd62069db5e3bbf5c3aa75a8ef4658",
          "message": "fix(lean): #974 follow-ups -- exporter, header-line members, per-project private ids; engine co-definer re-close (#976)\n\n* fix(lean): #974 follow-ups -- exporter, header-line members, per-project private ids; engine co-definer re-close\n\n- Export.lean: dedupe a declaration's used constants through a NameHashSet\n  (order kept, linear). Output is byte-identical on four FalkorDB proof\n  projects. A row without a declaration range stays \"aux\": on a test\n  project all 13 such rows are compiler-made (mk.inj, injEq, sizeOf_spec,\n  ...), and emitting their kind would add 12 wrong line-0 nodes.\n- Scanner: read members written on a declaration's first line (`where x ::`,\n  `where a b : T`, `| ctor`, `inductive D | yes | no`, several `|` per line).\n- Embeddings: a type's document also lists `members` stored on the type node\n  (Lean inductives, C/C++/TS enums).\n- Ids: a private declaration's id carries its Lake root when that isn't the\n  repository root, so two projects' `Main` keep their own `helper`. Module\n  ids and public ids stay name-keyed. Every decl_id call passes the root,\n  including the removed-declaration check in _displaced_caller_files;\n  without it every private in a non-root project looked removed on each\n  resync (an over-pull, harmless but wasteful).\n- Engine (incremental_scoped): the step-2d fixpoint now runs the co-definer\n  closure too, and runs whenever 2b or 2c can add files. A file pulled in by\n  displacement that shares a node with an untouched file (two projects'\n  `Main` module) re-authored it alone, so incremental != full. This was\n  pre-existing; the new Lean corpus hop c32 shows it.\n\nCloses #974\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): #976 review -- header-member edge cases, cross-root private owners, id parse, 2d guard\n\n- Members: parenthesised fields after a named constructor (`x :: (a : Nat)`);\n  `|` bars count only for inductive-style types (a structure's field-default\n  `match` arms aren't constructors); a `|` inside `«..»` isn't a bar; inline\n  constructors are read across a `deriving` continuation; guillemet names\n  (`«field name»`) stay whole.\n- DeclIndex.owner: a private constant is looked up in the caller's Lake root,\n  then in any other root declaring privates in that module.\n- root_of_decl_id splits `<root>::<module>` at the LAST `::` (a directory may\n  hold `::`; a dotted module never does).\n- incremental_scoped 2d re-closes only when 2b/2c actually added files (C\n  always configures satisfied_linkage_keys, so it re-queried every resync).\n- CHANGELOG: the enum-embedding change gets its own entry; the field example\n  is now supported; the add() docstring names the root.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): #976 review round 2 -- type binders aren't members, quoted keywords are, `/private/` in roots\n\n- Field groups read only each leading, balanced group's names before its\n  top-level `:` (`(f : (arg : Nat) → Bool)` adds `f`, not `arg`), and only on\n  the header line / after `ctor ::` -- an indented line starting with `(` is a\n  type's continuation, not a field group.\n- A bare `where`/`deriving` is syntax; a quoted `«where»` is a name and kept.\n- root_of_decl_id splits at the LAST `/private/` (a root path may hold a\n  `private` directory).\n- Corpus comment: Core/ is a Lake project, the repository root is not.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-08T13:01:19+02:00",
          "tree_id": "4eb548de27d8076607abcedb61eea6c8a5684486",
          "url": "https://github.com/FalkorDB/Auryn/commit/c0f6875f7ebd62069db5e3bbf5c3aa75a8ef4658"
        },
        "date": 1796727779258,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2237049714,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3748291,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0185,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331123000,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.25,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6600529006,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23336965,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.1198,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497618142,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4158900,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.347,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1699419499,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3412200,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.744,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735443639,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218903,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.078,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765138,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1627,
            "unit": "s"
          }
        ]
      },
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
          "id": "a127f540eaab0d1481148725c85a8f9238c30bfe",
          "message": "fix(lean): per-Lake-project import visibility, .src srcDirs, Lean embedding headers (#979) (#982)\n\n* fix(lean): per-Lake-project import visibility, `.src` srcDirs, Lean embedding headers (#979)\n\n- Import visibility is keyed by (Lake root, module): two projects' same-named\n  `Main` no longer share an import set, so one can't see what only the other\n  imported. An `import X` resolves to the importer's own root's X first, else\n  any root's X (a Lake dependency in the same repo). Public declarers carry\n  their root. Each File node records its own imports (`_imports`, a hidden\n  resync prop) and the resync base reads those, since the Module node is\n  shared by same-named modules. Corpus c34/c35 (+ a module-keyed mutant fails\n  c34) and a direct read_lean_index test (a shared-node mutant fails it).\n- `srcDir := \".src\"` keeps its leading dot (posixpath.normpath, not\n  strip(\"./\")).\n- A Lean type's embedding header runs to `where` / `:=` / the first\n  top-level `|`, so `inductive Box {α : Type} : Type` keeps its implicit\n  parameter and result type (`{` is a binder in Lean, not a body). Lean nodes\n  are recognised by their `lean://` id, passed through build_document.\n- Docs: at most 20 use-site lines per edge; lines come from the scanner, so\n  a deep-only edge has none.\n\nCloses #979\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lean): #982 review -- no-import files store [], per-file import changes invalidate, Lean headers ignore comments\n\n- A File with no imports stores `_imports = []`, not None: the resync falls\n  back to the shared Module node only for graphs predating the prop, so a\n  no-import `Main` never inherits another root's imports (test orders the\n  writes so the shared node is the importing root's; storing None fails it).\n- Import-change invalidation also compares each re-emitted FILE's imports\n  with its own stored `_imports` -- the module-level check can't see a change\n  when another root's same-named module already imports the new set (corpus\n  c36/c37; dropping the per-file check fails at that hop).\n- Lean embedding headers mask comments and strings first, so a doc comment\n  mentioning \"structure\" or a `|` neither starts nor ends the header.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-08T13:25:43+02:00",
          "tree_id": "bec43771ae40018ba46e3e6be510f03e7853ac1d",
          "url": "https://github.com/FalkorDB/Auryn/commit/a127f540eaab0d1481148725c85a8f9238c30bfe"
        },
        "date": 1796729280495,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2235859541,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3762829,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5951,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331407790,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4209,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6597533924,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23506100,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9463,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497646092,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4160193,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6071,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1696348046,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411838,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2421,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735833184,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219002,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1377,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981764557,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2638,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "34807727+Naseem77@users.noreply.github.com",
            "name": "Naseem Ali",
            "username": "Naseem77"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "06522a3d54c11b916b8593b72e0edd0c45e50d55",
          "message": "fix(python): don't turn @mock.patch test decorators into PATCH endpoints (#955)\n\n* Don't turn @mock.patch test decorators into PATCH endpoints\n\nVerb decorators on a mock receiver, or whose first argument isn't a URL path,\nare no longer read as routes.\n\n* Skip only whole mock names, so an app called mock_app keeps its routes\n\nThe mock-receiver check matched any name containing \"mock\", which also\ndropped real routes on objects like mock_app or hammock. Match whole names\n(mock, mocker, respx, *_mock) instead.\n\n* Add a CHANGELOG entry\n\n* Check only the immediate receiver for a test double, keep prefix-relative paths\n\nReview follow-up. The mock check walked the whole receiver chain, so\nmock.router.get('/users') and api.mock.get('/x') lost their routes. It\nnow looks at the object the verb is called on, as a bare name,\nunittest.mock, or a self./cls. attribute.\n\nThe leading-slash rule dropped real routes that a router prefix\ncompletes, like @router.get('{item_id}') under APIRouter(prefix='/item')\nor a Flask blueprint's bp.route('items'). Only a dotted Python name such\nas 'pkg.mod.func' is now rejected as a path.\n\n* Reject a dotted path only on patch, so items.json routes stay\n\nReview follow-up. The dotted-name rule dropped real prefix-relative\nroutes such as bp.route('items.json') or router.get('v1.users'). It now\napplies only to the patch verb, where a dotted string is a mock.patch\ntarget like 'nova.utils.execute'. The changelog also lists cls. among\nthe test-double receivers.\n\n* Match test doubles by known names, not any *_mock suffix\n\nReview follow-up. A router named api_mock lost its routes because every\nname ending in _mock counted as a test double. Only known names count\nnow: mock, mocker, respx, respx_mock, requests_mock, httpx_mock.\n\n* Filter test-double receivers on verb calls only, so a Flask route on an app named mock stays\n\n* Match a dotted patch target with isidentifier(), so non-ASCII names count\n\n* Match test-double names case-sensitively; note the router.patch(\"items.json\") trade-off\n\n---------\n\nCo-authored-by: Gal Shubeli <galshubeli93@gmail.com>",
          "timestamp": "2026-12-08T16:21:37+02:00",
          "tree_id": "41dc8c49fb9ca0ae60b4ba3f35ebc3d3f7acbdee",
          "url": "https://github.com/FalkorDB/Auryn/commit/06522a3d54c11b916b8593b72e0edd0c45e50d55"
        },
        "date": 1796739845947,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2235706463,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3752632,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6692,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331480916,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3682,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6594409754,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23381285,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0417,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116895,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48232,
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
            "value": 497680718,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4160468,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5576,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1696091957,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3412141,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2033,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735930971,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219189,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.136,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765741,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2536,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "34807727+Naseem77@users.noreply.github.com",
            "name": "Naseem Ali",
            "username": "Naseem77"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "ef9365ddc66208eaf7260abc607c22d5b0fed410",
          "message": "fix(core): undirected find_path no longer crashes FalkorDB (#893)\n\n* fix(core): undirected find_path no longer crashes FalkorDB (#891)\n\nThe undirected branch of shortest_path ran\n`MATCH p = (a {id: $from})-[*d..d]-(b {id: $to}) RETURN p LIMIT 1` per depth,\nwhich segfaults FalkorDB 4.22 (strcmp, exit 139). `ask` uses it for \"trace X\nthrough Y\" questions, so an ordinary agent question took the database down.\nFalkorDB rejects an undirected shortestPath(), so replace the loop with a\nbidirectional BFS in Python over one-hop queries (edge_types filter kept),\nthen fetch the path's nodes and edges in one query.\n\nFixes #891\n\n* fix(core): bound the undirected path BFS's expansion replies\n\nReview feedback on #893: each BFS level returned one row per incident edge,\nso a hub could produce an unbounded result set. Send the frontier in batches\nof 500 ids and aggregate each reply to one row per distinct neighbour\n(`RETURN m.id, min(n.id)`), so a reply is bounded by nodes reached, never\ntruncated, and a level is always expanded completely. The final fetch picks\none edge per hop that passes the edge-type filter.\n\n* fix(core): page undirected path expansion, allow self-loops, retry on a concurrent sync\n\nAdds the CHANGELOG entry.\n\n* Give the undirected path search one overall budget, and say when it stops\n\nEach query had a timeout but the search as a whole didn't: with no path within the depth,\nundirected search crosses hubs and can run thousands of batched queries while holding every\nvisited id. Now the whole search (all levels and retries) has one deadline\n(DEFAULT_QUERY_TIMEOUT_MS) and a visited-node cap. Past either, shortest_path returns\nstopped_at_limit: true, and ask and the viewer say the search stopped rather than that there is\nno path.\n\n* Move the CHANGELOG entry to its own spot in Fixed\n\nEvery open PR added its entry at the top of the Fixed list, so merging any one of them made\nthe others conflict there. A separate insertion point merges cleanly in any order.\n\n* Path search: give each query only the time left, and stop rather than say no path\n\n- ask's hint named find_path; the MCP tool is path_between, directed by default, so it now\n  says path_between(..., directed=false).\n- Every retry losing its route to a concurrent sync raised nothing and read as no path; it is a\n  stopped search now.\n- Each query (expansion pages, the final fetch, the self-loop check) gets only the time left of\n  the search's budget instead of a fresh 15 s, and a query that times out stops the search\n  (stopped_at_limit: true) instead of raising a database error.\n\n* CHANGELOG: list the path search's stop conditions one by one",
          "timestamp": "2026-12-09T12:08:40+02:00",
          "tree_id": "88f07d2fe8d6f7bb31cb5f4767f0b621397eb1f8",
          "url": "https://github.com/FalkorDB/Auryn/commit/ef9365ddc66208eaf7260abc607c22d5b0fed410"
        },
        "date": 1796811049941,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2237595046,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3747845,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6123,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331373968,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3708,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6598784885,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23423453,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.7403,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499646599,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159774,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5651,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1697423921,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411435,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1367,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735967254,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219128,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1222,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981764541,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2577,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "34807727+Naseem77@users.noreply.github.com",
            "name": "Naseem Ali",
            "username": "Naseem77"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "a023d7c99e452f84af6b3b5513e165e40c6acd35",
          "message": "fix(python): a stalled Jedi worker pool no longer hangs the deep pass (#958)\n\n* Don't let a stalled Jedi worker pool hang the deep pass\n\nWith several workers the deep pass could sit at 0% CPU forever. If no batch\nfinishes for 15 minutes (AURYN_POOL_STALL_SECONDS), drop the pool and finish\ninline on one worker.\n\n* Kill a stalled pool's workers, and keep the batches it finished\n\nReview found that _abandon read pool._processes after shutdown(), which sets\nit to None on CPython 3.12, so no worker was ever killed. With wedged workers\nthe deep pass now finished, but the process still hung at exit waiting on them.\nThe workers are now read before shutdown and killed.\n\nAlso:\n- AURYN_POOL_STALL_SECONDS must be a positive finite number; inf overflowed\n  wait(), and 0/negative/nan abandoned every pool at once.\n- On a stall, only the unfinished batches run inline; finished ones are kept.\n- A pool that completes normally is shut down with wait=True again, as before.\n\n* Add a CHANGELOG entry\n\n* Let the process exit when the pool's forkserver is wedged\n\nRe-review reproduced the field state: no live workers and a pool that never\nhears they died, because a worker's death reaches the pool through the\nforkserver. The pass finished inline, but interpreter exit joined the pool's\nmanager thread forever.\n\nAfter killing the workers, _abandon now waits a few seconds for the manager\nthread. If it is still alive, the forkserver is killed: the pool then sees\nevery worker gone, marks itself broken and exits, and multiprocessing starts a\nnew forkserver on next use. A real-process test (subprocess, forkserver\nSIGSTOPped, workers killed) asserts the interpreter exits; it fails on the\nprevious commit after a 60 s timeout.\n\n* Spare the shared forkserver while another pool is using it\n\nSecond re-review found that killing the forkserver breaks every other\nforkserver-backed pool in the process (e.g. a long-lived MCP server running\nanother ingest): their futures raised BrokenProcessPool. The last resort now\nruns only when no other ProcessPoolExecutor has a live manager thread;\notherwise it logs and leaves the forkserver alone.\n\nThe CHANGELOG now also says what is not covered: a forkserver already wedged\nbefore the pool starts its workers blocks inside submit(), outside the stall\ntimer.\n\n* Bound the stall timeout to what wait() takes, log what kill() hit\n\nReview follow-up.\n\n- AURYN_POOL_STALL_SECONDS=1e100 passed the positive-finite check but\n  made wait() raise OverflowError, stopping the pass. Values above\n  threading.TIMEOUT_MAX now fall back to the default, like inf does.\n- The stall warning printed a 0.2 s timeout as 0s; it keeps fractions.\n- A worker that can't be killed is now logged at debug level instead of\n  being silently ignored.\n- The changelog says the unfinished batches run one after another in\n  the calling process, and that a shared forkserver is left alone (with\n  a warning) while another pool runs.\n\n* Spare the forkserver while any other child process lives, not just pools\n\nReview follow-up. The last-resort forkserver kill checked only other\nProcessPoolExecutors, so a multiprocessing.Pool or a forkserver-context\nProcess in the same process would have been broken. It now also stays\naway while any live child process other than this pool's own workers\nexists. The docstring says what the snapshot can't rule out: a pool\nstarted in the moment between check and kill.\n\n* CHANGELOG: say the inline rerun has no timeout of its own\n\nReview follow-up: the fallback gets past a stalled pool, but inference\nthat itself hangs on a file would hang again in the inline rerun.\n\n* CHANGELOG: state the forkserver kill condition once, and its limit\n\nReview follow-up: the kill condition now names other child processes\nas well as other pools, and the entry says the check is a snapshot\ntaken just before the kill.\n\n* Test the normal path through a real worker pool\n\nReview follow-up: the pool tests used stub pools or a wedged one. This\nruns build_precomputed_oracle on a real ProcessPoolExecutor over three\nbatches and checks its answers equal the inline run's.\n\n* Kill the forkserver only while holding its reaping lock\n\nReview follow-up: guard the last-resort SIGKILL against a recycled pid.\nThe forkserver is this process's child, so its pid stays taken until it\nis reaped, and multiprocessing reaps it only in ensure_running(), under\nForkServer._lock, clearing the pid in the same step. Reading the pid and\nsignalling it while holding that lock means the pid can't belong to\nanother process by then. If the lock can't be had within the grace\nperiod, nothing is killed.\n\n* Fix the Windows run; count only forkserver children, matched by object\n\nReview and CI follow-up.\n\n- The reaping-lock test used signal.SIGKILL, which Windows lacks, so the\n  windows job failed. It is now POSIX-only like the other kill tests.\n- The 'other child process' guard matched our workers by pid, so a child\n  that reused a killed worker's pid passed for ours. It now matches the\n  Process objects themselves.\n- Children started with fork or spawn don't use the forkserver, so they\n  no longer hold the kill back; a child whose start method can't be told\n  still does.\n- multiprocessing.forkserver is now reached through the module import,\n  not a second 'from multiprocessing import' form.\n\n* Don't import multiprocessing.popen_fork in a test (fails on Windows)\n\npopen_fork reads os.WNOHANG at import, which Windows lacks, so the\nwindows job failed in the child-process test. The test now stands in a\nsmall class with the start method's module name instead.\n\n* Signal only workers is_alive() still reports, so a recycled pid is never killed\n\n* Log each Jedi worker's exit code when a stalled pool is abandoned\n\n* Move the CHANGELOG entry to its own spot in Fixed\n\nEvery open PR added its entry at the top of the Fixed list, so merging any one of them made\nthe others conflict there. A separate insertion point merges cleanly in any order.\n\n* Place imports and tests where #956's changes don't touch them\n\n#956 adds re/Callable after `import os` and appends tests at the end of test_jedi_engine.py,\nexactly where this PR added its own, so whichever merged second conflicted. The imports now sit in\nslots of their own (import concurrent.futures, from threading import TIMEOUT_MAX; signal is\nimported where SIGKILL is used, POSIX only), and the pool tests sit before the last test.\n\n* Import concurrent.futures one way: import concurrent.futures.process locally\n\nThe module was imported both as `import concurrent.futures` (top) and `from concurrent.futures\nimport process` (inside _other_pools_alive); code-quality flags the mix.\n\n---------\n\nCo-authored-by: Gal Shubeli <galshubeli93@gmail.com>",
          "timestamp": "2026-12-09T12:22:45+02:00",
          "tree_id": "175878837d996528e985e919c29616f86c34078e",
          "url": "https://github.com/FalkorDB/Auryn/commit/a023d7c99e452f84af6b3b5513e165e40c6acd35"
        },
        "date": 1796811926048,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2236612055,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749160,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5144,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331461528,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.394,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6598090880,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23381647,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5769,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499608260,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4160614,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5688,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1697322479,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411915,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.118,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735739251,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219189,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.118,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765138,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2367,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "f85ab8359662812bcf995586d1e29787e710406b",
          "message": "feat(claude-plugin): install Auryn as a Claude Code plugin (#825)\n\n* feat(claude-plugin): install Auryn as a Claude Code plugin\n\nclaude-plugin/ packages the `auryn` MCP server and skill as a Claude Code\nplugin, and .claude-plugin/marketplace.json at the repo root lists it, so\n`/plugin marketplace add FalkorDB/Auryn` then `/plugin install auryn@auryn`\ninstalls Auryn with no pip step. The server runs through uvx, pinned to an\nexact falkordb-auryn release (Anthropic's plugin directory blocks unpinned\nlaunchers); the plugin's version is that release.\n\ntests/test_claude_plugin.py keeps the plugin version and the pin equal, the\npin exact, the plugin's skill identical to the packaged one, and the\nmarketplace entry pointed at the plugin. The skill now names both tool\nprefixes (mcp__auryn__* after `auryn install`, mcp__plugin_auryn_auryn__*\nfrom the plugin). release.yml notes the post-release bump.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(claude-plugin): PR #825 review — pin 0.8.6, say which settings the plugin inherits\n\nThe plugin now runs falkordb-auryn 0.8.6, the latest release.\n\nReview follow-ups in the READMEs: the plugin reads ~/.auryn/config.toml like\n`auryn install`, so a remote backend or GitHub metadata chosen there carries\nover (local storage is only the fresh-machine default); the migration step\nremoves only Claude Code's registration (`claude mcp remove` + the skill\nfolder) instead of `auryn uninstall`, which deregisters every agent; git hooks\nare installed only with the `commit` resync trigger.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(claude-plugin): pin 0.8.21 and disclose runtime installs and lookups\n\n- Pin the plugin to falkordb-auryn 0.8.21, the latest release.\n- README: say what else Auryn can download or run: fastembed and watchdog\n  from PyPI on first use (AURYN_AUTO_INSTALL=0 turns this off), the\n  scip-go / scip-typescript / rust-analyzer indexers found on PATH,\n  scip-java / scip-clang only when pointed at, the one-time Roslyn build\n  for C# (dotnet publish, NuGet), and the OSV lookup in reachable_cves.\n- Requirements: the local backend needs an Apple-silicon Mac or Linux\n  with glibc 2.34+, matching falkordblite's wheels.\n- plugin.json: declare the hosts it reaches under network.hosts (a\n  declaration for the directory listing; it blocks nothing).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): add the Claude Code plugin entry\n\nThe PR changes the packaged SKILL.md, so the changelog check asks for an\nentry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* feat(claude-plugin): add the plugin icon\n\nThe directory takes a plugin's listing icon only the first time it is\nsaved or submitted, and the validator warned ICON_MISSING. The icon is\nthe \"A\" from the Auryn wordmark (the letter with its three graph dots),\nredrawn as a vector in the wordmark's colors and rendered at 1024 px.\nThe SVG source is in docs/images/auryn-icon.svg.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(claude-plugin): answer the second round of review comments\n\n- Migration from `auryn install`: also delete Auryn's SessionStart and\n  PreToolUse hooks from Claude Code's settings.json (they name the\n  mcp__auryn__ tools the plugin doesn't have), and remove only the\n  skill's own SKILL.md instead of rm -rf on the folder. The root README\n  points at these steps and names the local-backend platforms.\n- Disclose what the deep pass can run and fetch: rust-analyzer runs\n  build.rs and proc macros and Cargo can download crates; scip-go can\n  download modules, and the Go toolchain since Auryn defaults\n  GOTOOLCHAIN=auto (GOTOOLCHAIN=local stops it). deep=\"off\" skips all\n  deep-pass indexers; commit/save resyncs never run them.\n- The hooks and the save watcher keep the uvx Python that started them:\n  re-index after a plugin update or `uv cache clean`, and stop the\n  watcher first with the save trigger.\n- \"in one tool call\" -> \"in a few tool calls\": the default tools find\n  a node, then follow it.\n- plugin.json: declare the Go proxy/checksum and crates.io hosts.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(claude-plugin): tie the plugin's skill and commands to the pinned release\n\nReview by Naseem on #825:\n- The plugin's skill is now the skill of the release it pins (v0.8.21),\n  not the moving packaged skill on main. The test compares it file by\n  file, recursively, with the skill at tag v<pin>, so a skill change\n  reaches plugin users only with a version bump. CI fetches that one tag\n  (the checkout is shallow and tagless). The step-0 prefix wording stays\n  in the packaged skill and reaches the plugin at the next bump.\n- The README's recovery commands (`auryn watch --stop`, `auryn forget`)\n  are pinned to the same version, and the test checks every `--from`\n  spec in the README.\n- Migration: skip the skill folder when it is a symlink, as\n  `auryn uninstall` does, so `rm` can't reach a folder of the user's own.\n- README: the plugin doesn't add the SessionStart/PreToolUse hooks that\n  `auryn install` does; say what users lose.\n- release.yml note: the bump also pins the README and copies the skill\n  from the release tag; `validate --strict` needs Claude Code 2.1.328+\n  (older versions reject `network` but still load the plugin).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(ci): fetch the plugin's release tag in the Windows job too\n\nThe Windows job also runs tests/test_claude_plugin.py, and its shallow\ncheckout has no tags, so the skill test failed there with \"tag v0.8.21\nis missing\". Fetch the tag there as well (bash shell).\n\nREADME, from the bot review: restart the server (restart Claude Code or\nreconnect from /mcp) before re-indexing after a plugin update or\n`uv cache clean`, since a running server re-writes its own (stale)\nPython into the hooks; and back up an edited SKILL.md before the\nmigration commands delete it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(claude-plugin): check every uvx command; don't call deep=\"off\" safe for untrusted repos\n\n- Naseem on #825: the README test only looked at specs after `--from`.\n  It now finds every `uvx` command (inline code and fenced blocks) and\n  requires each to run falkordb-auryn at the plugin's pin, so a bare\n  `uvx falkordb-auryn==...` or a `uvx auryn ...` (another package) fails.\n- Qodo on #825: `deep=\"off\"` skips the deep-pass indexers, but Auryn's\n  background workers and resync hooks start `python -m auryn` with the\n  repository as the working folder, which puts it first on the import\n  path. The README no longer presents `deep=\"off\"` as the way to index an\n  untrusted repository and says to index only repositories you trust.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(claude-plugin): remove the old skill from the folder auryn install recorded\n\nNaseem on #825: the migration step deleted ~/.claude/skills/auryn/SKILL.md\nwhatever its owner, even when `auryn install` had put its skill elsewhere.\nThe README now removes the skill the way `auryn uninstall` does: it reads the\nskill folder recorded in ~/.auryn/config.toml and runs Auryn's own\n_remove_skill on it (from the pinned release), which deletes the skill's\nSKILL.md and the folder if empty, keeps other files, and leaves a symlinked\nfolder alone. No recorded skill -> nothing deleted.\n\nChecked in a throwaway AURYN_HOME: recorded folder (user file kept, an\nunrecorded SKILL.md elsewhere untouched), symlinked folder (kept), no config\n(nothing removed), folder with only SKILL.md (removed).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-09T13:08:11+02:00",
          "tree_id": "25014057df611b89097acc3686f330dc77abadb1",
          "url": "https://github.com/FalkorDB/Auryn/commit/f85ab8359662812bcf995586d1e29787e710406b"
        },
        "date": 1796814652147,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2239014595,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3752779,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5331,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331370950,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.369,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6594742828,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23422939,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.6059,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499527953,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159716,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.556,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1697186464,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411400,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.109,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735990411,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218951,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1241,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981763935,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2475,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "34807727+Naseem77@users.noreply.github.com",
            "name": "Naseem Ali",
            "username": "Naseem77"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "5a2ddc7206c27321c774a5a3bdf254ee75c8bdb8",
          "message": "fix(python): a call through a module-level alias reaches the real function (#956)\n\n* Follow module-level aliases when resolving Python calls\n\nA call through a re-export like `execute = utils.execute` stopped at the\nassignment, so the call got no edge. Follow the alias to the real function.\n\n* Follow an alias only when it is a single-valued module alias in the project\n\nReview found the alias-following ran for every Jedi statement and took the\nfirst inferred value. A self.x callback, a local rebound on a branch or a\nlocal copied from a parameter got one confident edge (labelled resolved) to\nwhichever value inference saw, and the others were dropped. Stdlib aliases\nrenamed externs (threading.Lock -> _thread::LockType) and a classmethod alias\nbecame builtins.classmethod::__get__.\n\nNow only `name = dotted.name` at module scope, in a project file, with exactly\none inferred function/class (not a builtins descriptor) is followed. Anything\nelse falls back to the previous behaviour.\n\n* Add a CHANGELOG entry\n\n* Bind an alias where a direct call to its right-hand side would\n\nRe-review found that following the alias with infer took the value after\ndecorators ran: an alias of a functools.wraps wrapper, an lru_cache or a\ncontextmanager got no edge, and a decorator returning another function sent\nthe edge there. A project alias of a stdlib name also got a private extern\n(threading.Lock -> _thread::LockType).\n\nNow the alias is resolved with goto on the last name of its right-hand side,\nso `common.execute()` binds exactly like `lib.execute()`. infer is only used\nto check the alias has a single value. Short re-export chains are followed.\nThe callback guard case is dropped: it passed before the fix too; the\nmodule-scope check excludes callbacks by construction.\n\n* CHANGELOG: describe how the alias is resolved\n\n* Alias following: keep Jedi's paths, cache scripts, skip property aliases\n\nSecond re-review found:\n- The alias file's Script was built from the resolved path. Under a symlinked\n  root (a git ingest's temp dir on macOS, /var -> /private/var) Jedi then saw\n  it outside the project: a same-file alias became extern://python/__main__::\n  and a src-layout alias got no edge. Jedi's own path is used now; resolve()\n  is only for the in-project check.\n- A new Script per followed call made heavy aliases slow (an i18n-style alias\n  went from 0.4 s to 22 s for 1000 calls). Scripts are cached: the inline\n  oracle's cache, and a per-batch dict in the worker. 1000 calls through one\n  alias: 0.41 s (main: 0.24 s, with none of them resolved).\n- `_ = _translators.primary` (oslo_i18n) bound every _() call to the property\n  getter. A property on the right-hand side is not followed.\n\n* Follow a full chain of four aliases, ignore site-packages above the checkout\n\nReview follow-up. The hop budget counted the call site's own goto, so a\nchain of four module-level aliases stopped one short and the call lost\nits edge. It now allows the call site's goto plus four alias hops.\n\nThe site-packages check looked at the absolute path, so a checkout under\na folder named site-packages followed no aliases at all. It now checks\nonly the part of the path inside the project.\n\nThe classmethod and property tests now assert the exact project targets,\nso an empty result can't pass them. A comment explains why the\nsingle-value check infers at the reference rather than at the alias's\nright-hand side (that would miss a branch-dependent alias).\n\n* Don't follow an alias assigned on several branches or a property rebind\n\nReview follow-up.\n\n- 'if win: f = lib.x else: f = lib.y' with x and y wrapped by the same\n  decorator infers to one shared value, so the single-value check passed\n  and the call bound to lib.y alone. An alias whose name goto finds\n  assigned in more than one place is now not followed.\n- 'def f(): ...' then 'f = factory.primary': on reaching the property\n  the oracle answered with the alias statement pkg.i18n.f, which names\n  the def it replaced. It now gives no answer.\n\n* Give no Jedi answer when an alias chain runs past the hop limit\n\nReview follow-up. Past four hops the oracle answered with the call\nsite's alias statement, whose name can be a project def the alias\nrebinds ('def f5(): ...' then 'f5 = a4.f4'), so it named the wrong\nfunction. It now gives no answer, as it does for a property or a\nbranch-dependent alias.\n\n* Don't follow an alias whose right-hand side names several definitions\n\nReview follow-up. 'execute = impl.execute', with impl imported from a or\nb in try/except and both execute functions wrapped by one decorator,\npassed the single-value check (both infer to the shared wrapper), and\nthe call bound to a.execute. A followed hop whose goto finds more than\none definition now gives no answer; the call site's own lookup is\nunchanged.\n\n* Document and test that an undotted module-level alias is followed too\n\n* Docs: name plain aliases in the changelog, give the project-root reason for stdlib aliases\n\n* No answer for an uncertain alias or a dead end mid-chain, whatever order goto lists them in\n\n* Drop the loop's else: with no break, its body just follows the loop\n\n* Treat an unreadable parso cache file as a miss, so a torn read can't drop a CALLS edge\n\n* Skip the torn-cache patch when parso lacks its private loader\n\n_load_from_file_system is private to parso and jedi is pinned only from below. A release\nwithout it raised AttributeError while importing jedi_engine, disabling the Python ingestor.\nNow the patch is skipped (a torn cache file fails as it did before) and the import succeeds.\n\n* Test the parso-without-loader case through a fresh import\n\nThe patch runs when jedi_engine is imported, which had already happened when the test ran, so\nit only called the helper again. It now deletes the loader in a fresh interpreter before the\nimport (and only if parso has it, so it also runs on a parso that never did).\n\n---------\n\nCo-authored-by: Gal Shubeli <galshubeli93@gmail.com>",
          "timestamp": "2026-12-09T13:41:29+02:00",
          "tree_id": "4ec70870fe12a6492d9adbc5cf4bbc7f6989c02e",
          "url": "https://github.com/FalkorDB/Auryn/commit/5a2ddc7206c27321c774a5a3bdf254ee75c8bdb8"
        },
        "date": 1796816603163,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2238383250,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3758497,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2673,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331356429,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3013,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6598561543,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23462756,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.7572,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499625243,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159999,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4439,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1696123331,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411710,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9209,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735704105,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218953,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0987,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765740,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2029,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "34807727+Naseem77@users.noreply.github.com",
            "name": "Naseem Ali",
            "username": "Naseem77"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "0d677720698dd7aa4f2c362cd07f10f2e2c9f155",
          "message": "fix(ask): don't answer for a project named in passing (#957)\n\n* ask: use names in the question to narrow an ambiguous subject\n\n\"who calls delete_if_exists (oslo.utils fileutils)\" answered for the\noslo.utils Project (\"no callers\"). Other names now narrow the function's\ncandidates, and a Project/Module hint never wins over an ambiguous callable.\n\n* ask: pick the subject the same way wherever the hint sits\n\nReview found three gaps in the narrowing:\n- A Project hint that came first (\"in oslo.utils, who calls delete_if_exists\")\n  or in backticks still won, because the guard only fired after an earlier\n  ambiguous candidate. All candidates are now resolved first; a container\n  (Project/Module/Package/File) is never the subject while the question also\n  names a callable.\n- \"excluding nova\", \"outside nova\" and \"oslo.utils or nova\" narrowed to one\n  function. A question with a negation or \"or\" no longer narrows.\n- Qualifiers matched node ids, so a parameter name (\"request\") or a kind word\n  (\"method\") picked a symbol. Only qualified names and file paths are searched,\n  and domain words are skipped.\n\n* Add a CHANGELOG entry\n\n* ask: narrow only on named places, and keep a module subject\n\nRe-review found the previous rules too loose and too broad:\n- Any word that resolved to a function made a module subject skip, so\n  \"show usage of oslo_utils.fileutils\" answered for nova.cmd.usage. A\n  container is now passed over only when it is a hint: it places one of a\n  callable candidate's symbols, or the callable is written as code.\n- The negation list missed \"apart from\", \"ignoring\", \"and\". It is longer\n  now, and two qualifiers that point at different symbols cancel out.\n- Any word narrowed by substring (\"file\" picked fileutils). A plain word\n  qualifies only after in/from/under or inside parentheses, and qualifiers\n  match whole segments of the qualified name or path.\n- The kind-word test didn't guard the id exclusion; it now uses `func`.\n\nEach rule is pinned: switching any of them off fails at least one test.\n\n* ask: don't narrow on a place that names nothing; keep path endpoints\n\nSecond re-review found:\n- A place that matched none of the candidates was skipped, so in\n  \"(oslo utils)\" or \"(oslo-utils)\" the word `utils` alone picked nova's\n  function. A place that matches nothing now stops narrowing.\n- In a path question a code-like function made the module endpoint count as\n  a hint, so \"path from fetch_image to oslo_utils.fileutils\" lost its second\n  end. In path questions a container is skipped only when it places the\n  function.\n- \"who calls X from nova\" asks for callers in nova; `from` is no longer a\n  place cue.\n- Negations were checked across the whole question (\"not counting tests\"\n  turned narrowing off). They now count only within three words before a\n  place that matches a candidate.\n- The `_places` branch of the container check had no test; it now does\n  (\"who calls save in nova.objects.instance\").\n\n* ask: catch 'not in X', keep path ends, narrow on ::/#/\\\\ names\n\nReview follow-up.\n\n- 'who calls delete_if_exists not in nova' narrowed to nova's function:\n  the exclusion check wanted the excluding word right before the place.\n  It now also skips place and article words in between ('not in',\n  'except in', 'excluding anything in').\n- 'path from fetch_image to images' dropped the images module as a hint,\n  because fetch_image lives there. In a path question a container is now\n  a hint only when the question marks it as a place ('in X', '(X)').\n- Places only matched '.'- and '/'-separated segments, so C++/Rust\n  ('geo::detail::area'), Java ('Cls#m') and PHP ('Ns\\\\f') names never\n  narrowed. '::', ':', '#' and '\\\\' now separate segments too.\n- A Namespace is a container like a Module: named in passing it is not\n  the subject.\n- A node id in the question is no longer taken as a place, so it can't\n  stop the narrowing.\n\n* ask: treat a Rust Crate as a container, tighten two tests\n\nReview follow-up. A Crate named in passing could still become the\nsubject and answer 'no callers'; it is now a container like a Module\nor Namespace. The excluded-place test now requires the two-candidate\nlist, and the path test rejects a 'no path' answer and checks both\nends appear.\n\n* ask: hint only by place, never on an excluded or 'from' name\n\nReview follow-up.\n\n- A container was skipped whenever another candidate was written as\n  code, so 'show usage of `oslo_utils.fileutils` for fetch_image' and\n  'what does `geo` call, not `area`?' lost their subject. A container\n  is now a hint only when it places a callable the question names, or\n  the question writes it as a place ('in X', '(X)'). Excluded callables\n  are never hint evidence.\n- 'who calls delete_if_exists from nova.utils' narrowed to nova's\n  function, though 'from' says where the callers sit. A name that only\n  follows 'from' no longer narrows.\n- 'in images.py' cued 'images' as a place, dropping that module as a\n  path end. A place cue now needs the whole name.\n\n* ask: a quoted or bracketed name after 'from' is still where callers sit\n\nReview follow-up. 'who calls delete_if_exists from `nova.utils`' (or\n'(nova.utils)', or quoted) narrowed to nova's function, because the\n'from' check wanted the name right after the word. It now allows a\nquote, backtick or bracket in between. The namespace test now checks\nthe exact 'callees of geo' heading.\n\n* ask: a plain word a module holds doesn't make the module a hint\n\nReview follow-up. 'show usage of oslo_utils.fileutils' answered for\nfileutils.usage(), because the module held a function named after the\nquestion's verb, so it read as a hint about that function. Without a\nplace cue ('in X', '(X)'), a container is now a hint only for a callable\nwritten as code. 'who calls usage in oslo_utils.fileutils' still\nanswers for the function.\n\n* ask: ignore words inside node ids, accept quoted places, keep path ends\n\nReview follow-up.\n\n- 'from nova.utils, see python://nova.utils/...' narrowed, because\n  nova.utils inside the id didn't follow 'from'. Place scans now blank\n  out written-out node ids first.\n- 'who calls usage in `oslo_utils.fileutils`' answered for the module:\n  the place cue didn't allow an opening backtick. A quote, backtick or\n  bracket after in/under/inside/within is accepted now.\n- 'path from fetch_image in images to images' dropped the images end,\n  because one mention was a place. In a path question a container is a\n  hint only when every mention of it is a place.\n\nOne _cued() helper now does the place-cue check for both qualifiers and\ncontainers.\n\n* ask: mask node ids in the exclusion scan, let a path end narrow by place\n\nReview follow-up.\n\n- An excluding word inside a node id ('python://not/oslo.utils/...')\n  vetoed a real 'in oslo.utils'. The exclusion scan now blanks ids first,\n  like the other place scans.\n- 'path from fetch_image to delete_if_exists in oslo.utils' never\n  narrowed delete_if_exists: fetch_image, code-like, counted as a place\n  that matched neither hit. A code-like name that isn't written as a\n  place and places none of the hits is now skipped.\n\n* ask: an excluded or alternative name still blocks narrowing when it matches nothing\n\n* ask: treat C# Solution and Oracle Schema as containers, not subjects\n\n* ask: don't narrow a capped name lookup; Oracle Database is a container\n\nfind_symbol returns at most 50 rows, so with a common name one match for the place among them\ndoesn't prove it is the only one: narrowing could answer for the wrong symbol. A lookup that\nfilled its cap now keeps the list of candidates. An Oracle Database (it holds Schemas, no CALLS\nedges) is passed over as a subject the same way as Schema.\n\n* Move the CHANGELOG entry to its own spot in Fixed\n\nEvery open PR added its entry at the top of the Fixed list, so merging any one of them made\nthe others conflict there. A separate insertion point merges cleanly in any order.\n\n* ask: never answer for a capped lookup; a type named as a place is a place\n\n- A lookup that filled its 50-row cap was still answered for when preferring callables left one\n  hit among the rows returned; another same-named callable may be past the cap. Such a lookup now\n  gets the candidate list, headed \"matches at least 50 symbols\".\n- \"who calls save in Store\" answered for the Store class (no callers): a type holds methods and\n  has no CALLS edges of its own, so Class/Interface/Struct/Trait/Enum/Record/Protocol/Object join\n  the containers, and Store narrows save to Store.save.\n\n* ask: a Union is a container too; the cap test checks it covers its case\n\n- A C++ union holds methods, like a struct: added to the containers, with a case in the\n  container test.\n- find_symbol's LIMIT has no ORDER BY, so the capped-lookup test now asserts the function is\n  among the rows returned; otherwise it could pass without exercising the fix.\n\n---------\n\nCo-authored-by: Gal Shubeli <galshubeli93@gmail.com>",
          "timestamp": "2026-12-09T14:06:25+02:00",
          "tree_id": "7c540de3a0c324ba627b203e5d4484d681f3843d",
          "url": "https://github.com/FalkorDB/Auryn/commit/0d677720698dd7aa4f2c362cd07f10f2e2c9f155"
        },
        "date": 1796818128944,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2235535870,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3793077,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7204,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331360892,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3772,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6598182574,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23379639,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9343,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499672786,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159545,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5718,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1697784954,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411918,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2483,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735655352,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219306,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1375,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765129,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2523,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "142381599+juanjopolo25@users.noreply.github.com",
            "name": "juanjopolo25",
            "username": "juanjopolo25"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "57c06b89893a2b8627a4052fd94f4c2d1f80cce3",
          "message": "fix(compact): do not call a capped single hit unique (#1002)\n\n* fix(compact): do not call a capped single hit unique\n\n* docs(changelog): capped symbol lookups are never unique (#990)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-10T09:24:59+02:00",
          "tree_id": "ae71da448539f1efe37d569af82dc8b3a68f1034",
          "url": "https://github.com/FalkorDB/Auryn/commit/57c06b89893a2b8627a4052fd94f4c2d1f80cce3"
        },
        "date": 1796887668348,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2238642581,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3755912,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.4667,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331426417,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3746,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6597894850,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23422673,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.364,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499581021,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4161481,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5503,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1698539049,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411501,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.054,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736035847,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219130,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1162,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765129,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2296,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "167665311+SHANNWD@users.noreply.github.com",
            "name": "SHANN",
            "username": "SHANNWD"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "1dcfd2fbe79e50f0ca163ccfad9d525271b68d9f",
          "message": "fix(python): pick Jedi infer/goto candidates deterministically (#988)\n\n* fix(python): pick Jedi infer/goto candidates in deterministic sorted order\n\n* fix(python): bind no callee when Jedi's candidates disagree, keep every inferred type\n\nSorting the candidates made the pick stable but not right: a receiver typed\n`str | bytes | bytearray` always bound to `bytearray.endswith`, and\n`self.target.run()` with target an `A | B` always to `A.run`. Any single pick\nis a guess, so a call whose candidates name different callees now binds\nnothing (the ast rules then apply, with their shadowing guards), as the alias\nhops already do. Candidates that name one callee in several places still\nbind, preferring the project's copy. An inferred type with several candidates\nis recorded as all of them, sorted (`NoneType | str`), instead of one.\n\nReplaces the fake-candidate test with integration tests through real Jedi:\nreversing every infer/goto answer changes nothing (inline and precomputed),\nand a call through a union receiver gets no edge. Both are red on main.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): Jedi candidate order no longer changes the deep pass (#933)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-10T09:42:38+02:00",
          "tree_id": "958892bae153e48297a00df385716f833f631433",
          "url": "https://github.com/FalkorDB/Auryn/commit/1dcfd2fbe79e50f0ca163ccfad9d525271b68d9f"
        },
        "date": 1796888706668,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2235808973,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749797,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7323,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331398067,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3992,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6599127659,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23422886,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.138,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499592949,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4159926,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6272,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1697026941,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411571,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.258,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736001095,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218589,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1416,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981763939,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2703,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "167665311+SHANNWD@users.noreply.github.com",
            "name": "SHANN",
            "username": "SHANNWD"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "7ac5870f5797b39c47c99b98f6e06ea2ce484f73",
          "message": "fix(go): record calls and call_sites for generic calls parsed as index_expression (#986)\n\n* fix(go): handle index_expression and index_list_expression generic call sites\n\n* Keep indexed Go function values out of named call extraction\n\n* fix(go): see every type parameter and keep conversion call sites\n\nTwo follow-ups to the bracketed-generic-call classification:\n\n- `[A, B any]` binds both names and a generic receiver (`func (s *Set[K, V])`)\n  binds its own; only the first grouped name was treated as type evidence,\n  so `G[B]()` and `G[V]()` lost both their RawCall and call site.\n- The `F[T](x)` type-conversion path filtered its call site through the\n  function-wide value-name set, so a same-named binding declared only later\n  in a nested block dropped a real deep edge main kept. Over-recording a\n  site is safe (SCIP decides), so restore main's behavior there.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(go): guard #970 generic calls in the name pass and the deep pass\n\n- resolution: `sets.New[string]()` / `Empty[T]()` become name-pass CALLS\n  edges with their lines, while `handlers[0]()` through a parameter does not\n  resolve to a same-named package function.\n- callable_locations: exact (name, line) call sites for `Empty[T]()`,\n  `sets.New[string]()` and `fetch[T, int](a, b)`, and none for `fs[i]()`.\n- scip-go end-to-end (gated on the tool): Run gets resolved deep CALLS to\n  New, Empty and fetch.\n\nAll three are red against origin/main.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): Go generic calls with explicit type arguments (#970)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): select-case and type-switch bindings shadow a generic callee\n\n`case F := <-ch` and `switch G := v.(type)` bind values, so `F[T]()` indexes\nthe received slice rather than instantiating package function F. The binding\nscan missed both forms and would emit a wrong CALLS edge.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-10T09:56:13+02:00",
          "tree_id": "0034ba559b57bc6fdb26bffe4ce27729f153d585",
          "url": "https://github.com/FalkorDB/Auryn/commit/7ac5870f5797b39c47c99b98f6e06ea2ce484f73"
        },
        "date": 1796889516793,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2270479145,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3751291,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.8986,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331437886,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4296,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6633540431,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23424422,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.6159,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 116783,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 172,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48554,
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
            "value": 499605986,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4161647,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6683,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1741667577,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3410805,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3938,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 735879776,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218471,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1464,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765141,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2795,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "167665311+SHANNWD@users.noreply.github.com",
            "name": "SHANN",
            "username": "SHANNWD"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "d9f3b41550c743bb242d2b16d22df05b00884916",
          "message": "fix(mcp): scope deepening note to language-qualified projects in tool results (#987)\n\n* fix(mcp): scope deepening note to language-qualified projects in tool results\n\n* Scope deepening notes to rendered nodes and retain traversal snapshots\n\n* fix(mcp): own dotted ids and count every hit when scoping the deepening note\n\n- A Project owns ids that extend its id with '.', not only '/' or '::':\n  global-namespace C++/C# symbols (cpp://p.func.main()) and Java\n  default-package types hang off the Project id directly, so a mixed\n  result silently dropped their fast-depth warning.\n- Collect compact-answer ids once, in make_hits, instead of at four\n  render sites: rows cut by the budget (still counted in \"+N more\"),\n  endpoint header chains and future render paths can no longer drop a\n  warning. Over-collecting only errs toward the pre-#967 behaviour.\n  Reverts the ask.py change, which this makes unnecessary.\n- Restore the TOCTOU / deep_unavailable rationale the refactor dropped,\n  and test the after-read re-check (a project downgraded mid-traversal).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): deepening note scoped to the answer's projects (#967)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(mcp): re-check depth after the read only when the snapshot leaves the answer clean\n\nScoping always re-read Project depth after the traversal and gave locate a\nbefore-snapshot, which the bench gate measured as +13% MCP read queries\n(172 -> 195). Restore #799's cost model: the before-snapshot, scoped to the\nanswer, decides when it carries a note; only a clean one pays the re-check,\nand locate reads depth once, after.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): an id embedded in a synthesized id counts toward project ownership\n\nA route endpoint's id embeds its handler's (pyapi://python://demo/...#GET:/x),\nso a fast Python project lost its deepening note on an endpoint-only answer.\nEvery embedded <scheme>:// id now counts when scoping the note.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-10T10:17:20+02:00",
          "tree_id": "d81a9a678edf0c03272d37d2b8cdd0cb1ae3fe6b",
          "url": "https://github.com/FalkorDB/Auryn/commit/d9f3b41550c743bb242d2b16d22df05b00884916"
        },
        "date": 1796890774295,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2270537147,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3747730,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.41,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331409154,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3356,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6633397377,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23420561,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.8835,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515773947,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4163365,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5294,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1744447239,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411532,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0096,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736102336,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218892,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1048,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765756,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2183,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "gkorland@gmail.com",
            "name": "Guy Korland",
            "username": "gkorland"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "cb757cc54a131eaf709d66e0e0caf14b2a1417f7",
          "message": "ci: pin GitHub Actions to full commit SHAs (#1004)\n\nReplace mutable version tags with 40-char commit SHAs (version kept in a\ntrailing comment) to mitigate the mutable-tag supply-chain vector\n(CVE-2025-30066).\n\nCo-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>",
          "timestamp": "2026-12-10T11:30:35+02:00",
          "tree_id": "0a769e0ff88603a0071aa8eab6b36320ec7c35dc",
          "url": "https://github.com/FalkorDB/Auryn/commit/cb757cc54a131eaf709d66e0e0caf14b2a1417f7"
        },
        "date": 1796895173198,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2271849927,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749161,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6189,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331422511,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3569,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6631968112,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23423739,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.7749,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515691969,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4165475,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5714,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1744370256,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411434,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1651,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736133574,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219179,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1325,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981765108,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2379,
            "unit": "s"
          }
        ]
      },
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
          "id": "3be192a676357a2bf1e0a09b35ff1baba9bca5d0",
          "message": "fix(core): the local database starts again when its store is large (#1005)\n\nredis-py 8 lowered its default socket timeout to 5s. While FalkorDB decodes\na large graph at load the bundled redis-server does not answer, so\nredislite's startup ping timed out (it only retries on LOADING) and the\ndaemon exited. A 400 MB store loads in ~18s, so every CLI, MCP and viewer\nstart failed with \"local FalkorDB daemon exited early\".\n\nThe embedded client (daemon and in-process) now has no socket timeout and\na 600s start budget; ensure_server waits up to 600s, still ending early if\nthe daemon dies.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-11T21:13:50+02:00",
          "tree_id": "9f9de4fcf79d4701c48792aafd4924cc614598af",
          "url": "https://github.com/FalkorDB/Auryn/commit/3be192a676357a2bf1e0a09b35ff1baba9bca5d0"
        },
        "date": 1797016565828,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2269122569,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3748002,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.156,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 330954651,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3000431,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2989,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6632202050,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23343090,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.5323,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515229599,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4168451,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4271,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28242,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1740958791,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3411816,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8968,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736030323,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 218843,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0893,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 981843298,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1834,
            "unit": "s"
          }
        ]
      },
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
          "id": "82f8557146952de69d7f33340b8a468b75097826",
          "message": "fix(core): bound every repo-sized IN-list query; read timeout; surface failures (#975) (#983)\n\n* fix(core): bound every repo-sized IN-list query, read timeout, surface failures (#975)\n\nOn newer FalkorDB engines (edge, and the one falkordblite bundles -- the default local\nbackend), `MATCH (n:L) WHERE n.k IN $list` plans as an index scan plus a Filter that\nre-tests every row against the whole list, so it costs ~keys x rows. The linkage lookup\nsent one key per touched symbol: on 7 Python repos one query took 5s and timed out the\nwhole Python pass at the 1s default, and the CLI still exited 0.\n\n- graph_client: ro_rows_chunked (2,000-key slices, run concurrently on a shared\n  8-worker pool) and write_chunked (serial slices for SET/DELETE); every read now\n  carries the 30s write timeout; a read sending >2,000 items in one query is logged.\n- Routed every repo-sized list through them: linkage, incremental_scoped, every\n  language's resync index reads (which sent every file id even for a 1-file edit),\n  rust/cpp/java/go/c/lean/python/ts/bash incremental, graphql/http/grpc stitches,\n  C# endpoint prune, impact, git tags, viewer Expand All / communities.\n- `NOT x IN $list` (can't be chunked) and per-row list filters over scans moved to\n  Python or restructured to start from the indexed side.\n- auryn ingest/sync exit non-zero when a language's whole pass fails; the deepen\n  daemon records a dropped deep pass as deep_unavailable (shown by auryn_status and\n  auryn list).\n- Tests: the suite runs every chunked read in slices of 3, so the incremental == full\n  oracle checks that split reads add up; helper, surfacing and daemon tests added.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(#975): address review round 1\n\n- deepen daemon: a dropped deep pass stamps only the errored languages'\n  Projects (record_deep_unavailable via _deep_project_id), at the commit the\n  attempt ran at, on a fresh connection; skipped when a newer request for the\n  project is pending. python/lean added to _DEEP_PROJECT_SCHEMES.\n- ro_rows_chunked: dedupe keys; chunk several list params (product of\n  slices). Rust owner/name queries and resolution_ref_caller_files'\n  keys+prefixes now chunk both lists.\n- Expand All: far-endpoint filter back in Cypher (`b.id IN $page`).\n- detect_communities: reverted to the server-side scope.\n- impact: reads carry the query timeout; LIMIT counts distinct dependent ids.\n- lifecycle test for deep_unavailable reporting; unused imports removed.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(#975): address review round 2\n\n- Two-list queries no longer slice each list independently (every\n  combination of slices): new ro_rows_each + pair_slices slice the\n  (owner, name) pairs of the Rust lookups; resolution_ref_caller_files runs\n  one chunked query per list of its OR and unions them.\n- Expand All: far-endpoint filter in Cypher for a page up to one slice,\n  in Python above it.\n- impact: DISTINCT dep.id LIMIT first, then the metadata lookup.\n- The inline deep pass's error reaches LanguageReport.deep_error; the\n  daemon's drop stamp uses it, and writes only while the Project is still\n  at the attempted commit (record_deep_unavailable only_if_current).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(#975): impact reports each dependent with its own name and kind\n\nThe reverse-dependency read returns distinct dependent nodes (not a re-lookup\nby id, which could take metadata from a same-id node that never depended on\nthe change); rows are tagged by slice, and a slice that fills its cap counts\nas truncated. graph_client gains list_slices.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): chunk the run_cypher edge-endpoint lookup; bound impact's per-slice cap (#975 review)\n\n- run_read_query: the endpoint ids come from every edge the query returned, before the row\n  cap, so they can be repo-sized; read them through ro_rows_chunked (same timeout).\n- impact_of_diff: room for dropped changed symbols in each slice's LIMIT is at most one\n  slice's worth, not the whole changed set; a slice that fills it reports truncated.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(deepen): a whole-language failure fails the deep replay (#975 review)\n\nA language whose whole pass failed has LanguageReport.error set and no deep_status, so the\ndaemon logged the replay as deepened and never retried or recorded it. It now counts as a\nfailed replay like an errored deep pass, and its error is the recorded reason.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T09:55:55+02:00",
          "tree_id": "635a3caab76480cd7ff94206811424bb930f0e3b",
          "url": "https://github.com/FalkorDB/Auryn/commit/82f8557146952de69d7f33340b8a468b75097826"
        },
        "date": 1797148713027,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2272903389,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3758795,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.629,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331375472,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3003599,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3926,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6638124486,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23344161,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.7787,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515139910,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4165682,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5893,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1745855181,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3422784,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1804,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736688228,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219429,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1269,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982186597,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.228,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "167665311+SHANNWD@users.noreply.github.com",
            "name": "SHANN",
            "username": "SHANNWD"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "8836d556cb659aa6c5eee2f9bae37b5a5734bc53",
          "message": "fix(go): retain deep calls with sibling-file type arguments (#1008)",
          "timestamp": "2026-12-13T18:37:27+02:00",
          "tree_id": "48fb17e4ef410d5bf346af261b69ac9f92e76768",
          "url": "https://github.com/FalkorDB/Auryn/commit/8836d556cb659aa6c5eee2f9bae37b5a5734bc53"
        },
        "date": 1797180012539,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2273426940,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749160,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5865,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 331566607,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3003599,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.402,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51116,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6640320498,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23385837,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.7131,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515177509,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4167331,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6116,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1748207322,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3422612,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1559,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736909380,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219347,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1248,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982187789,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2472,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "167665311+SHANNWD@users.noreply.github.com",
            "name": "SHANN",
            "username": "SHANNWD"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "e33a0662858bb44636bd0c4942ea001a360b6d0c",
          "message": "fix(embed): refresh type vectors when member edges change (#1014)\n\n* fix(embed): refresh type vectors when member edges change\n\n* docs: note member-edge search embedding refresh\n\n* Count committed embeddings and exclude cache revisions from graph comparisons\n\n* Ignore embedding cache revisions in Ruby and Swift roundtrip snapshots",
          "timestamp": "2026-12-13T19:23:43+02:00",
          "tree_id": "26307a55c977f518799d7bb3b28a39e25ff53dba",
          "url": "https://github.com/FalkorDB/Auryn/commit/e33a0662858bb44636bd0c4942ea001a360b6d0c"
        },
        "date": 1797182754119,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2273019271,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749671,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3185,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 338418484,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100175,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3279,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51205,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6638048906,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23343679,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.802,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515242578,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4166675,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4822,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1747314558,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3423025,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0351,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 737034115,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219340,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1016,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982057067,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2027,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "3b7bff3bea06595318905fe86af27df7b20849c3",
          "message": "fix(mcp): suggest keyword refinement on lexical search misses (#1011)\n\n* fix(mcp): suggest keyword refinement on lexical search misses\n\n* fix(mcp): distinguish unavailable lexical indexes from misses\n\n* fix(mcp): report missing lexical index for an empty graph\n\n* fix(mcp): tighten lexical-miss hints, pin the free hit path, add CHANGELOG (#1011)\n\n- Hints follow the tool's terse \"x -- do y\" style and name the actual\n  remedy (index_repository()) instead of a generic \"re-index\".\n- fulltext_index_status: detect a missing graph key the way _read_catalog\n  does (\"empty\" in the message), not by exact error text.\n- Test that a lexical hit never reads the index status; cover\n  fulltext_index_status (None / OPERATIONAL) and raise_on_error on a\n  graph without an index in tests/core.\n- CHANGELOG [Unreleased] entry with the measured miss cost.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T19:41:59+02:00",
          "tree_id": "f7aa71081286a5992685b0aca10275135bb6598e",
          "url": "https://github.com/FalkorDB/Auryn/commit/3b7bff3bea06595318905fe86af27df7b20849c3"
        },
        "date": 1797183826549,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2273730455,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749295,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0556,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 338367295,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100175,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2533,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51205,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6645585510,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23386254,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.0106,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515367222,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4165631,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3633,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1748156338,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3422579,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.7529,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736839885,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219577,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0759,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982234169,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1636,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "ceda02834076ceeb368f5293210388e1112110a9",
          "message": "fix(core): identify missing batched CALLS endpoints (#1010)\n\n* fix(core): identify missing batched CALLS endpoints\n\n* fix(core): name missing endpoints for every batched edge type, not only CALLS\n\nThe follow-up endpoint check does not depend on CALLS: on a real Django ingest the\nsame root cause also drops HAS_FUNCTION and IMPORTS rows, which the CALLS-only\ncheck left as a bare count. Run it for any edge type whose batch comes up short,\nreport a File source's own path, and cover a non-CALLS edge in the tests.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): the endpoint check names a caller's own file property\n\nPython callables carry their file as `file_path` and sit under containment edges, not DEFINES,\nso a missing target reported source_path=None (CodeRabbit). Use the source's own file/file_path\nbefore the DEFINES lookup, as graph_queries' file lookup does.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T19:50:41+02:00",
          "tree_id": "034acd98e04f9fd3372f958dd7e2b8298cb69226",
          "url": "https://github.com/FalkorDB/Auryn/commit/ceda02834076ceeb368f5293210388e1112110a9"
        },
        "date": 1797184399988,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2273864684,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3789991,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.397,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 338342875,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100175,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3631,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51205,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6645746924,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23304056,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.1406,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515263104,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4167859,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5355,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1748674267,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3422276,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0186,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736889126,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219526,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1145,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982422903,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2193,
            "unit": "s"
          }
        ]
      },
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
          "id": "75c7435277425fc19b8bc56808b04e55c3bfadfd",
          "message": "test(go): cover every sibling type-argument callee form (#1003) (#1018)\n\n* test(go): cover every sibling type-argument callee form; document the deferred site (#1003)\n\nAdds a regression over the remaining forms of #1008's fix: a pointer type\nargument, a qualified callee, a method body, a same-directory file of another\npackage (go:build ignore + package main), the external test package, a local\nvalue shadowing the type name, and that the fast pass records no name-call for\nany of them. Documents indexed_callee's defer hook and why the package clause is\npart of the type key. Expands the CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* changelog: one entry for the Go sibling-file type-argument fix (Copilot)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T19:58:48+02:00",
          "tree_id": "0064bb2f3deb918c2bd47007a4c94494f7f8dc34",
          "url": "https://github.com/FalkorDB/Auryn/commit/75c7435277425fc19b8bc56808b04e55c3bfadfd"
        },
        "date": 1797184870754,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2273624493,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3749476,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2332,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 338368010,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100175,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3011,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51205,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6648409055,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23427636,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.6288,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108861,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48826,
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
            "value": 515259131,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4167736,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4462,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1747558578,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3422836,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8901,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736931286,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219368,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0975,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982421707,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1941,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "61a7e2d75edfb7f0c1fee958a0356d269ce38c28",
          "message": "fix(mcp): honor the test filter in JSON locate (#1013)\n\n* fix(mcp): honor the test filter in JSON locate\n\n* fix(mcp): classify locate tests before trimming provenance\n\n* fix(mcp): classify locate tests using inherited file paths\n\n* refactor(mcp): one test filter and one bounded read for text and JSON locate\n\nThe JSON locate fix re-implemented the text path's classification (own file,\nelse container's file, then is_test) inline, and paged through every match with\nORDER BY id(n) -- also when tests were included. That dropped the query's\nearly-exit LIMIT: DB records read rose up to 8x for include_tests=true and up\nto 25x (16 round trips) for a common name with tests hidden.\n\n- graph_queries.node_files: each node's file, own or inherited (one batched\n  read); make_hits and locate_nodes both classify on it with is_test.\n- graph_queries.locate_candidates: the over-fetch the text answer already used,\n  now shared, so JSON hides the same tests from the same matches in one query.\n- include_tests=true runs the original query unchanged.\n- Restore the empty-key rationale comment the change dropped.\n- The regression test checks the text answer agrees with the JSON one.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): JSON locate honors include_tests (#1013)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): read past a flood of test matches in locate, bounded, on both answers\n\nWith tests hidden, locate read one window of name matches (100 for limit=1);\nif all of them were tests, the answer was empty even when the production\nsymbol came next (CodeRabbit on #1013). The text answer had the same blind spot.\n\n- graph_queries.read_past_tests: the one page loop both answers use. The first\n  read is the answer's usual query; another follows only when that read was\n  full and left fewer than `limit` symbols, keyset-paged on a stable order,\n  at most LOCATE_MAX_READS (5) reads in all.\n- JSON: continuation pages are `id(n) > $after ORDER BY id(n)`; the first read\n  stays unordered so its LIMIT still stops the scan early.\n- Text: name_search orders exact-first then by id (same records read) and\n  takes a (rank, id) keyset cursor.\n- Tests: 105 test matches ahead of the production symbol on both answers,\n  and the read cap.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): locate reads past tests only when the first read kept nothing\n\nAn empty answer is the bug; a partial one is fine and its \"N in tests hidden\"\nnote already says why. Reading on whenever fewer than `limit` symbols were\nkept cost a common name whose matches are mostly tests (\"test\") up to 5 reads\n(~10x records) for a near-identical answer; it is back to one read.\n\nTest: a name with one production match among the first read's tests does\nexactly one name-match read on each answer.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): reading past tests after an unordered first read restarts in id order\n\nAn unordered LIMIT is an arbitrary subset, so continuing after its highest id could skip a\nproduction symbol with a lower id than every test it returned (CodeRabbit). JSON locate's first\nread stays unordered (its LIMIT stops the scan early); reading on now restarts from the start in id\norder. The text answer's first read is already ordered and continues as before.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): locate places test parameters, reports a capped search, deterministic tests\n\nCodeRabbit on #1013 (2026-12-13 18:05):\n- A Parameter carries no file or qualified name (TypeScript's), so a test\n  file's parameter was classified production. file_paths now follows\n  HAS_PARAMETER (callable -> Parameter, the shared cross-ingestor edge) in its\n  one batched read; the text answer lists parameters under their callable's\n  file instead of \"(no file)\" too.\n- read_past_tests returns `capped` when the read cap stopped a search that\n  kept nothing: JSON adds `hint`, the text header the same LOCATE_CAPPED_HINT,\n  so an empty answer is no longer indistinguishable from an exhaustive miss.\n  An exhaustive miss stays hint-free. The unordered-first-read restart now\n  recounts hidden tests instead of double-counting the first read.\n- Tests no longer depend on which rows an unordered LIMIT returns: the\n  include_tests=true checks cover every match, the one-read test uses a mix\n  whose every 100-row subset keeps 5-6 production symbols, and the cap test\n  seeds only tests.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T20:23:21+02:00",
          "tree_id": "5912d2685506f275863d8aa66a25ceb252622a94",
          "url": "https://github.com/FalkorDB/Auryn/commit/61a7e2d75edfb7f0c1fee958a0356d269ce38c28"
        },
        "date": 1797186435026,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2275560654,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3747492,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5594,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 338367288,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100175,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.396,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51205,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6644570322,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23301409,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.7112,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516432747,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4164696,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5701,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1748599510,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3423298,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1373,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 736924961,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219583,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1208,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982422892,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2379,
            "unit": "s"
          }
        ]
      },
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
          "id": "722e284b532db285b205f90c387c994b442e67b1",
          "message": "fix(embed): invalidate a type's vector when a member node is deleted (#1007) (#1020)\n\n* fix(embed): refresh type vectors when member edges change\n\n* docs: note member-edge search embedding refresh\n\n* Count committed embeddings and exclude cache revisions from graph comparisons\n\n* Ignore embedding cache revisions in Ruby and Swift roundtrip snapshots\n\n* fix(embed): invalidate a type's vector when a member node is deleted\n\nDeleting a member node (a removed Go method, a deleted Rust impl file) dropped\nits HAS_METHOD/HAS_FIELD/HAS_PROPERTY edge with the node, bypassing the edge-level\ninvalidation, so the owner kept a vector listing the gone member. Every node\ndelete that can remove a member (delete_node(s), the scoped engine's subgraph and\nsubtree deletes) now goes through graph_client.detach_delete, which bumps the\nowner's member revision and clears its vector in the same query.\n\nAdds end-to-end git-commit resync tests for Go, Rust and Swift; simplifies the\nmember-revision guard in write_embeddings.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: SHANN <167665311+SHANNWD@users.noreply.github.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T20:35:39+02:00",
          "tree_id": "5c514abebb254c8646669d2e3c56463feec136a9",
          "url": "https://github.com/FalkorDB/Auryn/commit/722e284b532db285b205f90c387c994b442e67b1"
        },
        "date": 1797187062236,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16229,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2273762454,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3748158,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.242,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339185171,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2959,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51205,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6642752036,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23343922,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.6646,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516234487,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4166132,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4495,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 191,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28217,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1746251848,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3423349,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8933,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 737001968,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219744,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0963,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 982241668,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1918,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "chenyangsu87@gmail.com",
            "name": "Chen-Yang Su",
            "username": "chenyangsu"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "85c89a1334db7254759b4d24feadbf9a7cb849dd",
          "message": "fix(rust): scope file-module items under their path-derived module (#860) (#894)\n\n* fix(rust): scope file-module items under their path-derived module (#860)\n\n* fix(rust): resolve same-named items by the module a reference reads (#860)\n\nWith file modules keyed apart, a name tie among same-named items in\nsibling modules was still broken by id order, so calls and impls could\nland on another module's item. Addresses the four CodeRabbit findings on\n#894 and generalizes them:\n\n- `_resolve_target` reads a known lexical scope first: the module a written\n  path or a `use` names (relative, then crate-rooted for 2015 `use`), else\n  the caller's own scope, then its glob imports; name-global id order only\n  when none decides. Used for path qualifiers (`Cfg::new()`), typed\n  receivers, DEPENDS_ON, impl traits, supertraits and alias walks (alias\n  walks read scope + written path only, which a resync's seed carries).\n- `impl crate::a::Cfg` binds `a`'s Cfg even where the impl's module has its\n  own Cfg (`_resolve_impl_owner`, shared by the SCIP join).\n- an impl method's body resolves in the impl block's module; its identity\n  stays the owner type's.\n- a project-relative path call (`child::f()`, `self::`, `super::`,\n  `crate::a::f()`) first matches the exact module it names from the\n  caller; main's looser fit rules stay as the fallback.\n- incremental: a new definition sharing a name with an existing one pulls\n  every file bound to a same-named item (`_same_name_rebind_files`), since\n  it can take a referrer over without removing any id. Delta corpus\n  c29-c37 locks this in (fails without the pull).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* chore(schema): bump graph schema to v2 for the Rust file-module ids (#860)\n\nEvery Rust item in a file module gets a new id. An incremental resync only\nre-keys the files it re-emits, so an existing graph would mix old and new\nids (and keep the collapsed nodes) indefinitely. Bumping\nGRAPH_SCHEMA_VERSION makes local graphs re-ingest once on upgrade and\nwarns for remote ones; the comment now names an id-scheme change as a\nreason to bump. CHANGELOG entry under Unreleased/Fixed.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(rust): skip the lexical read for a bare call with a single candidate (#860)\n\nMatches _resolve_target's len>1 guard; behaviour is unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): a written path resolves by that path; a field type where its struct declares it (#860)\n\nOnly a bare name prefers the caller's module. A name written with a path now resolves by\nthat path everywhere a type is named, instead of keeping just its last segment:\n\n- `impl crate::a::T for X` / `trait D: crate::a::T` keep the written trait path (RawImpl.trait_path,\n  RawType.supertrait_paths), so IMPLEMENTS/EXTENDS reach `a::T`, not a local `b::T`.\n- a receiver typed `crate::a::Cfg` calls `a::Cfg::load`; DEPENDS_ON for a parameter, field or\n  alias written `crate::a::Cfg` reaches `a::Cfg` (`_type_refs` carries each path's last segment\n  with its written path; a projection like `Self::Item` stays bare).\n- a path through an imported name (`use crate::a as m; m::Cfg`) reads the module the `use` names,\n  and a path into std/core/alloc (`std::fmt::Result`, `fmt::Result` under `use std::fmt`) names no\n  project type -- it used to fall back to any same-named project type, even another crate's.\n\nA field-typed receiver (`self.child.load()`) reads the field's type in its struct's module,\nthrough that module's imports, even from an impl block in another module; a parameter keeps the\nimpl's. The struct stores the imports its field types read as a hidden `_uses`, which the\nresync seed reads back, so an untouched struct resolves as in a full ingest (new differential\ncommits c38-c40 cover it; without the read-back c39 diverges).\n\nType texts and `use` lists are indexed once (lru_cache), so resolution stays as fast as before\n(FalkorDB's Rust crates: resolve 0.33s -> 0.32s).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): a file that adds a module re-decides the calls into it on resync (#860)\n\nA file is a module by its path alone (src/late.rs is `late`, no `mod late;`), so adding one makes\n`late` a project module: a full ingest drops an untouched caller's extern://rust/late::missing\nplaceholder edge, but the resync never re-read that caller -- its added-module lookup only saw\nmodules a file declares. Path-derived module names now go through the same lookup. Differential\ncommits c41-c42 (CodeRabbit, outside-diff finding on incremental.py).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): #[path] modules, alias imports and chunked same-name reads (#860)\n\n- `#[path = \"actual.rs\"] mod logical;`: the file keeps its path-derived module (`actual`, so a full\n  ingest, a resync and the SCIP join key its items alike), and resolution indexes its items under the\n  declared module too, so `logical::f()` reaches them. The parser records the attribute\n  (RawModule.path_attr); the File node stores its declarations as a hidden `_path_modules`, which the\n  resync seed reads back, and a resync that adds, drops or retargets one re-decides the calls into it.\n- An alias target reads its declaring module's imports (`use crate::z::Cfg; type Pool = Cfg;` names\n  z's Cfg): the alias's DEPENDS_ON and calls through it. TypeAlias nodes carry the hidden `_uses`\n  Struct already did; a bare name `use`-bound into std names no project type.\n- The same-name rebind reads slice their repo-sized lists through ro_rows_chunked (#975); their\n  `NOT id IN $new` filters went too (a new id is never in the pre-edit graph).\n\nDifferential commits c43-c49.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust,schema): path-module retarget re-emits impls and field owners; safe v2 migration (#860)\n\nA resync that retargets a `#[path]` module now pulls the file stamped on\nIMPLEMENTS of the module's items (a methodless impl defines nothing) and\nthe owners of fields typed through it (fields have no DEFINES edge).\nDifferential commits c50-c52 fail at c51 without this.\n\nThe schema migration deletes a local graph only when it can rebuild it\nexactly: the graph holds a language changed since the stamp\n(graph_model.SCHEMA_CHANGES; v2 = Rust only), every project in it is a\nregistered local repo, and each repo's ingest filters are recorded\n(registrations now keep --include/--exclude dir/ext and the dependency\npolicy, and the rebuild reuses them). Otherwise the graph is left as it\nis, the stamp stays behind, and the warning gives the forget-then-ingest\nsteps. Graphs already rebuilt are recorded so a retry skips them. The\nremote warning now names `auryn forget` (same connection flags,\n--project in a shared graph, drops embeddings) then ingest.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust,schema): inherent impls on path-module retarget; journaled, OS-robust v2 migration (#860)\n\n- A `#[path]` retarget also re-emits files defining methods of the\n  module's types (an untouched inherent `impl logical::X { fn f }`);\n  differential commits c53-c55 fail at c54 without it.\n- graph_plan compares a project's repo_uri with the registered dir in\n  one normalized spelling on every OS (resolved + normcase); a relative\n  or remote uri never maps. Fixes the Windows-only CI failure.\n- The migration rebuild runs its deep pass inline, so it runs under the\n  recorded dependency policy and its failures are seen before the graph\n  is marked rebuilt.\n- A graph is journaled (with its languages) in config before it is\n  deleted and leaves the journal only after a clean rebuild that brought\n  every language back. A journaled graph is rebuilt on the next attempt\n  whether it is now absent or looks unaffected, and the stamp never\n  advances while the journal is non-empty.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(schema): the v2 upgrade warns about affected graphs instead of rebuilding them (#860)\n\nThe schema migration never deletes a graph any more. On the first\ningest/sync after an upgrade it lists the graphs on the target DB that\nhold a language changed since the machine's stamp (SCHEMA_CHANGES: v2 =\nRust, v1 = every language), warns once per graph with the manual steps\n(`auryn forget` with the same connection flags, `--project` in a shared\ngraph, drops that repo's graph incl. embeddings, then ingest again), and\nadvances the stamp. A command with an explicit --host warns about that\nDB but leaves the stamp for the configured backend.\n\nThis retires the #851 delete + re-ingest path for every version, with\nthe rebuild journal, the rebuilt-graph record, graph_plan and its path\nhelpers, and the inline-deep rebuild. Registrations keep recording the\ningest filters and dependency policy.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-13T21:42:11+02:00",
          "tree_id": "5debb251405f23656ced9aa7a4a7b95051ad41b8",
          "url": "https://github.com/FalkorDB/Auryn/commit/85c89a1334db7254759b4d24feadbf9a7cb849dd"
        },
        "date": 1797191083091,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16250,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2276029237,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3766987,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7084,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339113850,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3808,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51210,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6644282860,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23513386,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9232,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516398763,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4166922,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6033,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28280,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1751875615,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3430767,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2224,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 738990651,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219528,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1389,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 983449342,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2498,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "30608+jkordish@users.noreply.github.com",
            "name": "Joseph Kordish",
            "username": "jkordish"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "2554eb845ecba9eadfce163ef0c9ea339773aadb",
          "message": "fix(rust): distinguish self field call receivers (#1012)\n\n* fix(rust): scope file-module items under their path-derived module (#860)\n\n* fix(rust): resolve same-named items by the module a reference reads (#860)\n\nWith file modules keyed apart, a name tie among same-named items in\nsibling modules was still broken by id order, so calls and impls could\nland on another module's item. Addresses the four CodeRabbit findings on\n#894 and generalizes them:\n\n- `_resolve_target` reads a known lexical scope first: the module a written\n  path or a `use` names (relative, then crate-rooted for 2015 `use`), else\n  the caller's own scope, then its glob imports; name-global id order only\n  when none decides. Used for path qualifiers (`Cfg::new()`), typed\n  receivers, DEPENDS_ON, impl traits, supertraits and alias walks (alias\n  walks read scope + written path only, which a resync's seed carries).\n- `impl crate::a::Cfg` binds `a`'s Cfg even where the impl's module has its\n  own Cfg (`_resolve_impl_owner`, shared by the SCIP join).\n- an impl method's body resolves in the impl block's module; its identity\n  stays the owner type's.\n- a project-relative path call (`child::f()`, `self::`, `super::`,\n  `crate::a::f()`) first matches the exact module it names from the\n  caller; main's looser fit rules stay as the fallback.\n- incremental: a new definition sharing a name with an existing one pulls\n  every file bound to a same-named item (`_same_name_rebind_files`), since\n  it can take a referrer over without removing any id. Delta corpus\n  c29-c37 locks this in (fails without the pull).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* chore(schema): bump graph schema to v2 for the Rust file-module ids (#860)\n\nEvery Rust item in a file module gets a new id. An incremental resync only\nre-keys the files it re-emits, so an existing graph would mix old and new\nids (and keep the collapsed nodes) indefinitely. Bumping\nGRAPH_SCHEMA_VERSION makes local graphs re-ingest once on upgrade and\nwarns for remote ones; the comment now names an id-scheme change as a\nreason to bump. CHANGELOG entry under Unreleased/Fixed.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(rust): skip the lexical read for a bare call with a single candidate (#860)\n\nMatches _resolve_target's len>1 guard; behaviour is unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): distinguish self field call receivers\n\n* fix(rust): a written path resolves by that path; a field type where its struct declares it (#860)\n\nOnly a bare name prefers the caller's module. A name written with a path now resolves by\nthat path everywhere a type is named, instead of keeping just its last segment:\n\n- `impl crate::a::T for X` / `trait D: crate::a::T` keep the written trait path (RawImpl.trait_path,\n  RawType.supertrait_paths), so IMPLEMENTS/EXTENDS reach `a::T`, not a local `b::T`.\n- a receiver typed `crate::a::Cfg` calls `a::Cfg::load`; DEPENDS_ON for a parameter, field or\n  alias written `crate::a::Cfg` reaches `a::Cfg` (`_type_refs` carries each path's last segment\n  with its written path; a projection like `Self::Item` stays bare).\n- a path through an imported name (`use crate::a as m; m::Cfg`) reads the module the `use` names,\n  and a path into std/core/alloc (`std::fmt::Result`, `fmt::Result` under `use std::fmt`) names no\n  project type -- it used to fall back to any same-named project type, even another crate's.\n\nA field-typed receiver (`self.child.load()`) reads the field's type in its struct's module,\nthrough that module's imports, even from an impl block in another module; a parameter keeps the\nimpl's. The struct stores the imports its field types read as a hidden `_uses`, which the\nresync seed reads back, so an untouched struct resolves as in a full ingest (new differential\ncommits c38-c40 cover it; without the read-back c39 diverges).\n\nType texts and `use` lists are indexed once (lru_cache), so resolution stays as fast as before\n(FalkorDB's Rust crates: resolve 0.33s -> 0.32s).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Chen-Yang Su <cysu@stanford.edu>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T06:45:54+02:00",
          "tree_id": "10bf7f80f965464123224b421c336a910aae1be0",
          "url": "https://github.com/FalkorDB/Auryn/commit/2554eb845ecba9eadfce163ef0c9ea339773aadb"
        },
        "date": 1797223721210,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16250,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2276699075,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3756711,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5504,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339164708,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3945,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51210,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6644755224,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23470483,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5675,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516398315,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4167892,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5582,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28280,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1749421723,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3432102,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1012,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 739103082,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219459,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1201,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 983449933,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2311,
            "unit": "s"
          }
        ]
      },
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
          "id": "25260ef66f914022b2e9c62c9e47caceca5ec2c1",
          "message": "claude-plugin: point at Auryn 1.0.0 (#1024)\n\nBump plugin.json's version, the .mcp.json and README pins to\nfalkordb-auryn[embedded]==1.0.0 (live on PyPI), and copy the skill from the\nv1.0.0 tag, per release.yml's after-release steps.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T09:54:17+02:00",
          "tree_id": "cd6961c9221e21ec7e20b7cf05782038e19af19f",
          "url": "https://github.com/FalkorDB/Auryn/commit/25260ef66f914022b2e9c62c9e47caceca5ec2c1"
        },
        "date": 1797234990231,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16250,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2276905344,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3758933,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.277,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339157555,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3305,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51210,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6644365255,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23427921,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.7726,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516346065,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4167985,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4595,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28280,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1749708993,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3433009,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9099,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 739228992,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219459,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.098,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 983448734,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.196,
            "unit": "s"
          }
        ]
      },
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
          "id": "26aa8131410d9a0a9e6cfae2dd6f886cf6a8e1b7",
          "message": "docs: bring README, docs/ and package READMEs up to v1.0.0 (#1026)\n\n* docs: bring README and docs/ up to v1.0.0\n\nDeep-pass language list (8 two-phase languages, SCIP engines), MCP tool\nprofiles (ingest_repository/list_graphs/use_graph/reachable_cves are\nAURYN_MCP_TOOLS=all), CLI flags (--deep async default, --workers,\n--force-hooks, install --include-deps/--agents-md, ingest group options\nbefore dir/repo, hook command), schema-upgrade warning + forget/re-ingest,\nCALLS lines, Rust file-module scoping, Go deep IMPLEMENTS, ADR 0008 and\nmissing guides in the docs index.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: package READMEs name the shipped deep passes; plugin README covers Lean's lake opt-in\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(website): fix stale language list, deep engines, tool names, license and search claims\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: address review on #1026 (deep opt-ins, async fallbacks, C++ compdb, provenance tags, rebuild steps)\n\n- cli.md: Java/C++/Lean deep needs AURYN_SCIP_JAVA/AURYN_SCIP_CLANG/AURYN_LEAN_LAKE; --deep async\n  falls back to inline for filters/--solution-name and local-path `ingest repo`; C#/PL/SQL do have\n  named commands; schema notice is per configured backend; re-ingest after forget with the same\n  --graph-name/--project-name/--trigger/--include-deps/filters.\n- graph-model.md: CALLS.lines absent without positions (PL/SQL accelerator); Lean's callables.\n- adding-a-language.md: a SCIP language also supplies CallableLocations to resolve_calls.\n- website + READMEs: C++ deep runs Clang with an existing compile_commands.json, not the build;\n  resolution tags are examples on call/inheritance edges; Lean fast pass isn't tree-sitter;\n  live SQL is a separate command; default MCP profile has one write tool.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: address CodeRabbit's second pass on #1026\n\nLocal default ref, rebuild drops embeddings and needs --solution-name, unknown\ncall-site lines, run sql's default graph, inheritance provenance where resolved,\nand the non-tree-sitter fast passes.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T10:26:49+02:00",
          "tree_id": "4ed7831b4af26431645563a14130fec82c72db99",
          "url": "https://github.com/FalkorDB/Auryn/commit/26aa8131410d9a0a9e6cfae2dd6f886cf6a8e1b7"
        },
        "date": 1797236973003,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 164,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16250,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 70,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2278126635,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3759233,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6681,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339190982,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3743,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 284,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51210,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 307,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6643467315,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23469562,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9492,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516400360,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4165275,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.588,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 193,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28280,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 80,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1750317027,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3432193,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1953,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 29,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 47,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 0,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 739104851,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 219044,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1346,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 983449929,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.246,
            "unit": "s"
          }
        ]
      },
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
          "id": "35a2ef822c8fcaf1afea059a81e235b5445337ad",
          "message": "feat: test-impact analysis (coverage collect/ingest, tests-for, per-branch graphs) (#1025)\n\n* feat(core): per-test coverage in the graph (COVERS) and test selection for a diff\n\nauryn coverage ingest records which functions each test ran (pytest contexts, Go per-test\nprofiles) as COVERS edges from the test's node; auryn tests-for picks the tests a diff needs.\nCoverage survives a resync. Impact maps Go/Rust/Java functions through File-[:DEFINES].\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: an import serving a changed function of its file adds no tests\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: licence, git and lint/format config files select no tests\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: hunks that only touch comments, blank lines or docstrings select no tests\n\nJudged on both sides of the diff, so commenting code out still counts as a code change.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: a new test method is selected under every subclass that inherits it\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: a parenthesised Python import over several lines is an import\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(rust): scope file-module items under their path-derived module (#860)\n\nApplied locally from PR #894 (chenyangsu) so the FalkorDB test-impact replay\ndoes not merge 17 same-named `register` functions into one node.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: fixes from the FalkorDB replay and order-dependent coverage\n\n- RESULTSET_SIZE unlimited: a 1M cap silently truncated 1.34M COVERS reads\n- any pytest-collected test* name is a test; no silent drop without a runner id\n- a failed test keeps its previous coverage and is selected until it passes\n- coverage follows a renamed (signature-changed) node by file and name\n- an existing function no coverage saw no longer walks its callers\n- order check: shared class/module setup and once-per-process code are flagged\n  and select every test in their files / every test\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: shared setup selects its files' skipped and setup-only tests; module test vs same-named method\n\nFound by bug injection on networkx (graph.py add_edges_from, ==->!=): 40 failing\ntests were not selected.\n- 38 graphml writer tests were skipped in the coverage run (lxml missing), so no\n  node was marked is_test; with the bug, BaseGraphML.setup_class fails before the\n  skip guard and every one of them errors. Shared-setup (order-scope) expansion,\n  module-level changes and folder-scoped data changes now add every test defined\n  in or inherited into those files, not only tests coverage saw.\n- TestEdgeSubGraph::test_graph_attr_dict ran no project code itself (setup_class\n  credited to the first test): same fix.\n- bipartite test_matching.py::test_eppstein_matching (module function) was\n  unresolved because TestMatching has a same-named method: the resolver now\n  prefers the candidate whose runner id matches exactly.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: an inherited test method resolves by its class's MRO\n\nOn networkx 138 of 4,631 pytest ids (TestMultiDiGraph::test_adjacency,\nTestDiGraph::test_degree, ...) matched no node: several bases define the\nmethod (an override, a diamond), so their coverage was dropped. The class's\n`mro` (Python ingestor) picks the one the runner ran; a base's own `mro`\ncontinues a chain cut at a cross-file base. 138 -> 0 unresolved.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: the runner's own test list, and per-test coverage in standard formats\n\n- `tests-for --test-list` (repeatable; pytest --collect-only -q, go test -list, cargo test -- --list,\n  or plain ids): a function is a test because its runner lists it, not because of its name. A new\n  test is selected under every id the runner gives it; a test-named helper is code; a listed test\n  with no function in the graph runs when its file changes. A list speaks only for its own\n  languages: the others are still guessed from names.\n- `coverage ingest --manifest`: {test id: coverage file(s)} in LCOV, Cobertura XML or Go\n  coverprofile, read by content. `--go-profiles` is kept as a hidden alias.\n- In Python a `def` line alone no longer means the function ran: a test run on its own records\n  every def its imports executed. One-line functions keep it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: tests marked from the runner's list; removed and renamed tests reported\n\n- `coverage ingest --test-list` marks the functions the runner lists as tests (coverage or not)\n  and unmarks, with their COVERS edges, the ones it no longer lists in its languages.\n- A resync that removes a test (deleted, or renamed) leaves its runner ids on the functions it ran\n  (`_lost_tests`, carried across resyncs, cleared by the next coverage ingest); `tests-for` reports\n  them and flags the functions no test runs any more.\n- With a list, ids the runner does not have are left out of the selection and reported.\n- Without a list, tests marked in the graph count as the tests of their files.\n- `coverage ingest --lcov`: one LCOV file, each record named by its test (TN:).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: coverage and test marks follow renamed, moved and re-signed code\n\nTests and covered functions keep `_body_hash`, a signed 64-bit hash of their source with their\nown name masked and whitespace collapsed. When a resync removes one, restore_coverage re-attaches\nits marks and COVERS edges to the one new function with the same name in the same file (a\nsignature change) or the same hash, same file first, else anywhere (a rename or a move), and\nrewrites a renamed test's runner ids. Only a rename together with an edit is reported as a\nremoved test. Confined to test-impact: the resync engines are untouched.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: `auryn coverage collect` runs the suite and records each test's coverage\n\nRunners from `.auryn/tests.toml`, else detected from build files: pytest (one run, per-test\ncontexts, junit for failures), every Go module (each package's test binary built once, each test\nalone, in parallel), Cargo workspaces (instrumented build once, each test alone, profile exported\nas LCOV). A `command` runner covers any other harness: a list command and a per-test run template\nwriting LCOV, Cobertura or a Go profile. `--dry-run` shows runners and commands. Ingests nothing\nwhen a configured runner lists no tests or most tests fail. Marks every listed test and records\nfailures for the \"failed last run\" rule.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: a graph per pull request -- graph copy/expire/delete/info, AURYN_GRAPH, --merge-base\n\n- `auryn graph copy SRC DST [--expire 7d]`: GRAPH.COPY, recording on the copy's Project nodes where\n  it came from and at which commit; `graph expire` (EXPIRE: writes do not extend it), `graph delete`,\n  `graph info [--json]` (origin, commit, expiry) for a CI job to decide when to copy again.\n- `AURYN_GRAPH` pins every command's default graph: a job on its own graph never reaches another.\n- `tests-for --merge-base REF`: the branch's own changes, as a pull request shows them.\n- `coverage collect`: the project's python is found as python, python3, else Auryn's own; pytest\n  writes no bytecode, so the tree stays clean and the graph keeps the git commit.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* graph info: one line per project, not per language\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* graph rename: publish a graph updated on the side in one atomic step; document the graph commands\n\nA PR job copying the default branch's graph must never catch it half-updated by a push job.\nThe push job now updates a staging copy and renames it over the original (RENAME is atomic in\nFalkorDB, and replaces the target). The staging copy's expiry and copy marks don't follow it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect: a failed build reports its cause (first error lines + last lines), not its last 300 characters\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect: a cargo test binary that cannot start is an error with its output, not zero tests\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (cargo): a failed test build is an error even when some binaries built; log each binary's test count\n\nCoverage from the part of the suite that built is wrong: FalkorDB's main crates failed to build while\ntwo fuzz crates' test binaries built, and collect went on to report 'no runner lists any test'.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (cargo): a failed build shows rustc's own errors (JSON on stdout), not only cargo's summary\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (cargo): add -C instrument-coverage without dropping the project's own rustflags\n\nRUSTFLAGS in the environment REPLACES every config rustflags. FalkorDB's Linux config adds\n-Wl,--allow-multiple-definition (RediSearch bundles its own std); without it its test binaries don't\nlink. The flag now goes through --config where cargo joins it with the project's: an always-true\n[target.'cfg(all())'] when the project has target rustflags (cargo joins every matching target\ntable), else build.rustflags (config layers' arrays merge). A RUSTFLAGS the user set is extended.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (cargo): a failed build shows each rustc error whole (a link error's command line cut to its head)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* tests-for: a submodule moved to another commit runs every test\n\nIt is a new commit of a dependency (FalkorDB links GraphBLAS, LAGraph and RediSearch from\nsubmodules), which can change any test's outcome. Before, its path fell to the 'tests under its\nfolder' rule and selected nothing.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* a shared graph carries its own schema version: no false 'schema changed' warning on a fresh machine\n\nThe schema-change check compared this machine's stamp (~/.auryn/config.toml) with Auryn's\nschema version. A fresh CI runner has no stamp, so every run warned that the shared graph\nmight be stale, though the same Auryn built it a minute earlier.\n\nEach project's :Project nodes now carry _schema_version, written after a clean ingest of a\ngraph that was current. Before an ingest, check_graph judges that graph's own version for the\nproject and warns, naming the graph, only if it is older. A project new to the graph is\ncurrent; one built before graphs carried a version falls back to the machine stamp, as\nbefore. The local migration is unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* changelog: per-graph schema version\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect --tests: re-record only the tests a change needs\n\nEach runner still lists all its tests (marks stay right) but runs only the given ids; every\nother test keeps its coverage (ingest_coverage replaces a test's COVERS only when it ran).\npytest gets the ids from a file through a small plugin (-p auryn_keep), not the command line,\nso a large subset can't pass the argument limit; a parametrized test matches its bare id.\nA runner none of whose tests were asked for is not an error.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* tests-for --json: known_tests, the number of tests the graph knows\n\nSo a caller can tell how much of the suite a selection is (the CI action runs everything above\na threshold rather than list thousands of ids).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect: a progress line every 30 s while tests run\n\n'coverage: 1,204 of 2,241 tests (54%), 6m10s so far, about 5m left' -- a whole-suite recording\ntakes minutes and CI logs stream it. Go/cargo/command count their per-test runs; pytest (one\ncaptured process) gets a small plugin that writes to Auryn's stderr through a passed fd, skipped\nwhen stderr isn't a file. AURYN_PROGRESS_EVERY sets the interval.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect: pytest-xdist across every CPU when the project has it\n\nPer-test coverage stays each test's own (checked on networkx: 609/654 identical, the rest only\ngain the one-time setup a worker's first test runs -- never fewer lines). 3.4x faster on a\nnetworkx subset with 4 workers. Progress reporting follows xdist (the controller counts).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ingest repo: key the clone cache by a local repository's real path\n\nGitRepoCache hashed the URI string, so every repository ingested as '.' shared one bare clone:\nthe second fetched the first's commits and its own were 'missing'. Bites a developer working in\ntwo repos, and a self-hosted CI runner serving several (the cache in ~/.cache persists).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ingest repo: read a local repository in place, no clone\n\nA local repository (a CI checkout, a developer's clone) is read from its own object store: no\nbare clone to make and keep in step, and with a shallow/blobless checkout no second place for\nobjects to be missing. Remote URIs still go through the cache.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* go: forwarding a non-router no longer forces a full recompute\n\nrouter_forwards lists every call passing along a local or parameter (ctx, *testing.B, ...), so\nthe 'forwards a router across files' fallback fired on nearly every Go file: Prometheus re-parsed\nall 765 files on each commit (17.5 s of a 29 s sync). Only a forwarded mounted subrouter, or a\nrouter-typed parameter passed down a chain, carries a route prefix across files.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* git source: one Repo per thread for blob reads, not one per read\n\nread_blob built a new git.Repo for every blob, each starting its own 'git cat-file' process\n(~16 ms a read): 1,193 reads were 19.7 s of a 28 s Prometheus sync (Go re-parse + k8s reading\nevery *.yaml). The cache drops its readers when pickled for a worker process.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (go): build the test binaries in parallel, with progress\n\nEach package's test binary was built one after another (Prometheus: 124 s before the first test\nran). The builds now run side by side, as many as tests do; the go build cache is safe to share.\nThe progress line names what it counts: tests, or test binaries.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (go): build the test binaries in one multi-package go test -c\n\nSeparate go test -c runs side by side each compiled the shared dependencies again (cold cache on\nPrometheus: 391 s against 306 s one by one). One go test -c -o DIR over many packages compiles a\ndependency once and links in parallel. Same-named packages (binaries are named by package) go in\nseparate rounds; a package that fails to build is reported and the rest still build.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect: detect pytest 9's native TOML config ([tool.pytest], pytest.toml)\n\nattrs configures pytest under [tool.pytest] (pytest 9's native table), which detection missed:\n'no test runner found', so the test-impact action never built a graph for it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (go): name test binaries as go does; a missing one is an error\n\ngo names a test binary after the import path's last element (a /vN suffix skipped), not the\npackage name: Prometheus's two main packages and two prompb packages lost their binaries, and\ntheir tests, silently (87 of 91 built, 0 errors). Now named as go does, and a binary that\nisn't there is always reported.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test impact: a pytest parameter holding '::' no longer hides its test\n\nmarshmallow's test_invalid_ip_deserialization[ff::aa:1::2] and click's ANSI-sequence params\nwere split at the '::' inside the brackets, so their coverage was dropped ('not found in the\ngraph'): a change only they exercise would not have selected them.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (go): only v2 and later are major-version elements in a binary's name\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (pytest): code with no source file is skipped, not fatal\n\nattrs' tests exec generated code under a made-up file name ('__init__' in the repository);\n'coverage json' failed on it, so no coverage was ingested at all. -i skips such code (it can't\nbe in the graph), and a failing 'coverage json' now reports its own error.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (pytest): a run that ran no tests is an error, not empty coverage\n\nOn marshmallow, pytest-xdist's workers collected the tests differently and refused to run any\n('Different tests were collected', exit code 1); the run was then ingested as 1195 tests with no\ncoverage, and every pull request selected nothing. Now: that xdist refusal falls back to one\nprocess, pytest exiting with anything but 0 or 1 is an error, and so is a run that recorded none\nof the tests it listed.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage collect (pytest): code run at import counts for the tests that depend on it\n\nWhat ran outside any test (conftest, plugins, importing the test modules) belonged to no test, so\na change to code a test module runs as it is imported was never selected: attrs' test modules\nbuild classes with @attrs.define at import, and a change in attrs' _make.py broke 3 tests that\nweren't selected. Now it belongs to every test, narrowed by a --collect-only pass (about a second)\nunder an import plugin: a line that ran only while importing given test modules belongs to their\ntests; one in a repository module first imported then stays every test's (its import-time code\nruns once, under whichever module comes first). networkx: 23 functions count for every test, all\nimport-time machinery (the backend dispatcher, configs, decorators).\n\nThe collect-only pass is separate because switching coverage contexts while an xdist worker\ncollects corrupts the worker's coverage data.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage: code every test depends on is flagged once, not a COVERS edge from every test\n\nWhat ran outside any test and isn't narrowed to a test module's import belongs to every test:\nnetworkx's import-time machinery, 23 functions, made 235k COVERS edges (+67%). It is now kept\napart (Collected.everywhere, read_pytest_json(everywhere=)) and ingest flags its functions\n_order_dependent, like code that runs once per process: a change to one runs every test. The\ncollect-only import pass runs beside the test run. networkx: 497k COVERS (+14%, test modules that\nrun library code as they import), recording 79 -> 86 s.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* tests-for --base/--head: read the head commit's files, not none\n\nWith --base and --head (how the action calls it) selection got no source for the new side, so\nit couldn't name a new Rust test (FalkorDB replay: 30 missed), recognise an import added for a\nchanged function, or see a moved submodule (the run-everything rule never fired). It now reads\n--head through git show, the reader the diff already uses: source_root may be a reader function.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* resync: snapshot only the coverage of the files the commit changes\n\nEvery sync read back every COVERS edge before the ingest and re-read them all after, whatever\nchanged (FalkorDB: 1.37M edges, 13 of an 18 s sync). A node in an unchanged file keeps its id and\nits edges, so only the edges into or out of the changed files' functions (both sides of a rename)\nare snapshotted and checked; when the graph's commit can't be diffed (a first ingest, a working\ntree, a commit gone) it is all of them, as before. networkx, real coverage over 6 commits: the\nsame COVERS edges, test marks and flags as the full snapshot; sync 2.4 -> 0.9 s.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* resync: check restored coverage by node, not one read per edge\n\nThe scoped snapshot checked which of its COVERS edges survived the resync one (test, function)\npair at a time. In FalkorDB's core files each function is covered by ~2,000 tests, so a 55-file\ncommit checked hundreds of thousands of pairs: 45 of a 60 s sync. The check now repeats the\nsnapshot's own two reads on the rebuilt ids -- the changed files' tests' edges out, and their\nfunctions' edges in.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* tests-for: read each head file once, through one git cat-file\n\nSelection reads a changed file once per function in it (a Rust test's runner id needs its\nfile's text), and each read started its own `git show`: about 5 s of a big commit's selection\non FalkorDB. A side of the diff is now read once per path, and a commit's files stream from one\n`git cat-file --batch`, closed with the reader.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* changelog: describe test-impact analysis\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: index is_test, one project read per ingest; Windows and CI-runner fixes\n\n- The coverage snapshot starts every resync from MATCH (t:Entity) WHERE\n  t.is_test = true: setup_schema now indexes :Entity(is_test), so a graph\n  without coverage reads nothing (it scanned every node: +3.2k records on the\n  bench's one-commit resync). Created after the :Entity back-fill, whose done-\n  marker is any :Entity index.\n- One read of the project's :Project nodes serves the schema check and the\n  changed-files diff; a sync already at the target commit skips the snapshot.\n- Windows: go names test binaries <pkg>.test.exe; no stderr fd is passed to\n  pytest (pass_fds is POSIX-only; progress lines only); pytest coverage paths\n  use / like the graph's.\n- Tests that commit set a git identity (a CI runner has none).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs: test-impact in README, graph model and architecture; cli.md fixes\n\nREADME: coverage collect / tests-for in the CLI block, and an \"Under the hood\"\nbullet. graph-model: the COVERS edge. architecture: how coverage and per-branch\ngraphs fit the lifecycle. cli.md: the missing tests-for heading, the coverage\ningest inputs count, and the --graph-name example (an ingest-group option).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: never ingest partial coverage as complete; safe graph copy --replace\n\nAddress the AI review of #1025:\n- coverage collect: a failing `pytest --collect-only` or command-runner list, an llvm-profdata /\n  llvm-cov failure, or a test that passes without writing its coverage is a runner error, not\n  empty coverage that replaces the test's COVERS edges\n- nested pytest roots: import-time code every test depends on reaches `everywhere` (the rebased\n  key is `<root>/`, not `\"\"`)\n- LCOV: any record without a test name is refused, also beside named ones\n- `--runner` no longer unmarks the other runners' tests; `--tests`/`--runner` (and `coverage\n  ingest`) clear `_lost_tests` only on the functions the ingested tests ran\n- `graph copy --replace` copies beside TARGET and renames over it; SOURCE == TARGET is refused\n- files opened with context managers (code-quality)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test-impact: keep other runners' test ids; Go exit-0 without a profile is an error; graph copy never half-makes a target\n\n- mark_tests with unmark=False (some runners only) merges a test's runner ids\n  instead of replacing the omitted runners' ids.\n- A Go test that passes without writing its coverage profile (os.Exit(0)) is a\n  runner error, like cargo's and a command runner's.\n- graph copy always copies to a temporary graph and renames it into place, so a\n  failed stamp leaves no half-made new target either.\n- The POSIX-shell collector tests skip on Windows; comments on the two\n  deliberate skips of malformed coverage lines; an unused constant removed.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): address the PR #1025 review (round 2)\n\nSelection:\n- documentation is told by folder and name, not suffix: test fixtures and data (`tests/`,\n  `fixtures/`, `data/`, ...), `requirements.txt` and `CMakeLists.txt` now select tests\n- a changed Go build directive (`//go:build`, `// +build`, `//go:embed`) is code, and selects\n  every test of its package\n- git's quoted (non-ASCII) and tab-terminated (space) diff paths are decoded; a removed `-- x`\n  line no longer reads as a file header\n- `tests-for` plain output: on run_all it prints every --test-list test, or exits 3 without one\n- `--project` (default: registered project, else folder name) scopes spans, marks and selection\n  in a graph shared by several repositories\n- the schema version is judged per language; an unversioned language no longer hides an older one\n\nCoverage completeness:\n- pytest runs with --maxfail=0 after addopts; a run reporting fewer tests than listed is an error\n- a failed `go test -list` is an error; LCOV `TN:` resets at end_of_record\n- `coverage ingest` reads every input before its first write\n- the coverage snapshot lifts RESULTSET_SIZE itself (not on a no-op sync); so does the CLI\n- removed-test notices survive the last test's deletion (`is_test = false`, same index seek)\n- setup_schema waits for the `:Entity(is_test)` index it creates\n\nData loss / CI isolation:\n- `graph copy` checks --expire first and sets it on the staging copy; RENAMENX without --replace\n- `graph rename` refuses SOURCE == TARGET before any write; a lost race restores SOURCE\n- AURYN_GRAPH wins over a registered graph (sync, forget, git-info, MCP, session hook)\n- a detached local checkout resolves to HEAD; checkout_into ignores (and repairs) sparse checkout\n\nGo incremental: a forwarded parameter whose type may be a router (aliases, embedding structs,\nrouter-like interfaces, unresolved project types) or any forwarded local subrouter forces the\nfull recompute.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): address the PR #1025 review (round 3)\n\n- partial coverage ingest never deletes the edges of parameter cases it did not re-run\n- a complete run clears `_lost_tests` only in its project; order flags keep their node in\n  the resync snapshot (is_test = false), so they survive a rebuild with no test marked\n- pytest outcomes checked by test id; a failed test with no coverage (pytest or Go) still\n  reaches ingest as failed\n- Go: a build constraint on a file of types only selects its package; stale Go ids are\n  left out under --test-list; a `+++ /dev/null` inside a hunk is no deletion\n- tests-for: plain output with run_all always exits 3; an unliftable result-size cap is an\n  error; known_tests counts this project's only\n- graph rename restores SOURCE when RENAME raises and SOURCE is still there\n- checkout_into clears sparse skip marks instead of dropping the index (deletions survive)\n- a pinned ingest/sync keeps the checkout's registered graph; `run`/`git-sync` honour\n  AURYN_GRAPH\n- Go incremental: forwarding any parameter not clearly a non-router (basic types, error,\n  context.Context, func types, containers of those) forces a full recompute; the type\n  classification is gone\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* lifecycle: a pinned job leaves the checkout's whole registration as it was\n\nNot only its graph: a pinned ingest without --project-name wiped the\nregistered project name, sending later unpinned syncs to the folder name.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T12:22:40+02:00",
          "tree_id": "2a7c93f34c562eca9f766b3709248db26e904e33",
          "url": "https://github.com/FalkorDB/Auryn/commit/35a2ef822c8fcaf1afea059a81e235b5445337ad"
        },
        "date": 1797243912626,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2321211315,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3758303,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6812,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339085056,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3789,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6686044383,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23812488,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9843,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516332862,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128384,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6207,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1796119615,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435110,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2159,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 782990524,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223134,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1354,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988742901,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2492,
            "unit": "s"
          }
        ]
      },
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
          "id": "b67b51905b611f56ba69ea2b72a48a6c39c965e8",
          "message": "claude-plugin: point at Auryn 1.1.0 (#1030)\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T12:45:02+02:00",
          "tree_id": "2f3af47a40224d5c010b5a75276cf0f0acd4f65b",
          "url": "https://github.com/FalkorDB/Auryn/commit/b67b51905b611f56ba69ea2b72a48a6c39c965e8"
        },
        "date": 1797245213107,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2320499893,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3815517,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0184,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339157851,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2455,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6686941002,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23811368,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.2105,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516214875,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128345,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3611,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1794254988,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435338,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.7425,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 782801395,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223075,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0836,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988743515,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1656,
            "unit": "s"
          }
        ]
      },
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
          "id": "7f9476249857ec945fc2898ef001a442a960f62a",
          "message": "ci: Auryn selects its own tests with the auryn-test-impact action (#1031)\n\n* ci: Auryn selects its own tests with the auryn-test-impact action\n\nA test-impact workflow beside tests.yml, which still runs the whole suite and\nstays the required check. Push to main keeps main's graph (Actions cache,\nembedded FalkorDB) and re-records the coverage of the tests the push changed;\na weekly run re-records everything; a pull request runs the tests it affects.\n\n.auryn/tests.toml runs pytest with the workspace's Python; .gitignore now\nignores .auryn/ contents except that file.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(test-impact): pin the action, show failures on main, keep ids with spaces whole, skip excluded files\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci(test-impact): action v1.0.1, pin Auryn 1.1.0, main's runs queue instead of cancelling\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T13:46:43+02:00",
          "tree_id": "b85974c173c94da075ef4c9f490174749e6ec68c",
          "url": "https://github.com/FalkorDB/Auryn/commit/7f9476249857ec945fc2898ef001a442a960f62a"
        },
        "date": 1797248971957,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2320353469,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3767608,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6297,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339083029,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4021,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6685988105,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23810535,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.866,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516349533,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128249,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5838,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1794860686,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435338,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2026,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 782784741,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 222800,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1316,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988743509,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2369,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "01513f8aa2f0477d024334d74ea34b239460bdda",
          "message": "fix(core): `trace_entrypoint` reported no tables for ORM-backed code (#814)\n\n* fix(core): `trace_entrypoint` reported no tables for ORM-backed code\n\nThe trace collected tables from READS/WRITES edges only, so code that\nreaches its tables through SQLAlchemy models (Class -MAPS_TO-> Table,\nwritten by the ORM stitch) returned none. A new `tables_mapped` list\nholds the tables the closure's models map to: a model is reached by a\nconstructor call (the Class or its `__init__`) or one of its methods.\nMAPS_TO carries no read/write direction, so tables_read/tables_written\nare unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(ask): the trace answer names the tables its ORM models map to\n\ncompact.trace (what `ask` renders for a trace question) listed only tables_read/written, so\nthe new tables_mapped never reached a user now that the trace_entrypoint MCP tool is gone.\nAdds a test (fails without the compact.py change) and the CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Roi Lipman <swilly22@users.noreply.github.com>",
          "timestamp": "2026-12-14T14:04:47+02:00",
          "tree_id": "bc1823c6a5342a1e680a33d4f1b0b68de8058623",
          "url": "https://github.com/FalkorDB/Auryn/commit/01513f8aa2f0477d024334d74ea34b239460bdda"
        },
        "date": 1797250053251,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2321016406,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3758335,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.5411,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339093780,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3923,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6686046654,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23810697,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.5868,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516349402,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4127345,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5659,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1795154657,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435292,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.1206,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 782833536,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223370,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1233,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988742323,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2319,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "dhillon.ashish15@gmail.com",
            "name": "ashishdhillon",
            "username": "ashishdhillon"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "0f612de70d8d0e110d2238d25e0d78248038681e",
          "message": "fix(go): use scope-precise lexical shadowing for generic calls (#1037)\n\n* fix(go): use scope-precise lexical shadowing for generic calls\n\nAddresses #1003.\n\nReplace the function-wide value/type pre-scan in `collect_calls` with a lexical-order, block-scoped AST walk so a value binding only shadows `F[T]()` after its declaration and within its own lexical scope (block, `if`, `for`, `switch`/`select` case, or `func` literal).\n\nThis recovers generic calls that appear before a later same-named binding, in the RHS of a self-shadowing `F := F[T]()` declaration, or in a sibling block, while continuing to suppress indexed-value calls where the name is genuinely shadowed.\n\n* fix(go): walk the scoped body with an explicit stack; visit assigned range/receive targets\n\nAddress the CodeRabbit review on #1037:\n- the lexical-scope walk is iterative again (scope frames on the stack, deferred\n  bindings as stack entries), so a deep generated expression can't raise\n  RecursionError and abort the file;\n- `for a[idx()] = range xs` / `case a[idx()] = <-ch` walk their left operand,\n  so the call in the target is kept as before.\nAdds regression tests for both and a CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Ashish Dhillon <ashishdhillon@Ashishs-MacBook-Neo.local>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T14:28:57+02:00",
          "tree_id": "7bef731a9339056c5f474452c0af82355f85be63",
          "url": "https://github.com/FalkorDB/Auryn/commit/0f612de70d8d0e110d2238d25e0d78248038681e"
        },
        "date": 1797251485253,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2342509844,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3768329,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7655,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339076689,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3748,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6704799194,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23810397,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.1984,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516372761,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128214,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5898,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1823801495,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435485,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3649,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 782967483,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 222564,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1422,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988742904,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2553,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "dhillon.ashish15@gmail.com",
            "name": "ashishdhillon",
            "username": "ashishdhillon"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "71e6bd0e00688f7d75b47d92cc4148d6561ecc30",
          "message": "fix(schema): check explicit --host DB graphs even when local stamp is current (#1033)\n\n* fix(schema): check explicit --host DB graphs even when local stamp is current\n\nCloses #1027\n\n- Gate the local schema_version early return in schema_migration.warn_if_stale on `stamps=True` so an explicit `--host` target still inspects its remote graphs once the machine's local stamp is current.\n- Add regression test in tests/core/test_schema_migration.py.\n\n* fix(schema): neutral notice when a --host DB can't be read and no schema change is known; changelog\n\nAddresses CodeRabbit's outside-diff note on #1033: with the local stamp current, a failed\n--host read logged \"schema changed (vN -> vN)\".\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Ashish Dhillon <ashishdhillon@Ashishs-MacBook-Neo.local>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T14:37:09+02:00",
          "tree_id": "7b39fc0f50d05822164bd753ad4d02340926d219",
          "url": "https://github.com/FalkorDB/Auryn/commit/71e6bd0e00688f7d75b47d92cc4148d6561ecc30"
        },
        "date": 1797252030930,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2343303032,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3780759,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3731,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339087572,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3345,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6707982207,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23766482,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.9402,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516374121,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128450,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4664,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1825191847,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435476,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0144,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783042889,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223280,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1063,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988741700,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1939,
            "unit": "s"
          }
        ]
      },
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
          "id": "fa4e0dd4d58c2e6342c8b2bafc8718c0b38bfc9c",
          "message": "perf(coverage): read per-test coverage straight from the data file, in parallel (#1039)\n\n* perf(coverage): read pytest's per-test coverage straight from the data file, in parallel\n\n`coverage collect` turned the combined `.coverage` into `coverage json --show-contexts`: one process\nwriting every context name again for every line and region. On Auryn's own suite that is a 6.9 GB\nJSON, 170 s on one core, then 190 s more for read_pytest_json to load it back.\n\ncoverage_reader.py, run by the project's Python (where coverage.py is installed), reads the data\nthrough coverage.py's API instead: files in a spawn-safe process pool, each worker opening the data\nfile itself, the same files the report would include (report include/omit, `-i`: a file without a\nsource or that doesn't parse is skipped), each context's lines in a file written once, contexts\nthat ran the same lines grouped. A Python file is checked by compiling it rather than by the\nreport's full source analysis, which decided only whether it was reported. Auryn's suite: 9.5 s,\n4 MB. read_pytest_json reads that report or the JSON (the fallback when the reader can't run: an\nold coverage.py or Python), 0.4 s instead of 190 s, every rule kept (import contexts, first imports,\n`everywhere`); a test module's import-time lines are now worked out per module, not per test.\n\nDifferential on the same data (Auryn's suite, 3,299 tests): the read coverage and `everywhere` are\nidentical from both report shapes.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* perf(coverage): map each line to its function once; write COVERS while mapping\n\ningest_coverage looked up the innermost callable of every line of every test by scanning the\nfile's callables, the same lines over and over across a suite: now each (file, line) is worked out\nonce (_Owners, also used by mark_order_dependent). Its writes go out from a thread of their own, in\norder and each with the write timeout, while the mapping goes on (_Writer: the first error is\nraised, the writes after it are not sent). A test whose edges were just deleted (a full replace)\ngets its COVERS by CREATE -- its functions are a set, no edge can be there -- the others (a failed\nrun, part of a test's parameter cases) still MERGE. Batches of 5,000 edges: 2,000 / 5,000 / 10,000\ntook 5.2 / 4.6 / 4.4 s on Auryn's 203k; both MATCHes are index seeks (EXPLAIN).\n\nAuryn's suite, 203,405 COVERS on a real graph: 7.1 s -> 4.7 s. Differential, the old and the new\ncode on the same coverage, from a clean graph and again on top of it with failed runs: identical\nCOVERS edges, is_test / test_ids / last_failed, _order_dependent, _order_scope, _lost_tests and\n_body_hash.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* changelog: faster coverage collect\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* coverage reader: leave [paths] remapping to coverage json; forward only Exception from the writer thread\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T14:54:58+02:00",
          "tree_id": "10e8102656fed1f14c030131780e3f932465440d",
          "url": "https://github.com/FalkorDB/Auryn/commit/fa4e0dd4d58c2e6342c8b2bafc8718c0b38bfc9c"
        },
        "date": 1797253156745,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2343252539,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3762072,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.746,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339080117,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3659,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6711171501,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23868974,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9449,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 516396078,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128832,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5826,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1826335806,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435409,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3032,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783448748,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223724,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1366,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988701919,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2479,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "dhillon.ashish15@gmail.com",
            "name": "ashishdhillon",
            "username": "ashishdhillon"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "968ca2ceba51a2b7f3f032e2da5b2affbf2b8f7e",
          "message": "feat(impact): include measured COVERS test coverage in impact_of_diff (#1036)\n\n* feat(impact): include measured COVERS test coverage in impact_of_diff\n\nCloses #1029.\n\nQuery `(t:Entity)-[:COVERS]->(c:Entity)` edges for changed symbols in `impact_of_diff` and expose them as `tests_covering_measured` and `tests_covering_by_symbol` alongside the existing name-matched `tests_covering` list.\n\nAlso suppress the 'no test coverage found on the blast radius' warning when measured COVERS evidence exists, and label measured coverage separately from name matches in `auryn impact` CLI rendering.\n\n* fix(impact): aggregate measured coverage per symbol, key it by id\n\nAddress the CodeRabbit review on #1036:\n- read COVERS as one row per changed symbol (collect in the query), so a\n  function the whole suite runs can't be cut short by RESULTSET_SIZE;\n- key tests_covering_by_symbol by symbol id, so same-named symbols in\n  different modules keep their own tests;\n- the CLI attributes coverage per symbol whenever several symbols changed,\n  even if only one is covered, and tells same-named symbols apart by id.\nAdds a CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* feat(mcp): cap measured covering tests per symbol in impact_of_diff\n\nA function the whole suite runs is covered by every test, which would flood an\nagent's context. The MCP answer now gives each changed symbol {count, tests}\nwith at most 20 ids, the real total in tests_covering_measured_count, and a\ntests_covering_truncated note pointing to `auryn tests-for`. The CLI and the\nPython API keep the full lists (cap_measured_tests in core.impact).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): impact_of_diff takes tests_per_symbol (0 = every id), so raw-diff callers can get the full list\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Ashish Dhillon <ashishdhillon@Ashishs-MacBook-Neo.local>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T15:11:16+02:00",
          "tree_id": "97d3e59baf2e1eb073bb4238c92afd2f70e2917a",
          "url": "https://github.com/FalkorDB/Auryn/commit/968ca2ceba51a2b7f3f032e2da5b2affbf2b8f7e"
        },
        "date": 1797254025292,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2342446233,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3778711,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7302,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339067844,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3657,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6705006791,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23874731,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9348,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517409058,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4130608,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5742,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1824382380,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435419,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3303,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783338934,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 222806,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1369,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988753175,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2435,
            "unit": "s"
          }
        ]
      },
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
          "id": "6e6a4485380a6e69e2e6e79ea721d3a02ff64747",
          "message": "Point the plugin and Auryn's test-impact workflow at Auryn 1.1.1 (#1040)\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T15:20:58+02:00",
          "tree_id": "03cb5b29c6e5bf495d9bf2925879ce6c2447e9ca",
          "url": "https://github.com/FalkorDB/Auryn/commit/6e6a4485380a6e69e2e6e79ea721d3a02ff64747"
        },
        "date": 1797254606759,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2343336024,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3785426,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.8515,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339085768,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4087,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6710558189,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23832673,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.2033,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517432861,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4129627,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6379,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1824376948,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435469,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.4207,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783363140,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223547,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1446,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988753185,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2664,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "dhillon.ashish15@gmail.com",
            "name": "ashishdhillon",
            "username": "ashishdhillon"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "ddeb39e55c6dd422be23a155e737f0def42d23c3",
          "message": "fix(server): terminate local daemon and redis-server on startup timeout (#1034)\n\n* fix(server): terminate local daemon and redis-server on startup timeout\n\nCloses #1006\n\n- Publish a provisional server.json record (starting=True, explicit pidfile) in run_server before blocking in open_embedded / RDB load, then update it to starting=False with server_pid once ready.\n- Ignore provisional (starting=True) records in _live and _start_daemon readiness checks.\n- On _start_daemon timeout, terminate both the spawned daemon pid and any redis-server pid discovered via server.json / pidfile (SIGTERM then SIGKILL fallback), and remove the provisional server.json and pidfile.\n- Add regression test in tests/core/test_server_manager.py.\n\n* fix(server): publish the real redis-server pid while the daemon starts; atomic record\n\nfalkordb-lite overrides serverconfig[\"pidfile\"] with its own temp-dir path, so the pidfile\nthis PR published never existed and a startup timeout inside open_embedded still left the\nredis-server running (CodeRabbit). The daemon now reads the pid falkordb-lite records in its\n`<db>.settings` registry (written once the server's socket is up, before the long load wait;\nan older file is ignored) and adds it to its provisional `starting` record from a small\nthread. The timeout cleanup and `auryn stop` both already kill `server_pid`, so no pidfile\nplumbing is needed. server.json is written via temp file + os.replace.\n\nTests: the timeout cleanup now exercises the `starting` guard (it used a 0s timeout, so the\npoll loop never ran); a test against the real falkordb-lite checks the record names the\nspawned redis-server while open_embedded is still blocked, and that a failed start stops it.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(server): never reap a starting daemon or clobber another daemon's record\n\n- ensure_server waits out a daemon whose record still says `starting` (its pid and\n  redis-server alive) instead of passing it to orphan reaping, which would kill a\n  still-loading server and spawn a second daemon.\n- run_server refuses to start while a live daemon is recorded, so it never\n  overwrites that record (and, on a failed start, deletes it).\n- The record is dropped only if it still names the owner: run_server's cleanup,\n  the timed-out-daemon cleanup and orphan reaping re-check the pid before unlinking.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(server): set ready under publish_lock on the failure path too\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(server): join the pid publisher before masking the stop signals\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Ashish Dhillon <ashishdhillon@Ashishs-MacBook-Neo.local>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T15:53:49+02:00",
          "tree_id": "f748a214e5490a3a1c1eea22e6a80e35c2816127",
          "url": "https://github.com/FalkorDB/Auryn/commit/ddeb39e55c6dd422be23a155e737f0def42d23c3"
        },
        "date": 1797256838233,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2343487084,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3807279,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.853,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339084841,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4085,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6709858649,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23792189,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.1982,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517398562,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4132044,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6365,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1827170878,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435305,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3874,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783282816,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223692,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1419,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 988753187,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.276,
            "unit": "s"
          }
        ]
      },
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
          "id": "d15755c74d3c22b952828c42c683a7a4d90f4bdd",
          "message": "feat(install): --no-agents sets up only the backend, leaving agent configs alone (#1038) (#1043)\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T16:00:16+02:00",
          "tree_id": "db1cbd87fe933d7dd97effd37547827692f64334",
          "url": "https://github.com/FalkorDB/Auryn/commit/d15755c74d3c22b952828c42c683a7a4d90f4bdd"
        },
        "date": 1797257597010,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2342979378,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3761402,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7027,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339082514,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3803,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6711409344,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23832042,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9367,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517389138,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4132260,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5839,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1824135516,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435372,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2632,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783342143,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 222792,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1255,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 989131779,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2481,
            "unit": "s"
          }
        ]
      },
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
          "id": "cbc4dcc3dfcbade84ce8c40d35a717e38144df01",
          "message": "fix(coverage): record import-time coverage when addopts turn on pytest-xdist (#1042)\n\n* fix(coverage): the import-context pass runs in one process whatever the project's xdist addopts\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(coverage): retry the import pass without the xdist options when the project switched xdist off\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T16:09:03+02:00",
          "tree_id": "ed53503b1f6e5183f9f4aa64cbb7a6551260a58a",
          "url": "https://github.com/FalkorDB/Auryn/commit/cbc4dcc3dfcbade84ce8c40d35a717e38144df01"
        },
        "date": 1797257923668,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2342121857,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3759242,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.1223,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339090417,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2844,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6710504441,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23789539,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4369,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517461190,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4134175,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4064,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1823348304,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435116,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8867,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783359193,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223910,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0908,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 989144094,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1681,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "ec04ff8d60ab0e6fea6af1a8efe84ba79ae6124f",
          "message": "fix(core): deepen daemon replays with the producer's dependency setting (#1017)\n\n* fix(core): deepen daemon replays with the producer's dependency setting\n\nThe background deepen daemon replays a queued request as a full ingest under\nits own environment. The request already carries AURYN_PARSE_WORKERS for this\nreason, but not AURYN_INGEST_DEPS (set by `auryn ingest --include-deps` /\n`--no-include-deps`). A daemon still running from an earlier ingest with the\nother setting therefore replayed under that one, dropping or keeping\ndependency files against what the user asked for.\n\nCarry the producer's AURYN_INGEST_DEPS in the request (only when set) and\napply it for that one replay, restoring the daemon's own value afterwards,\nthe same way as `workers`.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(deepen): a request with no dependency override replays with none\n\nThe daemon inherits the env of whichever ingest spawned it. Scoping AURYN_INGEST_DEPS only when the\nrequest carries a value left a daemon spawned by an --include-deps ingest replaying every later plain\ningest (no override -> the config default) with deps on. Always scope it for the replay: the carried\nvalue, or unset; restore the daemon's own afterwards. New test fails without it.\n\nAlso: the module fixture clears AURYN_INGEST_DEPS so a caller's env can't leak into the exact-payload\nassertion (CodeRabbit), and a CHANGELOG entry (require-entry check).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:21:42+02:00",
          "tree_id": "5374654052d90df711983b8a99820f53560e8e77",
          "url": "https://github.com/FalkorDB/Auryn/commit/ec04ff8d60ab0e6fea6af1a8efe84ba79ae6124f"
        },
        "date": 1797258645719,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2342206866,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3780756,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.8239,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339058286,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3987,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6710880825,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23790746,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.1553,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517405086,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4133283,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6201,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1823554430,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3439078,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3645,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783363140,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223564,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1389,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 989131785,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2574,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "2ead5e4cd665c1fd77d2ba891c5a0ca10eda494b",
          "message": "fix(skill): get_entities takes ids only; path_between has a depth limit (#989)\n\n* fix(skill): get_entities takes ids only; path_between has a depth limit\n\nThe packaged agent skill said names work wherever an id is asked for.\nOnly related and path_between resolve names (_node_ref); get_entities\nmatches ids, so a name comes back in `missing`.\n\nIt also didn't say path_between searches at most max_depth hops\n(default 8, limit 10). A longer chain returns found=false, which an agent\ncould report as \"no path exists\".\n\nFound by CodeRabbit on PR 825.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(skill): a path_between miss names the direction searched too\n\npath_between is directed by default, so found:false for (A, B) says nothing about B -> A. Tell the\nagent to report the hop limit together with the direction and edge types it searched (CodeRabbit).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(skill): a path_between miss that stopped at its limit is inconclusive\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:30:13+02:00",
          "tree_id": "ba9acf007db931525d85da780425d35664550b2b",
          "url": "https://github.com/FalkorDB/Auryn/commit/2ead5e4cd665c1fd77d2ba891c5a0ca10eda494b"
        },
        "date": 1797258901959,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16259,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2346261764,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3787591,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6826,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7448,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339089261,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3886,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51216,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6714640995,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23831379,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.8541,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517951040,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4129944,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5779,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1824394522,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435242,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2624,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783468234,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223193,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1234,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990399476,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2496,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "7566ae2feee9edab259b05681e8130f616f7c37b",
          "message": "fix(typescript): an ESM import of `./x.js` resolves to x.ts (#997)\n\n* fix(typescript): an ESM import of `./x.js` resolves to x.ts\n\nESM-style TypeScript (NodeNext projects, VS Code) names the emitted file in an import:\n`import { y } from \"./util.js\"` for util.ts. The resolver only tried the specifier as written and\nthen appended extensions (`util.js.ts`), so these imports never reached a project module: no\nIMPORTS edge, and no import-based call resolution through them. The resolver now maps a JS\nextension back to its TS source extensions, as TypeScript does, right after the exact path.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): entry for this fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): probe .d.ts for a .jsx import; drop the .mjs/.cjs mappings\n\n`.mjs`/`.cjs` mapped to `.mts`/`.cts`, which the ingestor never discovers (plugin.FILE_SUFFIXES),\nso the mappings could not fire (Copilot, CodeRabbit, review). `.jsx` now also probes `.d.ts`, as\nTypeScript does. The test covers the declaration-file case and that a real `x.js` still wins;\nthe CHANGELOG entry says so.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:32:03+02:00",
          "tree_id": "4b1beb51ef4b5a9c51886ee166dac884b1535853",
          "url": "https://github.com/FalkorDB/Auryn/commit/7566ae2feee9edab259b05681e8130f616f7c37b"
        },
        "date": 1797259333550,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2347163251,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3763999,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2207,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339077241,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3107,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51316,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6715340802,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23791980,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4575,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 518034834,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4131109,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4398,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1824452475,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435082,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9261,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 783577970,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223901,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.098,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990411591,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1887,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "e64573aeea3b9e0a31ead71da6ad53c28c822dee",
          "message": "fix(core): start Auryn's Python processes with -P so the repo isn't on the import path (#992)\n\n* fix(core): start Auryn's Python processes with -P so the repo isn't on the import path\n\n`python -m` puts the working folder first on sys.path, and Auryn starts its\nprocesses that way inside the user's repository: the MCP server, the hook\ncommands, git-hook and watcher resyncs, the FalkorDB server, the embed and\ndeepen workers, git-info sync and the pip auto-install. A repository with its\nown top-level click.py, pydantic/ or fastembed.py was imported in place of\nAuryn's dependency, crashing Auryn or running that file (Qodo on #825; the\npydantic MCP crash in the docs proof test).\n\nEvery `sys.executable -m` start now passes -P. A test starts the registered\nMCP command from a folder with a shadowing click.py (and shows the same\ncommand without -P runs it), and a guard keeps any `sys.executable, \"-m\"`\nfrom coming back.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(safe-path): run the registered mcp command; utf-8 source scan; accurate upgrade notes\n\n- The regression test ran `python [-P] -m auryn --help`, dropping the `mcp` token, so it didn't\n  exercise the registered command (Copilot). It now runs `<cmd> --help` and strips PYTHONSAFEPATH\n  from both runs, so the control differs only by -P even in a hardened shell (Qodo).\n- The source-wide guard read files with the platform encoding and failed on Windows (cp1252\n  UnicodeDecodeError -- the failing `windows` check); read as utf-8.\n- CHANGELOG: -P only stops Python adding the working folder (PYTHONPATH still applies, Qodo), and the\n  refresh steps are per surface: `auryn install` for MCP/agent hooks, re-index for git hooks, restart\n  a running watcher (CodeRabbit x2, Qodo).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:37:54+02:00",
          "tree_id": "65cdbe9fd180270284080196e3e2c12078d244a6",
          "url": "https://github.com/FalkorDB/Auryn/commit/e64573aeea3b9e0a31ead71da6ad53c28c822dee"
        },
        "date": 1797259532478,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2351135122,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3767698,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.205,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339070174,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.291,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51316,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6719303332,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23835046,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4984,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517969651,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4129428,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4331,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1827917037,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3445059,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.914,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 784369599,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223336,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0905,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990412872,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2192,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "3176203a0e194871f20bf0fcc25fc784090d0956",
          "message": "fix(impact): map a diff to the symbols it really changed -- context lines, methods, repo paths (#816)\n\n* fix(impact): map a diff to the symbols it really changed -- context lines, methods, repo paths\n\n`impact_of_diff` read the hunk header's range, so a plain `git diff` counted the context lines\nas changed; it followed only `DEFINED_IN`, so a change inside a method mapped to its class (or,\nin Go and Rust, to nothing); and it matched paths exactly against every project, so a diff taken\nabove the repo mapped nothing and a path two repos share matched both.\n\n- parse_unified_diff counts only `+`/`-` lines; removed lines alone anchor at the line above\n  them; the hunk counts end a hunk, so a removed SQL comment is not a file header.\n- _file_symbols also follows `File -DEFINES->` and the members a type in the file declares;\n  _innermost drops a type whose changed lines are all inside its callables.\n- _resolve_paths strips leading folders toward a project indexed from that folder, and callers\n  that ran git pass `repo=` to pick among projects; an ambiguous path is flagged.\n- _project_of uses the graph's Project ids (C++/PHP ids go on with a `.`), and endpoints are\n  deduped by route, not by name.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(impact): repo= wins over a longer path of another project; report a handler's declared route, not its stitched aliases\n\n- _resolve_paths: with repo= known, search every candidate length for the\n  project indexed from that folder before the unscoped longest-match\n  fallback (a longer path only another project holds shadowed it).\n- Endpoints: a handler's http-stitch EXPOSES_ENDPOINT aliases (concrete\n  values, ANY verb) count only when it declares no route itself.\n- Regression test for nested types (HAS_NESTED_TYPE after #849).\n- CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(impact): address review round on df2b79a9 (diff splitting, repo scope, member files, header ctors, non-HTTP endpoints)\n\n- parse_unified_diff splits on LF only (CR before LF dropped): a form feed or\n  U+2028 inside a changed line no longer ends the hunk early.\n- _resolve_paths: once `repo` is known to be indexed (a project from it, inside\n  it, or around it), a path its projects lack stays unmapped instead of falling\n  back to another repo's same-named file. Unknown repos keep the fallback.\n- Ruby and Swift callables carry `file_path` (the file declaring them), so a\n  reopened Ruby class's / Swift extension's members map to their own file, not\n  numerically against the type's file.\n- _innermost: a callable in the type's header (starts on the type's first line,\n  or holds one of the type's field spans -- Kotlin's primary constructor) no\n  longer hides the type; Kotlin Fields now carry line_start/line_end.\n- _route_key leaves non `VERB route` endpoint names (GraphQL fields) as-is, so\n  case-distinct fields are not merged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(impact): qualify the C# no-line-span case and path precedence; build the path set once\n\n- CHANGELOG + docs/cli.md: method mapping needs ingestor line spans; C#\n  without Roslyn has none, so its files are reported as unmapped.\n- docs/cli.md: describe the actual path precedence (as given first, the\n  project of the diffed folder preferred, then stripped prefixes) instead of\n  promising a single repo.\n- _resolve_paths builds set(wanted) once instead of per graph row.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(impact): honor Roslyn's `file`, scope fields to their file, declared routes win across handlers\n\n- _file_symbols: a symbol's own file is `file_path` or Roslyn's `file`, so a\n  partial C# class's methods map to the file declaring them instead of being\n  read against the class's file.\n- _field_spans only counts fields in the file being mapped; Ruby fields now\n  carry `file_path`, so a reopened class's field in b.rb no longer keeps the\n  class for an edit inside a method of a.rb.\n- _endpoint_names: a declared route wins over another handler's stitched alias\n  regardless of row order; stitched routes nobody declares are kept.\n- docs/cli.md: describe the deletion anchor and when a shared path is flagged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:44:01+02:00",
          "tree_id": "4569d4467331f120cebb3d8a8ed12561360af3fa",
          "url": "https://github.com/FalkorDB/Auryn/commit/3176203a0e194871f20bf0fcc25fc784090d0956"
        },
        "date": 1797259701726,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2351852191,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3762529,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6959,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339091194,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4003,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51316,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6719313515,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23829606,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9068,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 517951527,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128182,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5923,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1827846079,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3442020,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.267,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 784722512,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223155,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1295,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990252229,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2358,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "1ec847c5829b82fe8dc90fedb3d49f026d3bf5d2",
          "message": "fix(mcp): `locate` ranks the exact name first and takes `kind` in any case (#819)\n\n* fix(mcp): `locate` ranks the exact name first and takes `kind` in any case\n\nResults came back in storage order: on the Harbor graph `locate(\"charge\")`\nlisted `charges` and `submit_charge` before `charge`, and `limit=2` left the\nexact match out.\n\n- search_nodes orders name matches exact, then prefix, then substring\n  (case-insensitive); within each, a real definition before a cross-repo\n  placeholder, then shorter names first. With no name, storage order as before.\n- `kind` resolves case-insensitively against the kinds the graph holds nodes\n  of (new node_kinds/resolve_kind); the system labels Entity/Embeddable are\n  not kinds. An unknown kind finds nothing, and `locate` adds a `hint` with\n  the graph's kinds.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(mcp): JSON locate ranks its matches with the text answer's ranking before the limit\n\nJSON locate kept name_search's storage order (exact name, then id) and read\nonly `limit` candidates, so an extern:// placeholder stored before the real\ndefinition, or a substring match stored before a prefix match, could take the\nonly slot at limit=1. The text answer's rank moves to graph_queries.locate_rank\nand both answers use it over the same locate_candidates read.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:49:43+02:00",
          "tree_id": "a40142fc19fee5eb8c2f84e0063f943d6ba9be9a",
          "url": "https://github.com/FalkorDB/Auryn/commit/1ec847c5829b82fe8dc90fedb3d49f026d3bf5d2"
        },
        "date": 1797259924930,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 713,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2351812832,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3763264,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.2117,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339101246,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3079,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51316,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6717415398,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23910961,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.4088,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 518110037,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4128542,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4517,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1829564042,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435761,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8995,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 784685249,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223606,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0951,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990253426,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2123,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "70781ef94172ef6fee9fd17daa273d355ccaf081",
          "message": "fix(typescript): `new X()` reaches X's constructor in the deep pass (#995)\n\n* fix(typescript): `new X()` reaches X's constructor in the deep pass\n\nscip-typescript names a constructor `<constructor>`; the fast pass names the method `constructor`.\nSo no `new X()` matched X's constructor, the reference counted as external, and the deep pass also\ndropped the fast `new X()` edge. The deep pass now maps the SCIP name to the fast-pass name before\nmatching definitions.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): entry for this fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): the deep overlay retires a wrong fast constructor guess\n\nA `new X()` call site recorded the name `X` for the overlay, but the fast edge\nit should retire targets X's `constructor`, so a wrong guess (an aliased import\nbeside an unrelated same-named project class) survived beside the deep edge.\nThe call site now reports the name of the callable the fast pass targets.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:50:12+02:00",
          "tree_id": "a1f643613cc2fb9049c66caf774aafd01c2cef08",
          "url": "https://github.com/FalkorDB/Auryn/commit/70781ef94172ef6fee9fd17daa273d355ccaf081"
        },
        "date": 1797260076089,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2351859029,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3781016,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7602,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339066410,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3100015,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3697,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51316,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6719397388,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23788208,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0118,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 108858,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 518072296,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4129383,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5819,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 72,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1828366788,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435689,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3202,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 784691470,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223429,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1371,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990263090,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2463,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "b3ff7c39a8bf8c1a8ea583287e5a02f5d2d484d8",
          "message": "fix(sync): a removed HTTP call kept its CALLS_API and INVOKES edges on resync (#823)\n\n* fix(sync): a removed HTTP call kept its CALLS_API and INVOKES edges on resync\n\nDeleting `fetch(\"/api/x\")` (or a C# `GetAsync`) and resyncing left the caller's CALLS_API edge in\nthe graph, so the http-endpoints stitch rebuilt the INVOKES edge from it every run and traces still\ncrossed into the handler. Both sync paths missed it:\n\n- Full recompute: `_edge_fingerprint_query` excluded every edge into `extern://http/`, on the\n  premise that the seam's edges are hook-authored. CALLS_API is not: the caller's ingestor emits it\n  on every recompute. It is now diffed like any call placeholder; the other edges into an endpoint\n  (the stitch's EXPOSES_ENDPOINT, the k8s stitch's SERVES/ROUTES, C#'s declared EXPOSES_ENDPOINT,\n  which csharp git_sync prunes itself) stay excluded.\n- Delta: TS_SPEC did not list CALLS_API among its lateral (source-owned) rels, so the scoped\n  read-back never saw the edge. It does now.\n\nWith the edge gone, the stitch must also let the endpoint go: it GCs orphan endpoints right after\nclearing its own layer, so the EXPOSES edge it would re-add to a route-template handler no longer\nkeeps a caller-less endpoint alive. This is the same hunk as the forget fix\n(fix/forget-shared-graph), so either merges cleanly after the other.\n\nTests: removing the calls drops CALLS_API, INVOKES and the caller-side endpoints, keeping the\ndeclared one, for a TS caller on the full and the delta path and a C# caller (full); each fails\nwithout its part of the fix. The TS delta corpus adds and removes a fetch() (incremental == full\nfails at that hop without the spec change). A gate fails if a delta language's schema declares\nCALLS_API but its ScopedSpec doesn't list it as lateral. ADR 0006 states who owns which seam edge.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(sync): Python and Go delta resyncs also own CALLS_API\n\nBoth now emit CALLS_API (requests/httpx, net/http) and have delta specs, so a\nremoved call must diff its edge away as TypeScript's does. Go's schema declares\nCALLS_API like the other callers, so the generic lateral_rels guard test covers\nit. The e2e removal test gains python/go full+delta cases and spies on both\ndelta engines (Go uses the authored-shared one).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(http): early GC keeps Ingress-routed endpoints and declared edges\n\nWith the orphan GC now before resolution:\n- count ROUTES as a referrer, so an Ingress whose backend isn't indexed no\n  longer loses its endpoint before a code handler can be stitched to it;\n- never write an http-stitch EXPOSES edge for a handler that already declares\n  the endpoint, even via the MVC convention match -- the MERGE overwrote the\n  declared edge's provenance and the next clear deleted it (then the GC took\n  the still-declared endpoint once its caller left).\nADR 0006 + CHANGELOG updated.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(sync): a delta resync claims only HTTP CALLS_API, leaving GraphQL's to its hook\n\nAdding CALLS_API to the TypeScript/Python/Go delta specs' lateral rels made the\nscoped read-backs claim every CALLS_API edge, including the GraphQL hook's\n(into graphql:// operations), which the language resolver never re-emits. A\ndelta then deleted them: with the hook skipped an unchanged operation lost its\nlink, and a client that dropped its last inline operation and its GraphQL\ndependency lost the only evidence _prior_contribution needs, so the stale\nINVOKES stayed traversable.\n\nOne shared rule in core, graph_client.INGESTOR_OWNED_TARGETS\n(CALLS_API -> extern://http/), now drives the full-recompute edge query and\nboth scoped read-backs (read_scoped_fingerprints, read_authored_fingerprints).\nRegression test covers both cases and checks incremental == full.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(sync): reclaim a placeholder with its no-referrer check inside the delete\n\n_reclaim_orphans read each candidate's incoming-edge count and then deleted it\nin a second query. Different repo roots take different sync locks, so another\nrepo's resync could add a CALLS_API (or CALLS) edge to that placeholder or\nendpoint in between, and the DETACH DELETE removed it on the stale zero count.\n\nThe check and the delete are now one statement per label and chunk\n(`WHERE n.id IN $ids AND NOT ()-->(n) ... DETACH DELETE`). FalkorDB runs one write\nper graph at a time, so a referenced node is always kept. It is chunked per #975.\nwrite_chunked now returns its rows, so the caller can count what it deleted.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T16:53:55+02:00",
          "tree_id": "c22d66752d072a58758486d685e08c8eedc44ce8",
          "url": "https://github.com/FalkorDB/Auryn/commit/b3ff7c39a8bf8c1a8ea583287e5a02f5d2d484d8"
        },
        "date": 1797260230967,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2356139379,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3785170,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.36,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339145810,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3093,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6720287368,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23791186,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.9477,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 518400850,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4130193,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4822,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1830650730,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435189,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0452,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 785225678,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223290,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1028,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990259806,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2137,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "8d19f26a0dd3ae01c56d87f56d29bc383a2079a0",
          "message": "fix(go): a method call into another module of the same repo gets its CALLS edge (#978) (#994)\n\n* fix(go): a method call into another module of the same repo gets its CALLS edge (#978)\n\nscip-go indexes each Go module on its own, so a call from one module into a sibling module of the\nsame repo (a go.work workspace; Kubernetes' main module calling staging/src/k8s.io/*) is external in\nthe caller's index. A plain function call kept its fast edge, but a method call the fast pass cannot\nsee (`pod.ObjectMeta.SetAnnotations()`, `f().M()`) got no edge at all.\n\nWith more than one module, the deep pass now first collects what every index defines (a\ndefinition-only pass), then resolves each module's references against the other modules'\ndefinitions (`foreign_defs`, matched without the version field scip-go writes differently per\nmodule). A symbol two modules both define stays unresolved. One module -> unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): PR #994 review -- one parse per module, unpinned symbols resolve nowhere, changelog\n\n- Each module's index is resolved right after scip-go writes it, as before this PR, and keeps its\n  unresolved calls to project callable names (`pending_names`). `link_indexes` then resolves those\n  against the other modules' definitions. No index is held after its parse or parsed a second time\n  (the definition-only pass is gone).\n- A symbol any module defines but couldn't pin is left out of the cross-module definitions, so a\n  third module can't resolve it to another module's callable.\n- Tests: an IMPLEMENTS pair across modules, the unpinned-symbol rule, one parse per module.\n- CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): PR #994 review -- keep fast edges of unresolved same-name calls, veto unlocated defs\n\n- link_indexes records pending calls that resolve in no module (DeepCalls.unlinked); the Go\n  module merge no longer retires a caller's fast name-edges for a name while one of its\n  same-named calls is still unresolved (e.g. into a module that failed to index) -- Naseem77.\n- A callable an index defines but no fast-pass location holds is exported with the unpinned\n  symbols, so another module's copy of the same version-free symbol isn't taken as the only\n  definition (CodeRabbit). Single-index behaviour is unchanged.\n- Narrow the pending_names docstring (external calls sharing a project name are kept too) and\n  qualify the Kubernetes figure in the CHANGELOG.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): PR #994 review -- an unlinked interface call keeps its fast edge; one edge per deep pair\n\n- link_indexes: a foreign interface-method term that resolves in no module is\n  recorded in `unlinked` like any unresolved pending call, so a same-named call\n  of the same caller that did resolve no longer retires the fast edge (Copilot).\n- Go deep overlay: a fast edge kept beside a deep edge for the same pair (e.g.\n  run -> b.Get kept because c.Get could not resolve) is emitted once, as the\n  deep edge; two writes of one key re-counted it as added on every sync\n  (CodeRabbit).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): PR #994 review -- a call to a same-line ambiguous def blocks fast-edge retirement\n\nIn a multi-module deep pass, a call whose def this index could not pin (two\nsame-named defs on one line) is recorded in `unlinked`, like a pending call\nno index resolved. A same-named call that links across modules no longer\nretires the fast edge the ambiguous call still needs (CodeRabbit).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:00:14+02:00",
          "tree_id": "b0784dfce4f162f3c10d5ee9d1bae607de0a7197",
          "url": "https://github.com/FalkorDB/Auryn/commit/8d19f26a0dd3ae01c56d87f56d29bc383a2079a0"
        },
        "date": 1797260590324,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2365432588,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3820052,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 2.0342,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339154546,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4366,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6725317326,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23832579,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.6828,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 189,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 48958,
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
            "value": 518398296,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4126879,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6759,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1831892433,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3440104,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.5137,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 785461268,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223387,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1582,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990259198,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.3047,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "2e7ab28e133fea2963b20e1461e86370021da151",
          "message": "fix(core): callers of a method include calls made through its interface or base method (#996)\n\n* fix(core): callers of a method include calls made through its interface or base method\n\n`related(direction=\"in\", edge_types=[\"CALLS\"])` only followed CALLS edges into the method itself.\nA call written against an interface or base-class method (`IFileService.readFile`) resolves to\nthat method, not to the implementation (`FileService.readFile`), so every caller that goes through\nthe interface was missing -- in VS Code, most callers of a service method.\n\nCallers now also take the callers of the interface/base methods of the same name on any type the\nowner IMPLEMENTS/EXTENDS (up to 4 levels), plus a method-level IMPLEMENTS edge (Go). Crossing to the\ninterface method does not use up a level; a caller found only that way is marked `via_dispatch`.\nConstructors are never dispatched. Every other traversal is unchanged.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): entry for this fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): dispatch callers -- keep the plain walk, bound the read, no super()/overload leaks\n\nRework _callers_across_dispatch on top of the plain caller walk instead of replacing it:\n- The plain CALLS walk runs first (unchanged, recursive callers included -- seeding `visited` with the\n  center dropped f->f and a cycle back to it raised AttributeError). Dispatch-reached callers are\n  added after, up to `limit`, so a direct caller is never cut for a dispatch-only one.\n- `via_dispatch` = not in the plain walk: a caller with any direct path is never flagged (also at a\n  later level), and one reached only through a dispatch-only caller is.\n- Caller reads return DISTINCT callers capped in the database (LIMIT), not every (caller, target) pair.\n- A same-name method calling a base-CLASS method (a sibling override's super.m()) is not a caller;\n  interface methods have no body to super-call, so a composite delegating through one still counts.\n- An overloaded ancestor dispatches only to the same parameter count (HAS_PARAMETER).\n- Constructor exclusions add PHP __construct, Swift init, Ruby initialize, Python __new__.\n\nTests for each; 6 of them fail on the previous version.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): dispatch skips constructors by kind; Java/C#/Kotlin match arity even for a lone base method\n\n- A constructor is excluded by its CONSTRUCTOR kind as well as by name, on both\n  ends: a base's ordinary method named like a subclass (Base.Derived) no longer\n  dispatches to the Derived constructor, nor a subclass method Base() to the\n  base constructor.\n- In Java/C#/Kotlin an override keeps the base's parameter list, so a lone base\n  method of another parameter count is an overload and is not dispatched to.\n  TS/JS/Python/Ruby (optional params) and C++ (unnamed params) keep name-only\n  matching for a lone candidate.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): dispatch callers -- super() filter before the cap, only real overrides, ctors by kind\n\n- The sibling-override super.m() exclusion runs inside the capped caller\n  read, so excluded rows no longer fill LIMIT $cap and hide real callers.\n- It only drops a same-named Method whose owner EXTENDS/IMPLEMENTS the base\n  method's owner (a real override calling up). An unrelated Helper.dispose or\n  Composite.dispose(child) delegating to child.dispose() is a caller again.\n- Constructors are excluded by kind (CONSTRUCTOR; Swift INITIALIZER). Names\n  remain only where no kind is written: Python __init__/__new__, and Ruby\n  initialize on ruby:// ids. TS/JS init()/initialize() overrides dispatch.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:03:59+02:00",
          "tree_id": "14080e6c99203d39c35f75ef55d28f7e8dbc866b",
          "url": "https://github.com/FalkorDB/Auryn/commit/2e7ab28e133fea2963b20e1461e86370021da151"
        },
        "date": 1797260777234,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2365294588,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3799189,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.1204,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339153157,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2972,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6721248316,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23873545,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.2999,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526361874,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4198865,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.423,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1830608540,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3451923,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8555,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 785068260,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223488,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0954,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990272695,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1823,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "97f1c7c7788131221711d73ea94a0761c7c46420",
          "message": "fix(go): a call on a typed package-level var got no CALLS edge (#821)\n\n* fix(go): a call on a typed package-level var got no CALLS edge\n\nThe fast pass ignored `var_declaration`, so a package-level var was never\ntyped: `client.Do()` on `var client *http.Client` or `nc.Publish()` on\n`var nc *nats.Conn` got no CALLS edge, not even a stdlib extern://go/\nplaceholder, while the same call through a parameter worked.\n\nThe parser now keeps each explicitly typed name (`var x T`, `var a, b T`,\ngrouped `var ( ... )`) as a RawVar on RawFile.vars; `var x = expr` and `_`\nare skipped. `_member_types` adds the vars of the func's own file last, so\nthe receiver, params and receiver-struct fields still win.\n\nSame file only, on purpose: an incremental resync re-parses only the files\nit re-emits, so a var from an untouched sibling file would resolve a call\ndifferently than a full ingest. Two Go differential-corpus commits (c16/c17)\npin that: a package-wide lookup leaves a stale edge there.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): package vars never type a shadowed name and beat same-named fields\n\nAddresses the #821 review:\n- Copilot 4658422277: a local (`c := mk()`), named result or nested\n  func-literal parameter that reuses a package var's name no longer\n  inherits the var's type (no wrong `http.Client.Lock` edge). The parser\n  now exports each function's own bindings as RawFunction.local_values.\n- Copilot 4658422301: a package var ranks above a receiver field of the\n  same name (a bare `mu` is never an implicit field access in Go).\n- Copilot 4658422264 / CodeRabbit 4658429113 (`*Store` not stripped):\n  already fixed on main by #898's resolve_type_ref pointer strip; added\n  regression tests for `*Store` and `*model.Store`.\n- Update two tests for main's call-site `lines`; CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): a local type never resolves through a same-named package var\n\nAddresses the #821 review (Copilot 4912672695, CodeRabbit 4912700949):\n`type c = Other; c.Lock(c{})` inside a function names the local type, yet\n`var c *sync.Mutex` typed it, giving a wrong sync.Mutex.Lock edge. A local\ntype_spec/type_alias now joins RawFunction.local_values (the same function-wide\nshadow set main's #822 uses for imports), so the package var is not used.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(go): a type parameter shadows a same-named package var\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:10:01+02:00",
          "tree_id": "4d30bd2f698c18c62a2434550895d08baaf60972",
          "url": "https://github.com/FalkorDB/Auryn/commit/97f1c7c7788131221711d73ea94a0761c7c46420"
        },
        "date": 1797261125992,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2370768345,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3818562,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.153,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339146020,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2546,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6727291671,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 23873962,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.2444,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526430966,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4202812,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.463,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1834152584,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435209,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.873,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 787262441,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223740,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.084,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990272103,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1722,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "d57f9a0e605234b2a9b886b774c5ceedba172f01",
          "message": "fix(typescript): functions inside a `namespace` are extracted (#999)\n\n* fix(typescript): functions inside a `namespace` are extracted\n\nThe parser skipped `namespace N { ... }` / `module N { ... }` bodies, so every function, class and\nnested namespace declared inside one was missing from the graph, together with all calls to and from\nit. VS Code uses namespaces for many shared helpers (`Event.any`, `ThemeIcon.asClassName`). Namespace\nmembers are now extracted like top-level declarations, under their simple names -- the names the\ndeep pass's SCIP join and bare calls match on. Ambient `declare namespace` / `declare module \"x\"`\nblocks stay skipped. Parse cache v8.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): entry for this fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): namespace members get namespace-qualified ids and are bound only inside their namespace\n\nReview follow-up (Copilot, CodeRabbit, Naseem):\n\n- A namespace member's id now carries its namespace path (`a.ts.func.Range.from(value)`,\n  `a.ts.class.Ev.Inner.C`), so same-named members of two namespaces and a top-level declaration\n  are distinct nodes instead of one merged node with every caller of each. `name` stays simple\n  (what SCIP's definition join matches on); the path is kept on the raw decl and on the node as\n  `namespace`. Ids agree across resolve, streaming build_plan and callable_locations.\n- Namespace members stay out of the project-wide name tables. A bare name (call, `new`, JSX tag,\n  type ref, heritage) inside a namespace looks in the enclosing namespaces of the same file first\n  (innermost outward); from anywhere else it never reaches a namespace member, so module-scope\n  `parseInt(...)` no longer links to a private `Hidden.parseInt`.\n- The incremental seed skips namespace members (`namespace IS NULL`), matching the full pass;\n  new equivalence cases cover it.\n- Parse cache v10 (v8/v9 left to the concurrent TS parser PRs).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(typescript): parser tests for bare `module N {}` and ambient declarations\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:11:52+02:00",
          "tree_id": "4f952c30e6c6297ea7b3b4f562fb96e6b0c5023e",
          "url": "https://github.com/FalkorDB/Auryn/commit/d57f9a0e605234b2a9b886b774c5ceedba172f01"
        },
        "date": 1797261685962,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2375045864,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3822032,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3571,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339160677,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3289,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6736557595,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24692300,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.8668,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526424631,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4205736,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4925,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1836187121,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435611,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0021,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 789379766,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223860,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1029,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990259697,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2025,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "d0484d157a1c8385d8dca891e05b44e295674d1b",
          "message": "fix(core): `auryn stop` left the background daemons running, and a wiped AURYN_HOME started a second one (#824)\n\n* fix(core): `auryn stop` left the background daemons running, and a wiped AURYN_HOME started a second one\n\nThe embed and deepen daemons reconnect through `ensure_server(load_backend())`,\nso after `auryn stop` a daemon with a queued request started the local\nFalkorDB again. And deleting AURYN_HOME under a live daemon deleted its flock\nfile: the next ingest locked a new file and started a second daemon that\ndrained the same queue beside the first (how the Harbor demo, which runs\n`auryn stop` + `rm -rf $AURYN_HOME`, ended up embedding every node twice).\n\n- `auryn stop` stops the deepen daemon, then the embed daemon, then the\n  server. Deepen goes first because its re-ingest queues an embed request.\n  It prints one line per daemon it stopped; with nothing running the output\n  is unchanged.\n- Each daemon checks, at every poll and before each request, that the file at\n  its lock path is still the one it holds (same device and inode). If it is\n  gone or replaced, the daemon exits, and it removes the pidfile only if the\n  pidfile still names it, so the new daemon's pidfile stays.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): stop helpers report a daemon still finishing a request; uninstall stops the daemons too\n\n- stop_embed_daemon/stop_deepen_daemon keep the pidfile of a daemon that has not exited after the\n  stop wait, so is_daemon_running() still sees it (review: they claimed success on timeout).\n- New server_manager.stop_background_daemons() (deepen, then embed) shared by `auryn stop` and\n  `uninstall`; `stop` says a daemon still finishing a request is doing so instead of 'Stopped'.\n- Lift the lock-file identity check into home.holds_lock_file(), shared by both daemons.\n- CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): stop helpers leave a replacement daemon's pidfile; Windows skip for the open-file unlink test\n\n`stop_deepen_daemon` / `stop_embed_daemon` removed the pidfile once the signalled daemon was\ngone, even if a new daemon had written its own pid there meanwhile, so the next `auryn stop`\nmissed it. They now remove it only while it still names the pid they stopped (stale branch too).\n\nAlso: `auryn stop` help and docs no longer call it a no-op on a remote backend (the daemons stop\nwith either backend); the CHANGELOG entry no longer guarantees the pidfile is preserved or that\na second daemon can't start; the lock-file test is skipped on Windows, which can't unlink an\nopen file.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(deepen): a deep pass dropped after stop does not restart FalkorDB to record it\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(deepen): a request finishing after stop spawns no embed daemon\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:20:08+02:00",
          "tree_id": "415033873104eb6126a2934f33fd736054cf6bff",
          "url": "https://github.com/FalkorDB/Auryn/commit/d0484d157a1c8385d8dca891e05b44e295674d1b"
        },
        "date": 1797261829938,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2374078845,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3808604,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3733,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339111534,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3263,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6737288074,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24652697,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.9423,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526271224,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4204365,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.515,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1837240366,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435387,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0386,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 789722722,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223792,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1025,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990327273,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2027,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "6eeed0d4e7fa44a67ffd50e2e7034a99a2e7af9e",
          "message": "fix(lifecycle): shared-graph forget left the repo's seams, \".\"-ids and registry entry (#818)\n\n* fix(lifecycle): shared-graph forget left the repo's seams, \".\"-ids and registry entry\n\n`forget --project P` in a shared graph deleted only `<lang>://P/...`:\n- the registry entry was matched on the stored project_name, which is empty for a repo\n  indexed under its folder's name (always, through the MCP index tools), so it and its\n  resync trigger stayed;\n- the repo's extern placeholders, pyapi/javaapi routes, topics and HTTP seams stayed, and\n  so did ids continuing the project id with \".\" (PL/SQL tables, C++/Rust top-level items);\n- endpoints it served kept resolved:true, and an endpoint whose only caller it was survived:\n  the HTTP stitch GC ran after re-adding its own EXPOSES edge.\n\nForget now owns both the \"/\" and \".\" ranges (nested projects excluded; successor upper\nbound, since FalkorDB's index scan can stop short of a chr(0xFFFF) bound), reclaims the\nout-of-prefix neighbours left with no edge, re-runs the post hooks, and matches registry\nentries on registered_project_name. The HTTP stitch GCs right after clearing its layer.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(http): an endpoint a k8s Ingress still routes to is not an orphan\n\nWith the GC moved ahead of resolving, an Ingress-only endpoint (ROUTES, no SERVES because its\nbackend workload is not in the graph) lost the stitch-matched handler that used to keep it, and\nwas deleted with its ROUTES edge. Count ROUTES as a referrer. (Copilot review on #818.)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lifecycle): forget reclaims seams in bounded batches; post hooks get an empty source\n\n- _reclaim_unreferenced sends its seam ids one _LIST_CHUNK slice at a time: a repo can hold\n  thousands of placeholders, and main bounds every repo-sized IN/UNWIND list since #975.\n- _rerun_post_hooks passed source=None. On main, grpc-contract lists its .proto files from the\n  source and the new graphql-schema hook lists files too, so both raised (logged) on every forget.\n  They now get a source that lists no files and take their graph-only path.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lifecycle): register the project name the graph holds\n\nA local `ingest repo .` names its project \".\" (and a `repo.git` folder names it \"repo\"), but\nthe registration stored no name, so registered_project_name fell back to the folder's name:\n`forget --graph G --project .` left the entry and its resync trigger, and a commit-hook sync\nre-ingested the repo as a second project. `ingest repo` (CLI and MCP) now passes the report's\nproject name, and wire_trigger stores it whenever it differs from the folder's.\n(Copilot + CodeRabbit review on #818.)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): shared-graph forget\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test: call _unhook_repo with its new (path, graph_opt, plan) signature\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lifecycle): forget keeps GraphQL contracts other repos declare and recomputes resolved\n\nA GraphQL operation records its owners in `declared_by`, not in an edge, so the\nseam reclaim deleted an operation a remaining repo still declares once the\nforgotten repo's caller/resolver edges were gone. The reclaim now leaves\nownership-backed seams to the owning hook.\n\nThe GraphQL hook stopped at its gate on forget's empty source, so an endpoint\nwhose last resolver was forgotten stayed resolved. An empty source now runs the\ngraph-wide rebuild, and forget hands the hooks the forgotten repo's folder as\nthe source identity, so that repo's own declarations are dropped.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(lifecycle): post hooks get only the forgotten project's own registered folders\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(forget): worktrees forgotten together don't keep shared hooks for each other; keep-registration message\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:38:53+02:00",
          "tree_id": "493e05a3c5fbe72a3d538b8edfd4162b332a58c5",
          "url": "https://github.com/FalkorDB/Auryn/commit/6eeed0d4e7fa44a67ffd50e2e7034a99a2e7af9e"
        },
        "date": 1797262867743,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2373653900,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3817538,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3231,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339116607,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2982,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6736074058,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24738517,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.8034,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526230425,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4204790,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4709,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1838241217,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435561,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9847,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 789597190,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 222780,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1002,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990209143,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1999,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "e3addf0b5f39e6b95585307bd73ff006f794e1d6",
          "message": "feat(events): link Go publishers and subscribers through the message-bus stitch (#815)\n\n* feat(events): link Go publishers and subscribers through the message-bus stitch\n\nThe stitch's patterns were lowercase-only, so a Go service never got a Topic,\nPUBLISHES_TO or SUBSCRIBES_TO edge: Go's broker APIs are capitalised\n(`nc.Publish(\"order.placed\", data)`) and its Kafka clients name the topic in a\ncomposite literal (`kafka.Message{Topic: \"orders\"}`).\n\nGo callables (`go://` ids) now also get a Go pattern set: NATS/JetStream,\ngo-redis, RabbitMQ amqp091 (routing key on publish, queue on consume), and the\nKafka clients kafka-go, sarama, confluent-kafka-go (subscribe side) and franz-go.\nThe set never runs on other languages. The precision rules are unchanged:\ncomments stripped, complete string literals only, `_valid_topic`, plus\n`expvar.Publish` and NATS's queue-group argument excluded.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(events): read Go broker calls argument by argument; Go set replaces the capitalised pair on go:// callables\n\nAfter merging main (#899 added a capitalised Publish/Subscribe pair for all languages), Go\ncallables ran both sets, so amqp091's exchange still became a topic. On go:// callables the\nGo set now replaces that pair; other languages keep it.\n\nThe Go set is rewritten around a string/rune/bracket-aware argument scanner (_go_args):\n- amqp091 Publish/PublishWithContext: routing key by argument count, not by literal booleans\n- a topic is only a whole string-literal argument (no strings.ToUpper(\"x\") capture)\n- composite literals: only the literal's own top-level Topic/GroupTopics fields; GroupTopics only on readers\n- braces/commas inside strings, raw strings and runes no longer truncate a literal\n- ctx held in a field (s.ctx), trailing commas, mixed literal/variable channel lists\n\nAdds CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(events): Go stitch reads only broker literals and real code, restores main's receivers\n\n- Composite literals count only under the client's own package name (kafka./sarama./kgo.),\n  so `pb.Message{Topic: \"x\"}` no longer mints a PUBLISHES_TO edge.\n- Five-argument Publish is amqp091 only when the 3rd/4th args are plain flags; JetStream's\n  variadic options (`nats.MsgId(..)`, a spread) keep the subject in slot 0.\n- Expression receivers (`s.conn().Publish(..)`, `conns[i].Subscribe(..)`) match again, as on main.\n- Context args: `ctx1`/`ctxTimeout` and `context.WithValue(..)` are skipped again, as on main.\n- Go-aware lexing: every comment is dropped (trailing ones no longer join an argument or field)\n  while `\"/*\"`/`\"//\"` in strings survive; calls/literals inside a string are not code.\n- Pre-filter keys on `Topic`, so `Topic : \"x\"` reaches the extractor.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(events): Go stitch keeps amqp091 bool-expression flags, masks shared scans, skips sliced lists\n\n- A 5-arg Publish/PublishWithContext is amqp091 unless slots 3-5 hold a string or a JetStream\n  option (`nats.`/`jetstream.` call, a spread): `!mandatory` flags read the routing key again,\n  not the exchange.\n- On Go, a shared-pattern match (`.publish(`, `.subscribe(`, ...) that starts inside a string\n  literal is not code: `/* bus.publish(\"x\") */` in a raw string mints nothing.\n- A `[]string{...}` list counts only when it is the whole argument/field: `[]string{..}[1:]`\n  yields no topics instead of all of them.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:42:57+02:00",
          "tree_id": "0f44d83e1e0d62365e3898418a5f76e07514c40c",
          "url": "https://github.com/FalkorDB/Auryn/commit/e3addf0b5f39e6b95585307bd73ff006f794e1d6"
        },
        "date": 1797263172167,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2381583010,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3792209,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.6905,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339151730,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.385,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6744402388,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24656514,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.8752,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526247765,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4203957,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.605,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1845663936,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3438721,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2479,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 796501948,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223685,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1285,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990209847,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2334,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "07879f799b5b3af68d43b5699ae533fd1671d719",
          "message": "fix(hooks): keep the resync hooks working when the interpreter that wrote them goes away (#874)\n\n* fix(hooks): keep the resync hooks working when the interpreter that wrote them goes away\n\nThe git resync hooks ran `<sys.executable> -m auryn sync <repo>` with output to /dev/null. Under\nthe Claude Code plugin's `uvx` launcher that interpreter lives in the uv cache: a new pin left the\nhooks running the old version, and `uv cache clean` made every hook fail without a trace. A\ndeleted venv or a removed `uv tool` did the same.\n\n- The block falls back to the `auryn` on PATH once the recorded interpreter is gone.\n- A failed run is appended to `~/.auryn/run/resync.log` with its output (a successful run adds\n  nothing); the block's stdio is detached so nothing reading git's output waits for the sync.\n- `auryn mcp` re-points the hooks of every commit-triggered registered repo at its own\n  interpreter on start (`lifecycle.refresh_resync_hooks`, off the startup path). Only hooks that\n  already carry the block are touched; a shared worktree hooks directory is refreshed once.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(hooks): PR #874 review — Windows test skip, newline-safe log comment, one-step hook writes\n\n- The commit-driven tests skip native Windows like test_hook_fires_on_commit; the worktree test\n  compares the shell-quoted path the block holds.\n- The block's comment names the resync log only when its path is printable: a newline in\n  AURYN_HOME ended the comment and ran the rest of the path as a hook line.\n- install writes each hook through a temp file renamed over it, mode kept, so two `auryn mcp`\n  refreshing at once can't read a half-written hook and drop the user's lines. A symlinked or\n  read-only hook is still written in place.\n- refresh's docstring says what it does: it re-points stale blocks; it doesn't restore a lost one.\n- Test git calls drop inherited GIT_* variables.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): resync hooks survive a missing interpreter (#874)\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(hooks): set a new hook's mode before it appears; write in place when the hooks dir is read-only\n\nReview follow-ups on #874 (CodeRabbit):\n- A new hook is published already 0755 (the temp file's mode is set before the\n  rename), so a concurrent install can no longer copy a half-made 0600 mode\n  and leave post-commit disabled.\n- A writable hook in a hooks directory we may not write is rewritten in place,\n  as before the one-step write: mkstemp beside it would raise and fail the\n  ingest after registration.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(hooks): refresh rewrites a hook with a second Auryn block; spares a sibling's shared hooks\n\n- hooks.refresh counted a hook as up to date when the current block was\n  anywhere in it, so a hook also holding an older or duplicate block kept\n  both and each commit ran two resyncs. Up to date now means exactly one\n  begin marker and that block is current (_is_current).\n- A worktree whose hooks moved to its own core.hooksPath (.husky) with a\n  stale block made refresh -> install -> uninstall sweep the common\n  .git/hooks a registered sibling still runs. install/refresh take #826's\n  keep set, now factored out of unwire_commit_hooks as\n  lifecycle.sibling_hooks_dirs and passed by refresh_resync_hooks and\n  wire_trigger (only when the hooks dir isn't the repo's own).\n\nRegression tests for both in tests/core/test_hooks_interpreter.py.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T17:49:49+02:00",
          "tree_id": "a5556370adeca42edf779e912b81b05a1cb8ec9d",
          "url": "https://github.com/FalkorDB/Auryn/commit/07879f799b5b3af68d43b5699ae533fd1671d719"
        },
        "date": 1797263682002,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2380844411,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3791634,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7632,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339212246,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3693,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6740161320,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24656039,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0212,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526481822,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4204549,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6001,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844304738,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3446196,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3161,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 796282914,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223447,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.135,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990398536,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2488,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "0c8eb29683f211507393d30abadf7f2512abdc45",
          "message": "fix(typescript): `super(...)` and `super.m()` calls reach the base class (#1000)\n\n* fix(typescript): `extends X` / `implements X` follow the file's import when several modules declare X\n\nHeritage edges looked the base name up project-wide and dropped it when the name was not unique.\nCommon base names are rarely unique in a large project (VS Code declares several `Disposable`\nclasses), so most classes got no EXTENDS edge. A base or interface name is now resolved the way the\nfile sees it: a type of that name declared in the same file, else the one the file imports under that\nname, else the project's only type of that name (as before).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): `super(...)` and `super.m()` calls reach the base class\n\nThe parser ignored `super` callees, so every subclass constructor lost its call to the base\nconstructor, and `super.m()` was never linked to the base method. scip-typescript records no\noccurrence for a `super(...)` call either, so the deep pass could not fill the gap. The parser now\nrecords `super(...)` as a call of `constructor` and `super.m()` as `m`, both with receiver \"super\",\nand resolution maps that receiver to the base class found through the file's import. A class\nwithout an explicit base constructor gets no guessed edge. Parse cache v8.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): entry for this fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): entry for this fix\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): heritage resolves renamed imports by exported name; no edge for qualified bases\n\n- RawImport gains `renamed` (local -> exported name); `{ Real as Base }` probes the module for `Real`\n  and falls back to the project's unique `Real`, never an unrelated `Base` (Copilot, CodeRabbit, review).\n- `implements` probes Interface first, `extends` Class first, so a merged class+interface declaration\n  keeps its IMPLEMENTS edge (Copilot).\n- simple_type_name returns None for a qualified (`mod.Base`, `Outer.Nested`) or call (`Mixin(B)`) base:\n  it used to return the qualifier, which the same-file lookup now linked as a false EXTENDS (CodeRabbit).\n- Parse cache v8.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): an unresolved or nested `super` call gets no edge\n\n- `super.m()` with no `m` on the direct base fell through to the unique-name fallback and could link an\n  unrelated `m` (Copilot, CodeRabbit, review); every unresolved `super` call now returns no edge.\n- A `super` inside a class / object method nested in a method body was attributed to the outer method and\n  resolved against the OUTER class's base (CodeRabbit, review); the parser now skips it.\n- test_deep_pass_keeps_the_super_edge makes the coverage guard live for the caller, so it tests the name\n  rule rather than passing because the caller was uncovered (CodeRabbit).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(deep): a hidden `_deep_blind` edge flag keeps a call the deep indexer can't see\n\nReplaces the TypeScript-only `receiver: \"super\"` marker from the merge. The deep overlay retires a\ncaller's fast name-CALLS by target name, so a `super(...)` edge (scip-typescript records no occurrence\nfor it) was dropped with nothing in its place whenever the same constructor made a `new X()` call SCIP\nidentified as a `constructor` call (#995).\n\n- core.deep_sync: `DEEP_BLIND_PROP = \"_deep_blind\"`; `should_drop_name_edge` never drops a flagged edge,\n  for every language's deep pass. Hidden like all resync bookkeeping, so the existing `_`-key stripping\n  keeps it out of returned entities and the advertised schema.\n- TypeScript fast pass: a constructor-call edge reached only by `super(...)` gets `_deep_blind: True`; one\n  a `new X()` also reaches gets None (so a resync clears a stale flag, as with `lines`); `super.m()` gets no\n  key (scip-typescript records it, so the deep edge replaces it). Full and incremental both emit through\n  `_emit_calls`, so they write it the same way.\n- Tests: the core rule (test_deep_sync), the flag per call kind (test_ts_resolution), and the overlay keeping\n  the `super(...)` edge on the fixture (test_ts_deep).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): `super.m()` takes the base method of the caller's static or instance kind\n\n`methods_of_class` was keyed by name only, so a class's `static m` and instance `m` collapsed to the last\none, and `super.m()` in a static method could reach the base's instance `m` (or the reverse). It is now\nkeyed by (name, is_static) and read through `_method_of`: `super.m()` takes only the base method of the\ncaller's kind (no edge if there is none of that kind); `super(...)`, `new X()` and a class component's\n`render` take the instance method; a typed receiver prefers the instance method, else the static one.\n\nThe incremental seed reads `is_static` back with each class method, so both paths key the same way. A\nstatic + instance pair with the same parameters shares one id (one node, the last declaration's\n`is_static`), so the full path keys that node by its last kind too, as the graph shows it.\n\nTests: test_super_method_takes_the_callers_static_or_instance_kind (fails before the fix) and the\nincremental==full case super_static_instance_body_edit.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* docs(changelog): super.m() follows the caller's static or instance kind\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): `this.m()` takes the method of the caller's static or instance kind\n\nIn a `static` method `this` is the constructor, so `this.m()` is a static `m`; in an instance method an\ninstance `m`. The lookup took whichever same-named method was declared last (or a unique-name guess). It\nnow looks in the caller's own class, then its direct base, for a method of the caller's kind only, with no\nedge when there is none -- the same rule as `super.m()`. Methods carry their own Class id (`_Callable.class_id`)\nso the lookup doesn't go through an ambiguous class name.\n\nTests: test_this_method_takes_the_callers_static_or_instance_kind (fails before the fix); the incremental==full\ncase super_static_instance_body_edit now also covers `this.m()` against a seeded base.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(typescript): `this.m()` keeps the name fallback; the kind only discards a wrong-kind candidate\n\nStopping `this.m()` at the direct base dropped the edge to a method inherited from a grandparent, which the\nname fallback on main finds. Now the caller's own class, then its direct base, decides only when it has an\n`m` at all (the caller's kind -> that edge; only the other kind -> no edge). With no `m` in either, the\nusual lookup runs as on main, and only a unique-name candidate of the wrong kind (static vs instance) is\ndiscarded. The kind of a candidate is read from `methods_of_class`, which the incremental seed rebuilds\nfrom the graph, so incremental == full.\n\nTests: test_this_method_inherited_from_a_grandparent_keeps_its_edge (fails on the previous commit; the\nright-kind edges match main); the incremental==full case super_static_instance_body_edit adds a\ngrandparent's `this.gm()` / wrong-kind `this.gs()`.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-14T18:16:42+02:00",
          "tree_id": "787d891e68dc4c094713994524f6474cf1f81e4e",
          "url": "https://github.com/FalkorDB/Auryn/commit/0c8eb29683f211507393d30abadf7f2512abdc45"
        },
        "date": 1797265278025,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2385761204,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3793349,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.799,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339135400,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3789,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6749297766,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24713223,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0588,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 526513508,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4203397,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6061,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844855072,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3437070,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3532,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797209525,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223854,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1371,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990399148,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2591,
            "unit": "s"
          }
        ]
      },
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
          "id": "5a1970dee625584792b4caf577dc5c24ff01722f",
          "message": "fix(core): complete result sets for impact and run_cypher; page instead of truncating (#1015)\n\n* fix(core): complete result sets for impact and run_cypher; page instead of truncating\n\nimpact_of_diff walked the closure with a capped variable-length query and computed its\nsummaries (total, endpoints, tests, cross-service consumers) over the first 500 affected nodes\nonly, so a large blast radius under-reported exactly what --fail-on gates on. It now walks the\nwhole closure breadth-first, one hop per query (no path enumeration, no cap), summarises all of\nit, and pages only the affected list: limit/offset (0 = all), ordered by hop then id, with\nnext_offset. run_cypher (MCP, viewer) takes limit/offset as well; it was fixed at 1,000 rows.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(core): impact walks nodes not ids; one paging envelope; refuse negative bounds\n\n- The breadth-first closure follows (id, label) pairs: a node that only shares a\n  frontier node's id is no longer a step on the path, so its dependents (e.g. a\n  false cross-service consumer) stay out of the blast radius (CodeRabbit).\n- The fan test connected `g` to a second, duplicate `p/f9`; it now MATCHes the\n  real one, so it tests a genuine two-hop dependency (CodeRabbit).\n- `truncated` means \"this page is not the whole result\" on a later page too.\n- The no-symbol report and the MCP empty-diff answer carry offset/next_offset/\n  truncated like every other answer (Copilot, CodeRabbit).\n- Negative limit/offset raise ValueError before any query (shared\n  graph_queries.check_page/page_bounds), so next_offset can't loop (Copilot,\n  CodeRabbit).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(impact, run_cypher): page edges with their rows, never cut silently at RESULTSET_SIZE, validate bounds first\n\n- run_cypher: a page returns only the edges its rows hold, plus their endpoint nodes, so it is bounded\n  and self-contained; edge_count still counts the whole result.\n- run_read_query and impact_of_diff lift the server's RESULTSET_SIZE cap (new graph_client.read_cap,\n  built on lift_resultset_cap). A connection that can't lift it reads the configured cap and reports\n  `truncated` + `server_capped` (and an \"incomplete\" flag in impact) when a read reaches it.\n- impact_of_diff MCP tool validates limit/offset before the empty-diff early return.\n- check_page and the viewer /query route reject booleans (and non-ints) as limit/offset.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(impact, run_cypher): page by result rows, repeat edges per page, watch every read for the server cap\n\n- run_cypher: next_offset counts result rows only (never nodes/endpoints), so there is no empty\n  trailing page; a page's nodes are its rows' nodes plus its edges' endpoints.\n- An edge repeated across rows is on every page holding one of those rows (deduped within a page;\n  edge_count stays global).\n- The endpoint lookups count toward capped-read detection.\n- impact_of_diff installs the cap lift/monitor before _projects/_map_diff, so the diff-mapping reads\n  are covered, and the empty-mapping early return reports a cap hit too.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(impact): --fail-on refuses to pass a server-capped (incomplete) blast radius\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T18:22:38+02:00",
          "tree_id": "e2cf833b3e0ecac301b6a1d38de9fbfaad82fbda",
          "url": "https://github.com/FalkorDB/Auryn/commit/5a1970dee625584792b4caf577dc5c24ff01722f"
        },
        "date": 1797265516843,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2387053990,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3816697,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7788,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339254462,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3783,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6751779813,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24762122,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0703,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530730475,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4211655,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6066,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844044823,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3434743,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3521,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797187379,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223401,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1358,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990710617,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.253,
            "unit": "s"
          }
        ]
      },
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
          "id": "a2a7a3bf70430d50e82981ff88f0c7c1dfe9ea9f",
          "message": "Point the plugin and Auryn's test-impact workflow at Auryn 1.2.0 (#1047)\n\n* Point the plugin and Auryn's test-impact workflow at Auryn 1.2.0\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* claude-plugin: copy the v1.2.0 skill\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T18:56:53+02:00",
          "tree_id": "e26ac8cdcc9de9c1fba4e7c4e09bef6e72eb8f77",
          "url": "https://github.com/FalkorDB/Auryn/commit/a2a7a3bf70430d50e82981ff88f0c7c1dfe9ea9f"
        },
        "date": 1797267517404,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2386792560,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3877884,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.0782,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339258094,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.2371,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6752488766,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24681433,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.13,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530674512,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4213398,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.3652,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1843356904,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3436993,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.8479,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797187379,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223025,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.0852,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990711727,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1568,
            "unit": "s"
          }
        ]
      },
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
          "id": "2a92b509ea0be0783743d92367d77dc9bc5b0080",
          "message": "fix(test-impact): coverage collect no longer hangs in CI (#1048)\n\n* fix(test-impact): coverage collect no longer hangs in CI\n\nThe project's tests ran with the job's own Auryn settings. Under the\naction's pinned graph (AURYN_GRAPH) the sync lock, named after the graph,\nwas one lock for every directory, and Auryn's own\ntest_another_repo_is_not_held_up waited for ever on itself.\n\n- the collector runs the tests without AURYN_* (tests.toml env may set them)\n- the sync lock is keyed by directory (project.directory_key), never by graph\n- _sh reads output from files, not pipes, and runs each command in its own\n  process group, killed when the command ends or times out: a server or pool\n  a test leaves running no longer holds the run up\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): review: keep the per-graph lock; stop commands on Ctrl-C\n\n- revert the directory-keyed sync lock: under a pinned graph every directory\n  writes one graph, and its syncs must take turns (the hang was the leaked\n  environment, now fixed in the collector); the lock test clears AURYN_GRAPH\n- Ctrl-C stops every command still running, in worker threads too, and\n  refuses queued work (their process groups no longer get the terminal's)\n- native Windows kills the command's tree (taskkill /T) on timeout/interrupt\n- tests treat a killed-but-unreaped zombie as stopped\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): review: close Ctrl-C race windows; restore CHANGELOG entries\n\n- the SIGINT handler's lock is reentrant (it may run on the thread holding it)\n- a command is ours to stop from right after Popen; one started while the\n  handler ran is killed at once\n- a runner's own AURYN_PROGRESS_EVERY (tests.toml env) is kept\n- CHANGELOG: the previous edit dropped other Unreleased/Fixed entries; restored\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): review: kill a finished command's group before unregistering it\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T20:48:47+02:00",
          "tree_id": "5e77b60e12ace8bfdce4e2827a6caaefd9e7e861",
          "url": "https://github.com/FalkorDB/Auryn/commit/2a92b509ea0be0783743d92367d77dc9bc5b0080"
        },
        "date": 1797274260742,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2386785446,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3830460,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3414,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339378956,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3048,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6750518922,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24722096,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.9367,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530625642,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4211735,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4733,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1843758521,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435408,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0132,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797425214,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223203,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1093,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990712926,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.202,
            "unit": "s"
          }
        ]
      },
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
          "id": "d5657fccc89762e4a43e71e463acb07762df051d",
          "message": "Point the plugin and Auryn's test-impact workflow at Auryn 1.2.1 (#1049)\n\n1.2.1 fixes the coverage collection hang (#1048). The workflow job gets a\n60-minute timeout: a full collection takes ~5 min and the tests ~5.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T21:08:42+02:00",
          "tree_id": "6bdf62dfc138880f978f5dc796b827430e61d67e",
          "url": "https://github.com/FalkorDB/Auryn/commit/d5657fccc89762e4a43e71e463acb07762df051d"
        },
        "date": 1797275477559,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2388246640,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3792517,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.8586,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339437927,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4112,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6750275503,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24679529,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.3224,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530667358,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4211997,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6559,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1845715633,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435523,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.4033,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797187379,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223624,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1404,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990711117,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2687,
            "unit": "s"
          }
        ]
      },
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
          "id": "8b7def2dd778d9e9babc5fc850540988db2ae732",
          "message": "ci(test-impact): use auryn-test-impact v1.0.2 (#1051)\n\nv1.0.2 installs at least Auryn 1.2.1 by default and runs auryn install with\n--no-agents, so the runner's agent configs are left alone.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-14T21:29:01+02:00",
          "tree_id": "1e933fde71b00e019c6b643d4d7ad09db3c07a6f",
          "url": "https://github.com/FalkorDB/Auryn/commit/8b7def2dd778d9e9babc5fc850540988db2ae732"
        },
        "date": 1797276701575,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2385214461,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3810415,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7632,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339235249,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3707,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6751921962,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24723507,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9991,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530654314,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4213082,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5962,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844246661,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435353,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3181,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797425288,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223733,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1372,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990712311,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2485,
            "unit": "s"
          }
        ]
      },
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
          "id": "f12e34b8829f51db3dc85e8e9de41ec9906e2056",
          "message": "ci: pull requests run only the tests Auryn selects; main runs the full suite (#1053)\n\n* ci: pull requests run only the tests Auryn selects; main runs the full suite\n\nThe full suite (test), integration and windows jobs now run on pushes to\nmain, on dispatch and in release.yml's gate, not on pull requests. A PR's\ntests come from test-impact.yml, which runs every test when Auryn can't\ndecide.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci: test-impact is the PR's required test check\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* ci: say which tests the PR fallback leaves to main\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-15T08:59:15+02:00",
          "tree_id": "7e5e512c0ed7d4096427ffebe6cb2f174777d30f",
          "url": "https://github.com/FalkorDB/Auryn/commit/f12e34b8829f51db3dc85e8e9de41ec9906e2056"
        },
        "date": 1797318088785,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2385640624,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3802266,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.4304,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339292759,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3377,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6753387965,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24682486,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.978,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530637773,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4212206,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.5002,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844729453,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435490,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.0207,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797425214,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223260,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1011,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990701948,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2143,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "167665311+SHANNWD@users.noreply.github.com",
            "name": "SHANN",
            "username": "SHANNWD"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "b8d657e5566f318bab57989f53b473c560ee05dd",
          "message": "fix(go): retain call-site lines for same-file init declarations (#1052)",
          "timestamp": "2026-12-15T09:08:38+02:00",
          "tree_id": "5601bbf178966c8877b07831b9072ac71c7a403d",
          "url": "https://github.com/FalkorDB/Auryn/commit/b8d657e5566f318bab57989f53b473c560ee05dd"
        },
        "date": 1797318668618,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2387775307,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3792888,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7831,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339262478,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3771,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6753364322,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24720689,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0387,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530695443,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4212669,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6096,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1845861407,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435927,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.341,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797468670,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223151,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.137,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990712309,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2512,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "gkorland@gmail.com",
            "name": "Guy Korland",
            "username": "gkorland"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "0914c107ae1fda0a7cfaafb88473916c24fe8613",
          "message": "docs(brand): name Auryn in user-facing surfaces and standardize on \"codegraph\" (#1041)\n\n* docs(brand): name Auryn in user-facing surfaces and standardize on \"codegraph\"\n\n- Viewer title and header: \"Code Graph\" -> \"Auryn\"\n- Claude plugin and marketplace descriptions lead with Auryn\n- falkordb-auryn PyPI description uses the README tagline\n- MCP server instructions identify the Auryn codegraph\n- User-facing docs use \"codegraph\" (one word), matching README/website\n\nCo-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>\n\n* fix(brand): keep plugin skill pinned to release; add changelog entry\n\nThe claude-plugin skill must be a byte copy of the pinned release skill, so the\nwording change moves to the source skill (ships with the next release).\n\nCo-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>\n\n---------\n\nCo-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-15T09:18:26+02:00",
          "tree_id": "e63ac73405ecb3ccafc4ee557043426c052f78f4",
          "url": "https://github.com/FalkorDB/Auryn/commit/0914c107ae1fda0a7cfaafb88473916c24fe8613"
        },
        "date": 1797319238486,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2386576753,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3793475,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.3299,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339254361,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.299,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6753690901,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24723276,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 3.8267,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530699437,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4211752,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.4686,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1845775778,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3435020,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 0.9866,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797394577,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223665,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.099,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990701948,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.1987,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "e01e4ce84734cd16390d2df9a9165b91d083a4cc",
          "message": "fix(embeddings): the hook embeds with the configured model; a fastembed model's size is looked up (#1044)\n\n* fix(embeddings): hook embeds with the configured model; fastembed size is looked up\n\n- hooks/postuse_enrich.py: with AURYN_HOOK_VECTOR=1, the related-search embedder was built with\n  get_embedder() and so always used the default model, even when AURYN_EMBED_MODEL picked another\n  one for indexing. It now calls get_embedder(configured_model()), as ingest, `auryn embed`, the\n  viewer and (PR #883) search_code do.\n- core/embeddings/embedder.py: FastEmbedEmbedder gave any model outside its 6-model table 768\n  dimensions, so e.g. BAAI/bge-large-en-v1.5 (1024) built an index none of its vectors fit. The\n  size now comes from known_dim (fastembed's registry) on first use; construction stays I/O-free.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): look up a model's size case-insensitively, as fastembed does\n\nAddress review: the static table and the registry lookup both match model\nnames case-insensitively; hook docstring says what configured_model can\npromise; single import style for the embedder module in the tests.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-15T09:18:30+02:00",
          "tree_id": "522cf4c5bd208556f9dbfdb33e6ca252faf7e100",
          "url": "https://github.com/FalkorDB/Auryn/commit/e01e4ce84734cd16390d2df9a9165b91d083a4cc"
        },
        "date": 1797319408833,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2388102030,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3812674,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7443,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 36,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7473,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1069,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 109,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339250757,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3106916,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.422,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6752254751,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24720953,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0012,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 198,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49298,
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
            "value": 530709002,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4212486,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6261,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844044779,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3437234,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2801,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797441458,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223681,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1335,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 990700749,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.246,
            "unit": "s"
          }
        ]
      },
      {
        "commit": {
          "author": {
            "email": "galshubeli93@gmail.com",
            "name": "Gal Shubeli",
            "username": "galshubeli"
          },
          "committer": {
            "email": "noreply@github.com",
            "name": "GitHub",
            "username": "web-flow"
          },
          "distinct": true,
          "id": "1e6d3ba48238e1a313ba732868f13b75d3997483",
          "message": "feat(embeddings): bring your own embedding API (auryn embedder set) (#1045)\n\n* fix(search): `search_code` embeds the query with the configured model (AURYN_EMBED_MODEL)\n\nThe MCP server built its query embedder with get_embedder() and no model id, so search_code\nalways embedded the query with the default model, while ingest, `auryn embed` and the viewer\nuse configured_model(). On a graph embedded with another model the query vector had another\ndimension: semantic search found nothing and hybrid fell back to full-text only.\n\n_cached_embedder() now calls get_embedder(configured_model()).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(search): qualify the query-embedder docstring; CHANGELOG entry\n\nThe docstring now says the query vector matches the stored ones only when the\nserver runs with the AURYN_EMBED_MODEL the graph was embedded under (Copilot\nreview). Adds the missing CHANGELOG entry.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): hook embeds with the configured model; fastembed size is looked up\n\n- hooks/postuse_enrich.py: with AURYN_HOOK_VECTOR=1, the related-search embedder was built with\n  get_embedder() and so always used the default model, even when AURYN_EMBED_MODEL picked another\n  one for indexing. It now calls get_embedder(configured_model()), as ingest, `auryn embed`, the\n  viewer and (PR #883) search_code do.\n- core/embeddings/embedder.py: FastEmbedEmbedder gave any model outside its 6-model table 768\n  dimensions, so e.g. BAAI/bge-large-en-v1.5 (1024) built an index none of its vectors fit. The\n  size now comes from known_dim (fastembed's registry) on first use; construction stays I/O-free.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* feat(embeddings): bring your own embedding API\n\nSemantic search can use the user's own embedding API instead of the built-in local model: any\nserver that answers `POST <url>/embeddings` with `{\"model\", \"input\"}` (OpenAI, Ollama, vLLM,\nLM Studio, Hugging Face TEI, a LiteLLM proxy). Auryn ships no provider-specific code.\n\n- `auryn embedder set --url --model [--api-key-env --query-prefix --document-prefix]` makes one\n  test call (nothing is saved if it fails), reads the vector size from it, asks before code leaves\n  the machine, and saves an `[embeddings]` section in ~/.auryn/config.toml. Only the NAME of the\n  key's variable is stored. `auryn embedder show` / `reset` complete the set.\n- core/embeddings/http.py: HttpEmbedder (stdlib urllib). Failures are EmbeddingAPIError with a\n  kind: rate limits, 5xx and network errors are retried with backoff (Retry-After honoured); a\n  rejected key, quota, a missing key variable or a non-API answer stop at once; a \"too long\" text\n  is found in its batch and cut.\n- get_embedder() resolves: explicit model > AURYN_EMBED_MODEL > the config API > built-in, so the\n  CLI, ingest, the embed daemon, search_code and the hook agree. embedder_identity() lets the MCP\n  server and the daemon pick up `auryn embedder set` without a restart.\n- Each graph records the model that made its vectors (`_embed_model` on its :Project nodes).\n  embed_graph refuses to mix two models in one graph (EmbedModelMismatch); a graph embedded\n  before the record is checked by its vector index's size, and against an API embedder at all.\n- search_code names a model mismatch instead of returning nothing, and says why when the vector\n  half of a hybrid search is skipped (keyword matches only). The hook goes lexical-only on a\n  mismatch and gives an API query 3 s. The daemon drops requests a retry can't fix.\n- `auryn embedder set` / `reset` list graphs embedded with another model and offer to re-embed;\n  `auryn list` shows each graph's model.\n- docs/cli.md, README privacy note, CHANGELOG.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* test(embeddings): drop the size test the fix branch already has\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): look up a model's size case-insensitively, as fastembed does\n\nAddress review: the static table and the registry lookup both match model\nnames case-insensitively; hook docstring says what configured_model can\npromise; single import style for the embedder module in the tests.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): harden the BYO embedding API per review\n\n- Never follow redirects: urllib copied the Bearer header to any host a\n  3xx pointed at. A redirect is now a typed bad_response naming the target.\n- Validate the URL (http(s) + host + valid port): a malformed config falls\n  back to the built-in model, `embedder set` refuses it up front, and a\n  bad URL reaching the client is an EmbeddingAPIError, not a ValueError.\n- The graph's model identity now covers the URL path and the document\n  prefix (hashed), drops user:password@, and keeps base and /embeddings\n  URLs equal -- two vector spaces behind one host no longer pass the guard.\n- Stamp the model BEFORE the first vector write, so a run that fails part\n  way can only be finished with the same model.\n- Check compatibility on no-op runs too, so `auryn embed` under another\n  model reports the mismatch instead of a clean no-op.\n- A failed reembed_all restores the keyword-index label on every content\n  node, so keyword search survives an API failing mid-rebuild.\n- recorded_embed_models/vector_index_dim treat only \"empty key\" as no data;\n  other ResponseErrors (server timeouts) propagate instead of passing the\n  model check.\n- `embedder set` with AURYN_EMBED_MODEL set saves the API but offers no\n  re-embed (the override would keep searching with the local model);\n  `reset` says when the override is what it switches to.\n- Parse HTTP-date Retry-After; never retry before the requested time\n  (a wait over 60 s stops the run for the daemon to retry later).\n- Catch http.client.HTTPException (truncated answers) as unreachable.\n- Require response indices to be a unique 0..n-1 mapping when present.\n- Docs: unrecorded-graph caveat, override semantics, hybrid-only keyword\n  fallback, dropped requests need `auryn embed` after the fix.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): review round 2 -- redaction, URL building, lexical recovery\n\n- Append /embeddings to the URL path and keep its query string\n  (`.../v1?api-version=2` no longer becomes `...?api-version=2/embeddings`).\n- Error messages show the URL via redact_url (no user:pass@, query values\n  masked) and replace a key the provider echoes back with ***.\n- Reject a URL holding user:password@ (urllib can't send it, and it puts a\n  secret in config.toml) and an empty --model / --url at `embedder set`.\n- `embedder set` warns (does not refuse) when a key would go to a\n  non-local http:// URL in clear text.\n- HTTP 413 counts as \"too long\" from its status alone, so the batch splits.\n- reembed_all: the drop/clear is inside the recovery scope, and the\n  keyword-index label is restored after a successful rebuild too (name-only\n  nodes such as CI workflow Files lost it).\n- search_code and the PostToolUse hook fail closed when the model check\n  itself errors: keyword results only, and the hook re-checks next call.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): ask before the test call; refuse a key in the URL's query\n\nembedder set now shows the remote-API confirmation and the plain-http key\nwarning before its test call, which already sends a code sample and the key.\nA URL whose query names a credential (api-key=, access_token=, sig=, ...) is\nrefused: config.toml would keep it verbatim; --api-key-env is the way.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): local endpoints bypass proxies; match credential names by word; refuse URL fragments\n\n- A local endpoint is called without an environment proxy, so code the user\n  was told stays local never leaves through one.\n- Credential query names match on whole words (author=, design= pass).\n- A #fragment is refused: never sent, and a pasted token would be saved.\n- reset without an API names the AURYN_EMBED_MODEL override.\n- Deferred re-embed hints say to reuse the connection options.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(embeddings): every loopback address is local; camelCase credential names are refused\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\nCo-authored-by: Roi Lipman <roilipman@gmail.com>",
          "timestamp": "2026-12-15T10:30:32+02:00",
          "tree_id": "374865cc371ffc096d7ffdd77947b3c4505254fd",
          "url": "https://github.com/FalkorDB/Auryn/commit/1e6d3ba48238e1a313ba732868f13b75d3997483"
        },
        "date": 1797323593832,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2387779860,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3839541,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7764,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 38,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7507,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1075,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 110,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 339959106,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3107180,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3825,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6749105020,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24725573,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0508,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 210,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49562,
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
            "value": 537687575,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4216145,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6235,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1844985265,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3445890,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3272,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797065446,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 223901,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1371,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 997521249,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2491,
            "unit": "s"
          }
        ]
      },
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
          "id": "2ccd9e81ee42276d4dadf9cdf537335d2a94e466",
          "message": "fix(test-impact): a Python signature that runs at import is not the function's code (#1054)\n\n* fix(test-impact): a Python signature that runs at import is not the function's code\n\nPython evaluates decorators and default values where a function is\ndefined, so coverage shows a multi-line signature as run at import.\nread_pytest_json credited those lines to the function, flagging it as\ncode every test depends on: any change to it ran the whole suite. A\nfunction's header now counts as its module's code, as its def line did.\n\nGraphRAG-SDK replay (23 merged PRs): whole-suite runs 13 -> 3, test\ntime saved 43% -> 70%.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): a whole-suite run recomputes what runs at import\n\nThe import-time flags (_order_dependent from coverage's empty context)\nwere only ever added. A graph recorded before the signature fix kept\nflagging every function with a multi-line signature: #1054's own\ntest-impact run selected the whole suite because main's graph flags\nread_pytest_json. A complete collect now drops the flags it no longer\nsees; flags from two runs in different orders (--order-check) are\nmarked _order_check and stay, across resyncs too.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): run_all names each file once\n\nA file with several changed functions that run at import was listed once\nper function.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): clear only the import-time flags a run set; keep nested headers\n\nReview: a flag an older version wrote doesn't record whether an order\ncheck or import-time coverage set it, so a complete run now clears only\nthe flags it marks itself (_import_time); unmarked ones stay. Restore\nwrites a flag and its origin in one statement, and the removal checks\n_order_check in the same statement. A function defined inside another\nruns its header when that one runs, so only module- and class-level\nheaders are left out of import-time coverage.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(test-impact): headers of defs under match and try* blocks count too\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-15T11:23:16+02:00",
          "tree_id": "521dc1184ea08f67a4dff949ba9cdd46c8890a26",
          "url": "https://github.com/FalkorDB/Auryn/commit/2ccd9e81ee42276d4dadf9cdf537335d2a94e466"
        },
        "date": 1797326744960,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2387880436,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3813010,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.7132,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 38,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7507,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1075,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 110,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 340042436,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3107180,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3897,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6751123877,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24691504,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 4.9424,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 210,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49562,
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
            "value": 537647126,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4211978,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6193,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1845880379,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3437895,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.2894,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797808263,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 224227,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1268,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 997509782,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2567,
            "unit": "s"
          }
        ]
      },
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
          "id": "d711ac4672a5cdf492f897f0fcbc88e315c2bada",
          "message": "Point the plugin and Auryn's test-impact workflow at Auryn 1.3.0 (#1055)\n\nThe plugin's MCP server, README and version move to 1.3.0, and its skill\nis the release's. test-impact uses auryn-test-impact v1.0.3 (new graph\ncache key, so main records a fresh graph without 1.2.1's flags) with\nAuryn 1.3.0.\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-15T12:05:12+02:00",
          "tree_id": "254a8669ec6c73218670be96aa4ae31e319eed1c",
          "url": "https://github.com/FalkorDB/Auryn/commit/d711ac4672a5cdf492f897f0fcbc88e315c2bada"
        },
        "date": 1797329271167,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2387272002,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3871231,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.8078,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 38,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7507,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1075,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 110,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 340046434,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3107180,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.3851,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6753392135,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24689488,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.0897,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 210,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49562,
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
            "value": 537546718,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4210315,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.6277,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1846940945,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3436914,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3266,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 797808349,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 224215,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1369,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 997509203,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2509,
            "unit": "s"
          }
        ]
      },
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
          "id": "06d0d589699793b9b916aa13ad1b6d73bb82b8e1",
          "message": "fix(tia): select from the commit the coverage was recorded at (#1056)\n\n* fix(tia): select from the commit the coverage was recorded at\n\ntests-for diffed the change's base against its head, using whatever\ncoverage the graph held. When that coverage was older than the base (a\npull request pushed while main's last commit was still being recorded,\nor a branch rebased onto newer commits), what changed in between was\ninvisible: a function and its test added there looked untested, and no\ntest ran (FalkorDB/auryn-test-impact#1).\n\nThe graph now remembers the commit its coverage is of (_coverage_sha on\nthe project's Project nodes; syncs leave it, copies carry it):\n- coverage collect stamps HEAD after a whole-suite run on a clean\n  checkout, and forgets it after one on uncommitted changes;\n- a --tests run moves it on only with --since equal to it: those are\n  the tests the changes since that commit need.\n\ntests-for diffs from that commit instead of --base, and runs every test\nwhen the clone lacks it. --json reports diffed_from and run_all_reason;\ngraph info reports coverage_commit.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(tia): advance the coverage commit only on coverage of HEAD\n\nReview follow-ups (CodeRabbit):\n- No stamp when the run's tests weren't all in the graph, or the graph\n  was synced to another commit than HEAD.\n- Untracked files count as uncommitted changes, judged before the run.\n- --since must resolve, and the graph be stamped, before they compare.\n- --staged keeps the index as the new side when tests-for diffs from\n  the coverage's commit (git_diff: base with staged diffs the index\n  against base).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n* fix(tia): no coverage stamp when HEAD moved during the run\n\nHEAD is taken with the clean check, before the run; a different HEAD\nafter it makes the coverage no commit's (CodeRabbit).\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n\n---------\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>",
          "timestamp": "2026-12-15T15:34:59+02:00",
          "tree_id": "7eb0a8740d28d162c135390127dc1a4d7da9611f",
          "url": "https://github.com/FalkorDB/Auryn/commit/06d0d589699793b9b916aa13ad1b6d73bb82b8e1"
        },
        "date": 1797341864212,
        "tool": "customSmallerIsBetter",
        "benches": [
          {
            "name": "Deep pass (SCIP) — DB read queries",
            "value": 166,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — DB records read",
            "value": 16334,
            "unit": "records"
          },
          {
            "name": "Deep pass (SCIP) — DB items written",
            "value": 717,
            "unit": "items"
          },
          {
            "name": "Deep pass (SCIP) — DB write queries",
            "value": 71,
            "unit": "queries"
          },
          {
            "name": "Deep pass (SCIP) — CPU instructions",
            "value": 2388548116,
            "unit": "instr"
          },
          {
            "name": "Deep pass (SCIP) — Python peak memory",
            "value": 3834460,
            "unit": "bytes"
          },
          {
            "name": "Deep pass (SCIP) — Wall time (not gated)",
            "value": 1.8768,
            "unit": "s"
          },
          {
            "name": "Embeddings — DB read queries",
            "value": 38,
            "unit": "queries"
          },
          {
            "name": "Embeddings — DB records read",
            "value": 7507,
            "unit": "records"
          },
          {
            "name": "Embeddings — DB items written",
            "value": 1075,
            "unit": "items"
          },
          {
            "name": "Embeddings — DB write queries",
            "value": 110,
            "unit": "queries"
          },
          {
            "name": "Embeddings — CPU instructions",
            "value": 340040217,
            "unit": "instr"
          },
          {
            "name": "Embeddings — Python peak memory",
            "value": 3107180,
            "unit": "bytes"
          },
          {
            "name": "Embeddings — Wall time (not gated)",
            "value": 0.4187,
            "unit": "s"
          },
          {
            "name": "Cold ingest — DB read queries",
            "value": 286,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — DB records read",
            "value": 24292,
            "unit": "records"
          },
          {
            "name": "Cold ingest — DB items written",
            "value": 51425,
            "unit": "items"
          },
          {
            "name": "Cold ingest — DB write queries",
            "value": 309,
            "unit": "queries"
          },
          {
            "name": "Cold ingest — CPU instructions",
            "value": 6752257425,
            "unit": "instr"
          },
          {
            "name": "Cold ingest — Python peak memory",
            "value": 24693209,
            "unit": "bytes"
          },
          {
            "name": "Cold ingest — Wall time (not gated)",
            "value": 5.2309,
            "unit": "s"
          },
          {
            "name": "Agent queries (MCP) — Answer size",
            "value": 109205,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — DB read queries",
            "value": 210,
            "unit": "queries"
          },
          {
            "name": "Agent queries (MCP) — DB records read",
            "value": 49562,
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
            "value": 537526215,
            "unit": "instr"
          },
          {
            "name": "Agent queries (MCP) — Python peak memory",
            "value": 4210963,
            "unit": "bytes"
          },
          {
            "name": "Agent queries (MCP) — Wall time (not gated)",
            "value": 0.709,
            "unit": "s"
          },
          {
            "name": "One-commit resync — DB read queries",
            "value": 195,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — DB records read",
            "value": 28298,
            "unit": "records"
          },
          {
            "name": "One-commit resync — DB items written",
            "value": 73,
            "unit": "items"
          },
          {
            "name": "One-commit resync — DB write queries",
            "value": 81,
            "unit": "queries"
          },
          {
            "name": "One-commit resync — CPU instructions",
            "value": 1845868966,
            "unit": "instr"
          },
          {
            "name": "One-commit resync — Python peak memory",
            "value": 3464639,
            "unit": "bytes"
          },
          {
            "name": "One-commit resync — Wall time (not gated)",
            "value": 1.3856,
            "unit": "s"
          },
          {
            "name": "No-op resync — DB read queries",
            "value": 31,
            "unit": "queries"
          },
          {
            "name": "No-op resync — DB records read",
            "value": 65,
            "unit": "records"
          },
          {
            "name": "No-op resync — DB items written",
            "value": 0,
            "unit": "items"
          },
          {
            "name": "No-op resync — DB write queries",
            "value": 1,
            "unit": "queries"
          },
          {
            "name": "No-op resync — CPU instructions",
            "value": 798016719,
            "unit": "instr"
          },
          {
            "name": "No-op resync — Python peak memory",
            "value": 224687,
            "unit": "bytes"
          },
          {
            "name": "No-op resync — Wall time (not gated)",
            "value": 0.1393,
            "unit": "s"
          },
          {
            "name": "Hook startup — CPU instructions",
            "value": 997159117,
            "unit": "instr"
          },
          {
            "name": "Hook startup — Wall time (not gated)",
            "value": 0.2828,
            "unit": "s"
          }
        ]
      }
    ]
  }
}