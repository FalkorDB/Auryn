# Changelog

All notable changes to Auryn are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Test impact for .NET: a `dotnet` runner for xUnit v3 suites on Microsoft.Testing.Platform.** Auryn ingested C# but couldn't record which code a .NET test runs, so no .NET repository could use test impact. A `dotnet` runner in `.auryn/tests.toml` names its test projects; `coverage collect` builds them, lists their tests and runs each test class alone, in a process of its own, against assemblies rewritten by a small instrumenter of Auryn's (Mono.Cecil, built once with the project's SDK) so that each method notes that it ran. A startup hook writes the methods when the process exits. A test is a class (`path/BarTest.cs::BarTest`): its coverage holds its fixtures and whatever the process sets up once, so the order of the other classes can't hide a dependency. On one 4,000-test project, recording took 4.7 times as long as the plain run with 2 classes at a time, and an instrumented run in one process 10% longer. For selection:
  - a test method that an abstract base class defines selects every class that extends it;
  - a new or changed test method (`[Fact]`, `[Theory]` and xUnit's own kinds of fact, `[Test]`, `[TestMethod]`) selects its classes, whatever the coverage saw;
  - so does a new constructor, `Dispose` or `InitializeAsync` of a base class;
  - a class some of whose tests didn't run where the recording ran (skipped, or filtered out for another platform) runs on every change.

  The C# ingestor now records each method's lines and file, and each method's attributes (`annotations`), without which coverage couldn't be mapped to C# methods. The JVM's class lookups also accept a type's `DEFINED_IN` edge (Kotlin's only link to its file).
- **Test impact: record a suite in shards and merge them into one graph (#1232).** A suite CI splits across a matrix (pytest markers, files, runners) had to be recorded in one job, which on a large suite takes hours or runs out of memory. Recording each shard into the graph marked every other shard's tests as no longer listed. `coverage ingest --pytest-json` loses what `coverage collect` adds: the import-time pass, fixture users, child processes, skipped and failed tests, and times. Now each shard job runs `coverage collect --save DIR`, which writes its recording to DIR without touching a graph, in standard formats:
  - `coverage.db`: a coverage.py data file with one dynamic context per test, plus the empty context for import-time code;
  - `junit.xml`: each run's outcome and time;
  - `auryn-recording.json`: a small sidecar with what no standard holds, such as the test list, the commit and the selection.

  One job then runs `coverage collect --merge DIR...`. It combines the coverage with coverage.py's own API and writes the graph a single run of every shard's tests writes: the union of the shards' test lists, a test measured if any shard ran it, and a parametrized test's split cases timed by their sum. A shard whose run failed, a folder without a finished recording, and shards of another commit stop the merge. Shards run with `--tests` (and `--since`) update only those tests, as an incremental `coverage collect` does. `coverage collect` without the new options is unchanged. auryn-core now depends on `coverage` (coverage.py).
- **Docs in the graph ([ADR 0009](docs/adr/0009-documentation-layer.md)).** Each
  Markdown file (`.md`, `.markdown`, `.mdx`) is a `Document`, each heading a `Section` (`HAS_SECTION`,
  nested by level) with its text, and a relative link to another doc or heading is `LINKS_TO`. They
  are read with the parser their renderers use, pulldown-cmark (through pyromark), plus MkDocs notes
  and tabs. Built into `auryn-core`; no language package changes.
  - A `docs` enrichment links what a section names to the code (`LINKS_TO` too): a code span
    (`Ledger.post`; `request.form` is `Request.form`), an import in a code example, a path, or a link
    to a source file (`billing.py#L40` names the symbol on that line). Each edge says how the name was
    written (`via`) and how it matched (`resolution`). A name the code does not define keeps a
    `CodeRef` placeholder (`reason: not_found`, a possible stale doc), which links by itself when the
    code appears; a library's name, or one too many symbols share, links to nothing.
  - Two kinds of mention don't link by default (`AURYN_DOC_LINKS=all` links them): a bare name and a
    name several symbols share. Blind judges checked 580 links from
    six repos: links to code files 100 of 100 right, qualified names 96 of 100, a variable's member
    95 of 99, imports in examples 74 of 78, bare names 88 of 100, shared names 26 of 100.
  - An import whose full path names nothing falls back to a symbol inside the module it is imported
    from, never to a same-named one elsewhere (`from typing import get_origin` is not the project's
    own `get_origin`). On six repos not used to build this rule, 121 of 121 import links were right.
  - Translated docs, under a folder or with a file name ending in a non-English locale code
    (`docs/zh-CN/`, `README.ja.md`), are left out. `AURYN_DOC_COPIES=keep` reads them.
  - Incremental: a commit re-reads the docs it changed and the docs that link into them. The stitch
    re-links only the docs the commit reaches (a doc that names a changed file's code, or a name the
    commit added), and writes only the edges and placeholders that changed. A commit that changes no
    doc reads no doc. Walking commits forward, back and repeated gives the same graph as a full ingest.
  - Agents reach the docs with `related` over `LINKS_TO`: the sections that name a symbol (`in`), and
    the code and docs a section points at (`out`).
  - A heading named like a symbol (`## Ledger`, `### Ledger.post`) never hides it: `related`,
    `path_between` and `ask` take the code, and `locate` lists code first. A name only a heading has
    finds its section, and so does the section's own name (`docs/setup.md#install`).

### Fixed
- **Test impact (pytest): a new test beside one with the same decorator selects itself, not its module (#1251).** The #1239 fix decided which tests were new from the lines a line diff reported inserted. When a new test sat directly above, below or between existing tests with the same decorator (or the same body lines), the diff could match the new test's decorator or body to its neighbour's. It then reported an insert that started at the new `def` and ended with the next test's decorator, so the new test counted as a change to the module's import-time code and every test of the module was selected. Seen on a model zoo suite. Now the new definitions are taken out of the new side and what remains is compared with the old side, blank lines aside: a new definition replaces old code when old lines were removed or edited right beside it (a deleted run its neighbours repeat counts wherever it may sit), or when a function other than a test is gone from the module (a helper removed or renamed), however the diff aligned the lines it adds. A changed decorator on an existing test, a module-level statement and a renamed helper or test still select as before.
- **Test impact (pytest): a test the change deletes or renames is no longer selected by its old id (#1242).** `tests-for` could select a test whose function the change deleted or renamed: through the changed test, or because it failed last run. `pytest <ids>` then stopped with `ERROR: not found` (exit 4) and ran none of the other selected tests. Now each selected Python test id in a file the change touched is checked against that file at the head commit: the file is parsed, nothing is run. An id whose file is gone, or whose function or class the module plainly lacks, is left out and reported as a removed test. Where the test isn't defined in the file, the id is kept: a star import, a name bound by assignment, import, a pattern or more than once, an attribute set on a class, a class with a base other than `object` or unittest's own test case, a metaclass or a decorator outside pytest, `globals()`/`setattr`/a module `__getattr__`, or a file that doesn't parse. When the graph isn't synced to the head yet and the file defines a test the graph doesn't know, the file itself is selected, so a renamed test still runs. A synced graph (the GitHub Action's) already knows the new name. A removed parameter case is left out by the runner's list, and the selection plugin deselects by id, so a missing id never reaches pytest.
- **Test impact (pytest): a case skipped after running code no longer costs its test case-level selection (#1238).** Since #1230, a parametrized test with even one case that called `pytest.skip()` after running code (a check in the test body after some setup) was kept whole: no case list, no `_only` on its edges, so any change it covered ran every case. Seen on a model zoo test suite that skips large models after building them: 9 of its 11 per-model tests ran all ~1,280 cases on every model change. Now the skipped case is credited with the lines it ran, like any other case, and the test's other cases keep their own selection. The skipped case is also listed on the test (`_skipped_cases`) and runs on every selection with the reason `skipped when recorded`, until a recording sees it run past its skip. This is the rule a test skipped after running code already follows (`last_skipped`), applied to one case: its skip may depend on the environment (a device, a platform) rather than on code, and what it tests never ran. Without the selection plugin or the runner's list, its test is selected whole for that reason. A case skipped at setup, before any code runs, is unchanged. Sharded recordings (`--save`/`--merge`) and resyncs carry the mark. An existing graph picks this up at its next recording.
- **Plugin discovery reads the installed plugins once per process.** Every ingest and resync asked `importlib.metadata` for the language and hook plugins again, which walks every installed distribution (a path object per metadata file, a parse of each `entry_points.txt`). The entry points are now read once and read again only after an auto-install adds a plugin. A no-op resync allocates about 40% less Python memory. Those reads also churned CPython's table of interned strings, whose one-time 1.9 MB rebuild then landed in whichever benchmark stage crossed the threshold.
- **Test impact (pytest): adding a test to a test module selects the new test, not every test of the module (#1239).** A new test's decorators (`@pytest.mark.parametrize(...)`, `@pytest.mark.slow`) run when the module is imported, so they counted as a change to the module's import-time code and selected all its tests. Seen on timm: 5 of 27 replayed pull requests only added a regression test to the 3,000-line model test module, and each ran its whole model matrix. In a module the recording knows holds tests, a new test (a `test*` function, or a `test*` method of an existing class) or a new plain function at module level now belongs to itself when no existing test can see it. The change must only insert it, not replace old lines (a renamed helper is a change to the old one). Its name must appear nowhere in the old module, and its decorators must be pytest marks only. Its header must not change the module's own state: no call of the module's names (`NAMES.pop()`, a module helper), no builtin handed one (`list(ITER)`), no comprehension over one, no `:=` (a name a `match` pattern binds is the module's too). What its decorators and defaults compute with the code under test (`list_models(...)`) is code it runs, as its body is. The new test is selected, by its id or the runner's list, so a decorator that breaks the module's import fails it. A helper added without a new test counts only if its header evaluates nothing that can fail. Every other case is unchanged and still selects the module's tests:
  - a changed decorator on an existing test, and a module-level statement;
  - a new fixture of any kind: it may stand in for one an existing test reaches through a conftest's or a plugin's fixtures;
  - a new non-test method of an existing class, which may override what its tests run;
  - a hook or xunit setup (`pytest_generate_tests`, `setup_function`, `asyncSetUp`);
  - a decorator that isn't a pytest mark, a new class, and anything in a `conftest.py`.

  A new hook or fixture now also selects the module's tests once the graph is resynced. Before, it selected nothing there.
- **Test impact: a change to a Python script no test runs is flagged, not a reason to run every test (#1240).** A file nothing imports and no test ran had no coverage in the recording, so a change to it fell back to its folder's tests, and at the top of the repository to every test. Seen on timm: 6 of 27 replayed pull requests ran everything because they touched `legacy_train.py` or `inference.py`. coverage.py reports every file of its `source` (`--cov=.`), with no line when nothing ran it. `coverage collect` now keeps, per runner, the files its coverage measured and ran no line of, in the test run or in a child process. They are stored on the project by a recording of the whole suite, and in a saved shard's sidecar, where `--merge` keeps a file only if no shard ran it. A file is only kept from Auryn's own coverage reader reading every context (not from `coverage json`, nor under a `[report] contexts` setting), the list is written last, and any later coverage that runs a file takes it off. A change to a module every runner of the repository left unrun now selects only the tests importing it, the tests whose files name it (a test may read it as data) and the tests running code of a file that names it (a helper reading it for them), and is listed under `uncovered`, as a change to a function no test runs already was. These cases still fall back as before:
  - a file the coverage didn't measure (omitted, outside the runner's folder, in a folder without `__init__.py`);
  - any file, when the repository has a runner whose coverage doesn't report Python files (Go, Jest, cargo, JVM): a test there could start the script unseen;
  - `setup.py`, `noxfile.py`, `conftest.py` and `sitecustomize.py`.

  A script a test runs as a process is measured there (#1218) and selects that test. An existing graph picks this up at its next whole recording.
- **Test impact (pytest): a test that compiles a function with `torch.jit.script` is credited with it (#1234).** TorchScript reads a function's source (a module's `forward`, its submodules', the methods they export, the functions and TorchScript classes they reach) and runs it compiled, so coverage.py saw none of its lines run and a change to it didn't select the test. Seen on timm: a bug planted in a stem block's `forward` failed `test_model_forward_torchscript[...]`, which wasn't selected. While `coverage collect` records a pytest run, the body of every function TorchScript reads is now credited to the test (and the case, and the shared fixture) running then, in the test run, its xdist workers, `--forked` children and the Python processes a test starts. TorchScript compiles each function and each module class once: a later test scripting the same thing is credited with what the first compile read. Nothing is hooked until torch is imported, so a suite without torch records as before; Auryn doesn't depend on torch. Checked against torch 1.13 and 2.5. Numba (nopython) needs another seam: #1235. An existing graph picks this up at its next recording.
- **Test impact (Python): an edit to what a function's header evaluates at import selects what an edit to its module's import-time code selects (#1225).** Python evaluates a function's default values and annotations where the function is defined, at import, so a default changed to `1/0` breaks every test that imports the module, not just the callers. An edit to the `def` line or a multi-line signature counted only as an edit to the function, so it selected only the tests that ran the function, and none when no test did. The header's evaluated code (decorators, default values, annotations) is now compared before and after the change, with comments dropped. When it differs, the edit also counts as one to the module's code outside any function. It then selects every test that runs any of the module's code, and every test when that is unknown, as such an edit already did. Some edits evaluate nothing new and still count only for the function: a literal default such as `2`, `None` or `"x"` (it can't fail or reach other code), a renamed parameter, a bare `def`, the body, the docstring. On a decorated function the whole signature counts, because a decorator may read it. Under `from __future__ import annotations`, an undecorated function's annotations are strings and don't count. Decorators sit above the `def` line, outside the function, and were already handled this way.
- **Test impact (pytest): a test that starts a child process covers the functions the child calls, not every function of the modules it imports (#1223).** Since #1218, what a child ran while importing modules (a spawned child imports the test module and the package again) was credited to the test, and a function whose signature has default values or decorators spread over several lines counted as covered when its module loaded. On sentence-transformers the ten tests that spawn processes covered 600 to 700 functions each, and over 28 replayed pull requests the selected share of test time went from a 4.7% mean (0.75% median) to 21.6% (13.2%). A child now records the code it runs while a module is first imported (and, when spawned, while it prepares to run its target) under a context of its own. Coverage treats it as it treats the test run's import-time code: a function's header is never the function's own code, and what the test run also ran at collection is kept once, as code every test runs. Code from a module only the child imports, and a script's own body, still counts for the test. The tests #1218 fixed are still selected for the code their children run. An existing graph picks this up at its next recording.
- **Test impact (pytest): code a test runs in a child process is credited to the test (#1218).** A `multiprocessing` child (spawn, forkserver or fork: `torch.multiprocessing.spawn`, a `ProcessPoolExecutor`) or a Python started by `subprocess` ran code that wasn't recorded as the test's, so a change there didn't select it. Seen on sentence-transformers: two DDP tests built an evaluator only inside their spawned ranks, so a bug planted in the evaluator failed them but wasn't traced to them. `coverage collect` now measures every Python a test starts, under that test's context (as each phase or shared fixture runs), and combines the children's data into the run's. A test that started a Python process whose coverage didn't come back (killed, started with `-E`, a different coverage.py) is selected on every change, with the reason `starts processes whose coverage wasn't recorded`, until a recording measures it whole. A non-Python child (git, a compiler) doesn't count; a Python it starts in turn is measured. Recording a suite that starts no processes costs the same as before.
- **Test impact (pytest): a selection runs even when a selected module is skipped at import in the job (#1216).** Passing the selected ids to pytest (`pytest <ids>`, `pytest @file`) stopped it with "found no collectors" (exit 4) when two or more ids came from a module that `pytest.importorskip` (or `pytest.skip(allow_module_level=True)`) skips in that job's environment, and the rest of the list never ran; seen on sentence-transformers' minimum-versions job. `tests-for --pytest-plugin DIR` now writes a standalone pytest plugin (`auryn_select.py`, standard library only, for a job without Auryn) beside the selection and its test files: `PYTHONPATH=DIR pytest -p auryn_select` collects only the selected files and deselects every test the selection doesn't list, with `coverage collect --tests`' matching rules (which now use the same plugin). A skipped module is reported as skipped, exit 5 (nothing left to run) becomes 0 when the selection named tests, and a collection error or a failure still fails. The ids never reach a command line (no length limit, and no bracketed path argument, which pytest 9 refuses); `\` separators and a pytest rootdir below the repository are handled. See docs/cli.md#tests-for.
- **Swift: one `actor` no longer stops all Swift code from being read.** An `actor` (or `distributed actor`) raised `KeyError: 'actor'`, so a repository with one got no Swift nodes, or kept its old ones on a resync. An actor is now a `Class` with `is_actor: true`, with its members, conformances, extensions and calls. A kind of type the parser doesn't know is skipped by itself.
- **An embedded FalkorDB server no longer outlives the process that started it (#1206).** falkordb-lite stops its `redis-server` only when its owner exits cleanly, so a crashed or SIGKILLed `auryn serve`, an interrupted test run or a timed-out benchmark left the server running with parent pid 1, and such servers piled up. Every embedded server now starts with a small watchdog process holding a pipe only its owner writes to. When the owner goes away for any reason the watchdog stops the server with `SHUTDOWN SAVE`, so its data is kept, as on a clean exit. A `serve` daemon whose server died now exits and clears its record, so the next command starts a fresh one, instead of lingering. Cold start is unchanged (about 2 ms for the watchdog, in parallel with the server's start).
- **A long-lived process no longer keeps one open pipe per embedded server it ever started (#1212).** The watchdog pipe of each server (#1206) stayed open until the process exited, as falkordb-lite holds every connection until then. Pipes of servers that are gone are now closed at the next start, so open files are bounded by the live servers; a live server's pipe is never closed.
- **Python: functions and classes defined inside a module- or class-level `if`, `try`, `with` or `match` block are nodes; test impact never drops a test it has no node for (#1211).** Only the direct children of a module or class body were collected, so a test under `if not settings.TEST_SERVER_MODE:` (moto) had no node: the recording reported it as "not found in the graph" and `tests-for` could never select it. Both engines now collect defs through `if`/`elif`/`else`, `try`/`except`/`else`/`finally`, `with` and `match` cases (not the typing-only branch of `if TYPE_CHECKING:`), and a name defined on two branches is handled as two top-level defs are. Separately, a test a recording listed, ran or skipped but found no node for is kept on the project and selected on every change with the reason `no node in the graph`, until a recording finds its node. An existing graph gains the new nodes as their files change (or on a full re-ingest), and the safety net at its next recording.
- **Test impact (pytest): a shared fixture's code is every test's that uses it, not only the first's (#1207).** A fixture with `class`, `module`, `package` or `session` scope sets up once, inside the first test that needs it, so its lines were credited to that test alone, and a change there selected only it. `coverage collect` now records the setup and teardown of each such fixture under a context of its own and which tests used it, directly, through another fixture or as `autouse`, and credits its lines to all of them. `setup_class`, `setup_module` and unittest's `setUpClass` count as such fixtures too. A fixture every test uses is kept once as code every test runs, as import-time code is, rather than as edges from each test. Seen on moto: a module fixture creating a secret was credited to 1 of the 10 tests using it. An existing graph picks this up at its next recording.
- **Python: a function used as a value is called by the scope handing it on (#843).** A function named in a list or a dict (`HANDLERS = {"put": put}`), passed as a callback (`run_later(self.close)`), assigned or returned had no edge, so asking for its callers found nobody. Each such use of a project function is now a `CALLS` edge with `resolution: "reference"` at the lines it is named, as for C: from the function naming it, or from its module for top-level code. A direct call to the same function keeps its own edge. Methods (`self.close`) need the deep pass, as for calls. Only names of project functions count: a parameter, a variable, a class, a property or a library symbol adds no edge and no placeholder. Test-impact analysis treats these edges as it does C's. The deep pass also no longer makes an `extern://` node for a call through a function's own variable (`for fn in handlers: fn()`); it stays in the caller's `unresolved_calls`. An existing graph gains these edges as its files change.
- **A file edited during a local resync can no longer be ingested under the snapshot hash of its previous bytes (#1184).** `LocalDirectorySource` hashes the directory once into `tree_sha`, then `read_blob` re-reads each file as it is parsed: if a file changed in between and was later restored, its transient contents were stored under the earlier `tree_sha` (and `depth`) and the next resync skipped as a no-op. `read_blob` now checks the bytes read against the expected content hash (and Python's Jedi deep pass reads live working trees through `read_blob` too), failing the sync without stamping the snapshot when a file changed mid-run. The file-level ingestors (Docker, Compose, Kubernetes, Kustomize, Terraform, Helm, Lean), the gRPC and GraphQL post hooks and C/C++ header routing read through a shared `read_blob_or_skip`, which still skips an unreadable file but never one that changed, so the change aborts that phase (and no hook stamp is recorded) instead of dropping the file for good. Deep passes that read the live tree (Jedi, the SCIP indexers, Roslyn) re-check the snapshot before writing their delta, so neither the delta nor `depth="deep"` lands, and the resync log shows such an abort as one warning line, not a traceback.
- **Python, TypeScript and Bash: a sync no longer reads another project whose id starts with its own.** With `app` and `app2` in one graph, an incremental sync of `app` also read `app2`'s symbols, so in two copies of one repo a changed file's calls in `app` could be linked to `app2`'s same-named functions. A full ingest never did that (#1180).
- **Go: a resync links a file that didn't change to what it names when that appears in another file.** A call or type written before the function, method, type or package it names left no link, so the resync that added the definition never came back to it. Go functions and types now record the project names they couldn't find, as Rust's do. A resync also moves callers to a build-tagged twin that now comes first, and makes calls into a removed package external again.
- **A public viewer no longer shows visitors the database's error text.** With `auryn view --public`, a path search, community detection or Cypher query that failed answered FalkorDB's own message. It now answers `query failed` or `query timed out`, and the full error goes to the server log. A local viewer still shows the message.
- **Bash: a resync updates callers and `source` lines in files that didn't change.** When a second definition of a function appeared in a file sorting before the one in use, its callers kept the old link. When a sourced file appeared later, or a file came or went that changed which one a `source` line means, the old include link stayed. Both now match a full ingest.
- **Python: adding a module re-resolves the files that already import it.** With `from pkg import newmod` committed before `newmod.py`, the resync that added the module read only the new file. The importer kept what it was resolved to without it: `newmod.Cls()` pointed at the class, not its `__init__`, a base class or return type from `newmod` had no edge, and a call to a name `newmod` doesn't define kept its `extern://` placeholder. Its importers are now re-emitted too, whichever way they import it (aliased, relative, or from the package's own `__init__.py`), also when they were linked to another project's module of that name in a shared graph or left on its placeholder once that project was forgotten, and the result equals a full ingest.
- **`coverage collect --tests` runs only the tests asked for when a folder's name has brackets (#1172).** The parameter case was cut from an id at its first `[`, so for `tests/[one]/test_x.py::test_one[1]` only `tests/` was left, and other tests' cases matched it. It is now cut after the path.
- **A resync over many commits deletes symbols in batches.** Each deleted C, C++, Go, Java, Rust or Lean symbol took one range delete per node label plus one for itself. A resync across 310 commits of a C++ repo, removing 2,632 nodes, now runs 2,177 queries instead of 10,646.
- **Test impact: docstring and comment edits in Cython, and most comment edits in Tcl, no longer count as code (#1129).** In `.pyx` and `.pxd` files docstrings are read as in Python, and `.pxd` comments are recognized. A string in a `cdef extern` block (C code) and a `# cython:` or `# distutils:` directive stay code. An encoding line (`# coding: ...`) on line 1 or 2 of a `.py`, `.pyx` or `.pxd` file is code too, and so is a comment that moves one onto or off those lines. In `.tcl` files a `#` counts as a comment only where a command starts, at the top level or in the body of a `proc`, `if`, `while`, `for`, `foreach`, `lmap`, `catch`, `try` or `namespace eval`. Where it could be data, or changes how the next lines are read, it stays code. Such an edit now selects the `docs` tests.
- **Deleting a test file no longer runs its folder's other tests.** A test file the change deletes leaves nothing to run, but one no name marks as a test (a command runner's Tcl file) was taken for a changed file of its folder once the resync had removed it, so every test in that folder ran. It is now known as a deleted test by the resync's mark on the tests it took, or by the runner's `tests` patterns (`.auryn/tests.toml`), and is reported in `removed_tests`. A Python test module deleted after a resync is read the same way. A deleted file that is no test (a helper, test data) still selects its folder's tests. Seen on a Valkey pull request deleting one Tcl test file: 144 test files selected, now only the 5 that always run.
- **A symbol that stops being public is no longer linked from other repos after a resync.** A resync left the symbol's cross-repo key in place (Kotlin, C#, Swift, Rust) or left other repos' calls on it (Java, and Go when its module is renamed), where a full ingest makes them external. The key now goes, and those calls become external until the symbol is public again.
- **`auryn export` no longer fails when the database is saving in the background.** The database refuses `SAVE` while one of its own scheduled background saves runs ("Background save already in progress"), so an export could fail at random. It now waits for that save to end, then saves.
- **MCP tools say when an argument can't match anything.** `related` and `path_between` with an edge type the graph doesn't have (a misspelled `CALL`) answered an empty result, which reads as "no callers"; a `hint` now names it and lists the edge types the graph has. `related` refuses a `limit` below 1 instead of listing nothing, and `search_code` refuses an unknown `mode`, which ran as `hybrid`, and a `k` below 1.
- **An ingest no longer loads test-impact analysis.** Keeping a graph's per-test coverage through a resync (`snapshot_coverage`, `restore_coverage`) and the coverage data it needs moved from `auryn.core.test_impact` to a small `auryn.core.coverage_graph`, which every ingest imports instead; `test_impact` re-exports every moved name. A resync no longer imports the selection code (and with it `impact` and `lockfiles`).
- **A runner's declared test file no longer runs its folder too.** A pull request that adds a file a runner declares as a test (`tests = [...]` in `.auryn/tests.toml`, 1.9.2) selected that file, but also every test in its folder: before any recording has seen it, the file was also taken for a change to its folder. It now selects only itself. Seen on a Valkey pull request adding one Tcl test file: 146 of 246 tests, now 1.
- **`tests-for` reads a change holding a file that isn't UTF-8.** The diff was decoded strictly, so one such file (a Latin-1 source, a binary-ish config) failed the whole selection. Its bytes are now kept as they are, and so are a file name's that isn't UTF-8: such a file is matched as a declared test, never sent to the graph (`impact_of_diff` too) and printed as its own bytes. A malformed `.auryn/tests.toml` of any kind (the wrong shape, not UTF-8) still never blocks a full run.

### Added
- **Test impact (pytest): a parametrized test is selected by the cases that ran the change (#1229).** The recording measured each parameter case apart, but the cases were folded into their test, so a change one case reaches selected every case. In a model zoo, where a few tests are parametrized by model name (on pytorch-image-models, 13,000 of 17,193 tests are cases of 11 functions), a change to one model's file ran every model's cases and crossed a "run everything" threshold. With `tests-for --pytest-plugin` (as the GitHub Action runs it) or `--test-list`, such a test is now selected by the ids of the cases that ran the changed code (`tests/test_models.py::test_forward[resnet50]`), and the plugin runs exactly those, plus any case of the test the recording never measured (a model added since, a case skipped when recorded, an id built from a repr): `auryn_cases.txt` lists the measured ones, and `--test-list` names the others. A change to the test, its parameter list, a fixture or code every case runs still selects every case, and a case that failed runs again alone. The graph keeps one node per test: the node lists its measured cases (`_cases`), and a `COVERS` edge that only some cases ran says which (`_only`, a range list or bitmap of a few bytes); a suite without parameters, and code every case runs, carry neither. In `--json`, `known_tests` and the new `selected_tests` count cases in that mode. The selection plugin's rule changed with it: an id naming a case keeps that case only (`coverage collect --tests` keeps every case of its test, as before). The order check (`coverage ingest --order-check`) compares cases too. Plain `tests-for` output still selects tests whole. Cases are kept from `coverage collect` recordings, which have each case's outcome; a report imported with `coverage ingest` keeps its tests whole. An existing graph picks this up at its next recording.
- **`tests-for --json` gives each test's time: `durations`.** It maps each test the run will run (every timed test on a full run, the runner's own with `--test-list`) to the seconds the last recording measured (`test_secs`). That lets a CI job split a run across machines by time rather than by test count. An id is the whole test's, without a parameter case. A test only some of whose cases are selected gets its whole time. A test never timed is absent, never 0.
- **code-graph.falkordb.com wears FalkorDB's icon.** The site serves FalkorDB's favicon set (from falkordb.com) at `/favicon.ico`, `/favicon.svg`, `/favicon-96x96.png` and `/apple-touch-icon.png`. Only the site's container adds them: a local `auryn view` is unchanged.
- **`auryn view --public`: a graph viewer anyone can reach.** Only the graph reads stay. git sync, the git endpoints (a fetch, local paths) and AI community naming answer 404. Semantic search loads no model and searches by name when the graph has no full-text index. No request returns more than 2,000 results. Query run time is left to FalkorDB's `TIMEOUT_MAX`. `deploy/code-graph/` uses it to serve code-graph.falkordb.com: a container that builds graphs of nine public repositories at pinned commits (Online Boutique, crAPI, Flask, Hono, libvalkey, Valkey, Spring PetClinic, Sinatra, Slim) and serves them read-only. The viewer connects as a FalkorDB user that may only read graphs, so nothing a visitor sends can write, reconfigure the server or lift its caps. No one query can take more than 256 MB of the database's memory, or send the viewer a reply over 16 MB. `railway.json` points the site's Railway service at it.
- **The viewer expands without limits.** A graph still opens on a small seed, but expanding no longer stops short: a node shows all of its neighbours (it was 200 each way), the toolbar's Expand takes the whole selection (it was 50 nodes), and Expand all loads the whole graph (it was 2,000 nodes), asking first above 20,000 entities. The viewer fetches them a page at a time (`/neighbors?offset=`, `/all?after=`), so each request stays small, and a public viewer's per-request cap no longer limits what a visitor can see.
- **`auryn view --default-graph NAME`**: the graph the page opens on for a visitor who hasn't picked one. The side panel now opens at its narrowest (300 px), leaving the graph the room. code-graph.falkordb.com opens on libvalkey.
- **A graph opens on connected clusters only.** The opening view drew every root it found, though it expands only the first few: a C repository's files are mostly roots, so the view was a few stars among hundreds of lone dots. Roots now join the view as they are expanded.
- **The viewer frames a graph to fill the canvas.** When a drawing settles, its disconnected components are packed close together (largest first, in rows shaped like the canvas) instead of drifting apart, and the view frames them with just enough margin for labels. On a Retina screen every fit was twice as far out as intended: Viva's `setViewBox` scales by the device pixel ratio and ignores the canvas's aspect ratio. A graph now fills ~75–95% of the canvas at any pixel ratio, where it was ~45% on a Retina screen.
- **`docs` tests in `.auryn/tests.toml`.** A runner can name test-id patterns (`docs = ["tests/test_docstrings.py"]`) that `tests-for` adds when a change touches a docstring or a whole-line comment. Such tests (a docstring linter, a check of docstrings against signatures) read the documentation without running the code, so no coverage ties them to it, and a docstring-only change used to select nothing.
- **Test-impact analysis: test times, and the time a selection saves.** `auryn coverage collect` now records how long each passing test took where the runner measures it exactly: pytest (its junit report), Jest and Vitest (each file's own time), and one run per test for Go, Cargo and `command` runners. JVM runners record none yet. A test's time covers all its parameter cases, and is recorded only when every case passed and was measured: a failed, skipped (Go `t.Skip`, an all-skipped Jest file) or ignored (Rust `#[ignore]`) case did not run in full. The time is stored on the test node as `test_secs`, `"<seconds> <runner id>"` strings, so each time stays with the id it measured whoever rewrites `test_ids`. An id keeps its last measured time when a run measures none (an ingested coverage file, a failed run, a partial run of its cases), and through resyncs and re-marking. `tests-for --json` adds `time`: `timed_tests`, `all_s`, `selected_timed` and `selected_s` (all of them on a full run), or null when no test has a time. A test only some of whose cases are selected is left out of both sums, so the time saved is never overstated. With `--test-list`, only the listed tests count, so a test removed since the recording isn't counted as saved. A time is never estimated from a total.
- **Tcl language plugin (`auryn-tcl`).** `.tcl` files are read by a small built-in reader (no grammar dependency) into a flat graph like Bash's: each `proc` is a `Function` under its `File` (`ns::name` inside `namespace eval ns`), `CALLS` go from a proc and from a file's own top-level code to the procs and commands they invoke (by qualified name, then by last segment), and a static `source` is an `IMPORTS` edge. Calls from top-level code come from the File node because Tcl test suites run their tests at the top level of a test file, so a change to a helper proc reaches the test files that use it. A braced word is read as a script except as an argument of a built-in that takes data or an expression (`set`, `list`, `expr`, ...), where only its `[...]` substitutions are. Incremental resync is supported. On Valkey's 303 Tcl files: 866 procs, read in 1.4s.
- **`always` tests in `.auryn/tests.toml`.** A runner can name test-id patterns (`always = ["tests/unit/fuzzer.tcl"]`) that `tests-for` adds to every selection: a fuzzer or a sampling test reaches different code on each run, so one coverage recording can't say which changes it misses.
- **Java: an enum constant's body is a nested class with its methods.** `START { int read() {...} }` was dropped by the Java ingestor, so the per-state methods of an enum state machine (often most of its code) had no node, no calls and no coverage. Each such constant is now a `Class` named after it, nested in the enum and extending it, with its methods and their calls.
- **Go: package-level function literals are Functions.** `var handler = func(...) {...}`, or a literal inside a package-level value (a cobra command's `Run: func(...) {...}`, a table of funcs), had no node: its calls and its coverage were lost. A literal that is the variable's whole value is named after the variable; one nested in a value is `<var>.func<N>`, as Go names closures. A literal in a blank `var _ = ...` is `glob.<file>.func<N>`, numbered through the file.
- **Test-impact analysis for Java: JUnit on Maven and Gradle.** `auryn coverage collect` detects a Maven or Gradle build and records each JUnit test's coverage in one ordinary `mvn test` / `gradle test` run: JaCoCo's agent and a small Auryn agent join the test JVMs, and Auryn's JUnit Platform listener takes the coverage after every test, so tests running in parallel still get their own. A test is a method (`path::Class::method`, `path::Outer::Inner::method` for a `@Nested` class); a test an abstract base defines is selected under each subclass, and a new test is found by its `@Test` annotation. The project's own JaCoCo plugin is switched off for that run. JaCoCo and its dependencies are downloaded once from Maven Central, checked by SHA-256. `--tests FILE` re-records a subset through a JUnit filter. Code outside any function node -- in Java a field initializer, a static block, an enum constant's body, an anonymous class -- is now covered through the file's File node in every language without a Module node, so a change there selects the tests that ran it. JaCoCo counts code as run only when a straight run of it completes, so a method an exception merely passes through (a test expecting the exception) would look never entered: Auryn's agent wraps the project's methods to record those exits, so such a test is still selected when the method changes. Code that runs outside any test -- a class's `@BeforeAll` and `@AfterAll` -- counts for every test of the class, and a failed one fails them. A changed field whose value is only literals, operators and plain names (before and after the change) selects the readers of every field on its line and of the fields computed from it; any other value -- a call, a construction, a division, `a.b` -- also selects what loads its class. A test class in a file of another name, classes outside any package, and two modules' same-named classes are placed by their class files. Replayed over jsoup's last 40 commits, no test a change needed was left out; on the 21 code commits (not a root `pom.xml` change, which still runs everything) the selected tests took 38% of the suite's time.
- **Test-impact analysis: a JavaScript lockfile change runs only the workspaces it reaches.** A change to `yarn.lock` (Yarn 2+), `package-lock.json` (npm 7+) or `pnpm-lock.yaml` used to run every test. `tests-for` now compares the lockfile's two sides, follows the dependency edges back from each package that resolves differently, and selects the tests of each workspace it reaches, plus every test that runs that workspace's code. A change reaching the root workspace (shared tooling such as jest or typescript), Yarn 1, or a lockfile it can't read still runs everything. On Backstage's last 30 merged PRs, 13 changed `yarn.lock`; 10 of them no longer run the whole suite.
- **Test-impact analysis for JavaScript and TypeScript: Jest and Vitest.** `auryn coverage collect` detects them (a `package.json` that depends on one, or its config file) and records each test file's coverage: Jest in one run (a reporter takes each file's own coverage), Vitest one file at a time. A test is a test file, by its path, as both runners select them; its Module node carries the coverage. Code a file runs as it loads (constants, route tables) is now covered through that file's Module node in every language, so a change to a module with no function selects the tests that loaded it instead of nothing or its whole folder. A changed test file runs, and a new one is found by name (`*.test.*`, `*.spec.*`, `__tests__/`). Coverage files may now be istanbul JSON (`coverage-final.json`); a function that never ran no longer counts as covered because V8 marked the line declaring it.
- **Bring your own embedding API.** `auryn embedder set --url <base> --model <name>` points semantic search at any server that answers `POST <url>/embeddings` (OpenAI, Ollama, vLLM, LM Studio, Hugging Face TEI, a LiteLLM proxy) instead of the built-in local model. It makes one test call before saving, reads the vector size from it, and asks before code leaves the machine. The setting lives in `[embeddings]` in `~/.auryn/config.toml`, so the CLI, the MCP server, the background embedder and the hooks all use the same model; `--api-key-env` stores the name of the key's variable, never the key. Each graph now records the model that made its vectors: Auryn refuses to mix two models in one graph, `search_code` names the mismatch instead of returning nothing, `auryn list` shows the model, and `set`/`reset` offer to re-embed graphs of another model. A graph's record covers the API's host, path and document prefix, and is written before the first vector, so a run that fails part way can't be finished with another model. When the API fails at search time, a hybrid `search_code` returns keyword matches and says why; a rejected key or used-up quota makes the background embedder drop that request instead of retrying (`auryn embed` picks it up once fixed). Redirects are never followed, so the key can't be forwarded to another host; error messages redact URL query values and any key the provider echoes back, and `set` warns when a key would go to a non-local `http://` URL. `auryn embedder show` and `auryn embedder reset` complete the set.
- `auryn install --no-agents` sets up only the backend and leaves every agent's config alone. Without it, an install run with a scratch `AURYN_HOME` or from a throwaway environment rewrote each agent's user-wide MCP entry and Claude Code's hooks to that environment, which broke them once it was deleted. A custom `AURYN_HOME` without `--no-agents` now prints a note (#1038).
- **`auryn impact` shows measured test coverage.** When coverage was ingested (`auryn coverage ingest`), the impact report (CLI, `--json` and the MCP `impact_of_diff` tool) lists the tests whose run executed each changed symbol, by runner id: `tests_covering_measured`, and `tests_covering_by_symbol` keyed by symbol id. The CLI labels them apart from tests matched by name, and measured coverage clears the "no test coverage" flag. The MCP answer gives each symbol's count and at most 20 test ids by default (`tests_per_symbol=0` lists every id, also for raw diff text); the CLI and `--json` list them all (#1029).
- **Events: Go Kafka and RabbitMQ publishers and subscribers join the message-bus stitch.** kafka-go (`kafka.Message{Topic: ...}`, `Writer`, `ReaderConfig` incl. `GroupTopics`), sarama (`ProducerMessage`, `ConsumePartition`, consumer-group `Consume`), franz-go (`kgo.Record`, `ConsumeTopics`), confluent (`Subscribe`/`SubscribeTopics`), RabbitMQ amqp091 (`Publish` routing key, `Consume` queue) and more NATS calls (`PublishAsync`, `SubscribeSync`, `ChanSubscribe`, ...) now link Go services to subscribers in any language. Go calls are read argument by argument: only a whole string-literal argument in the API's topic slot counts, so amqp091's exchange, a string inside an expression, a comment or a string literal, or a nested struct's field never mints a topic. A composite literal counts only under the client's own package name (`kafka.`, `sarama.`, `kgo.`): another package's `Topic` field is not a broker call, and an aliased client import is not followed.
- `auryn forget --keep-registration` (#1028) deletes a repo's graph data but keeps its registration (graph name, project name, trigger, filters, disabled hooks) and its resync hooks, so `auryn sync <dir>` rebuilds it into the same graph and project -- e.g. after a schema upgrade, where a plain re-ingest of a repo in a shared graph used to land in the default per-repo graph.
- **Test-impact analysis: run only the tests a change needs.** `auryn coverage collect` runs the suite once with per-test coverage (pytest, Go, Rust) and `auryn coverage ingest` stores it as `COVERS` edges from each test to the functions it ran. `auryn tests-for --merge-base origin/main` then prints the tests a branch needs: those covering a changed function, changed and new tests, and for a function no test covers yet, the tests of its nearest callers in the call graph. A config or build file selects the tests under its folder; it runs everything when the file sits at the repo root, when a submodule moves, or when code that runs at import time changes. Coverage survives resyncs, re-attached by id to the rebuilt nodes. `--fail-on-uncovered` flags changed functions no test runs. New `auryn graph copy|rename|expire|delete|info` commands manage per-branch graphs in CI. This is the engine behind the `FalkorDB/auryn-test-impact` GitHub Action.
- `auryn coverage collect --tests FILE` re-records only the tests listed in FILE (one id per line, `-` for stdin; what `tests-for` prints). Every runner still lists all its tests, so test marks stay right, and every other test keeps its coverage. A push to the main branch can re-record just what it changed instead of running the whole suite. pytest gets the ids through a file and a plugin, so a large subset doesn't hit the command-line limit.
- **Lean 4 support (`auryn-lean`).** Each declaration is a node: `Theorem` (theorem, lemma,
  axiom), `Function` (def, abbrev, instance, opaque), `Struct`, `Class` or `Inductive`, with its
  full name, doc, source and line range. Each file is a `Module` with `IMPORTS`. A use of another
  declaration is `CALLS` (to a theorem or function) or `DEPENDS_ON` (to a type), with the lines
  it is written on, so `ask` and `locate` cite proof steps (`call L881: ... WFb_weaken hg`).
  - The fast pass is a line scanner: no grammar and no toolchain. It reads Lean's column-0
    commands and binds names the way Lean does (namespaces, `open`, a dotted declaration's own
    prefix, private visibility, `T.ctor` as a use of `T`).
  - The deep pass runs `lake build` in each Lake project **in place**, then a bundled exporter
    (`Export.lean`, under the project's pinned toolchain) reports every constant each proof term
    and type uses. A recursive or pattern-matching definition's auxiliaries (`f._f`, `f.match_1`)
    are folded into `f`. The deep pass also adds the anonymous and `deriving` instances the
    scanner can't name. A module that doesn't build keeps the fast pass. The deep pass is opt-in
    (`AURYN_LEAN_LAKE`, never PATH auto-discovery), since `lake build` runs the project's code;
    without it, the reason is recorded for `auryn_status`.
  - Measured on FalkorDB's 35 proof projects (718 files, 21,843 declarations):
    - The fast pass takes 10 s.
    - The deep pass takes 5.7 min the first time (every `lake build`) and 63 s once built. All 35
      projects built and exported.
    - The scanner misses 2 of the declarations users wrote. The deep pass adds 865 more, mostly
      `deriving` and anonymous instances (an instance's methods fold into it).
    - Against Lean's own uses, the fast edges score precision 0.958 and recall 0.653.
      - The misses are uses never written down: unfolding, elaborated types, lemmas `simp` finds
        by itself.
      - The false hits are names a `simp [..]` list mentions but the proof doesn't need, which
        the deep pass drops.
  - Every name prefix is a `Namespace` (`Tree.insert` is in `Tree`), chained from the Project by
    `HAS_NAMESPACE` / `HAS_SUBNAMESPACE`. A declaration sits in its Module and its Namespace.
  - The fast pass resyncs incrementally (the authored-shared engine). Lean binds names globally, so
    a change can rebind a name in a file nobody touched: a new declaration shadowing an `open`ed
    name or resolving a dangling one, a field added to a type, a def turned theorem, a module
    appearing for an existing `import`. Each declaration records the names it writes
    (`_resolution_refs`), and the resync re-parses the files that use those names. A lakefile added or removed
    renames modules, so it falls back to a full recompute. The differential oracle has a Lean
    corpus with one hop per case, and each mechanism's mutant fails it. On FalkorDB's proofs at
    three real commits, the incremental graph equals a full ingest (0 diffs, 24k nodes and 149k
    edges). End to end it takes 6.5 s and 8.7 s against 16.9 s and 18.1 s for a full ingest.
  - For a git source (a URL), the deep pass builds in a checkout kept under the cache
    (`lean-builds/`), not a fresh temp copy, so the next commit rebuilds only what changed. Core's
    `GitRepoCache.checkout_into` brings that checkout to a commit and rewrites only the changed
    files. On the same proofs, end to end: the first deep ingest took 641 s, and the next two commits
    88 s and 120 s; the second commit alone, without the cache, took 382 s.
    `AURYN_LEAN_BUILD_CACHE=0` turns the cache off.
  - Core treats `Theorem` as a callable (locate, `ask`, embeddings) and `Inductive` as a type.
- **C++: member and constructor calls resolve by the receiver's declared type.** The fast pass now
  reads the static type of a call's receiver from the declarations in scope: locals (`Foo x;`,
  `Foo x(..)`, `Foo* p = ..`, `auto p = new Foo`, `auto p = std::make_unique<Foo>(..)`,
  `auto x = Foo{..}`), parameters (incl. `const Foo&`), lambda and `catch` parameters, range-for
  variables, `static_cast<Foo*>(..)` and `this->field_`, with inner blocks shadowing outer ones.
  `x.m()` / `p->m()` (through `*`, `unique_ptr`, `shared_ptr`, `optional`) reaches the project
  class's method; on a class outside the project it is a `CALLS` to an `extern://cpp/<Type>::m`
  placeholder (`extern://cpp/std::string::size`, `extern://cpp/lib::Client::send`), the same shape a
  `Client::create()` call already named. `Foo x(..)` / `Foo x{..}` / `new Foo(..)` of an outside class
  calls `extern://cpp/<Type>::<Type>`. A `Foo(..)` temporary of a project class calls its constructor
  (or nothing, for an implicit one) instead of an `extern://cpp/Foo` placeholder. `Foo s();` declares
  a function, so it constructs nothing. A using-declaration or namespace alias qualifies the name
  (`using lib::Client;`, `fs::path`) from where it appears to the end of its block, survives a
  reopened namespace, and also qualifies a bare call or the head of a qualified name
  (`Client::create()` -> `extern://cpp/lib::Client::create`). A qualified call's placeholder keeps the
  whole written qualifier (`a::b::f`, not `b::f`). A field's type is
  read in the class's own context. A template parameter shadows an import. A `using namespace`
  directive is not applied, since it can't say where a name comes from. A written qualifier must
  match: `std::string` never lands on a project `string`, and `::Client` never lands on `app::Client`.
  Names are looked up the way C++ does it: relative to the caller's enclosing namespaces and classes,
  innermost first, then globally. A leading `::` is kept on calls and using-declarations, and a
  namespace-scope alias or using-declaration resolves from the scope where it was declared. An
  unqualified type found in no enclosing scope binds only when it is the project's single type of that
  name. A qualified call never falls back to a same-named function in another namespace; a dependent
  `T::m()`, a `this->m()` the class doesn't declare, and a `Q::m()` on a project class without `m` bind
  nothing. `auto x = Widget(1)` types `x` only when the call constructs a `Widget`, not when a function
  named `Widget` answers it, and `Widget make(Arg);` with a project type `Arg` declares a function.
  When the type can't be read (`auto x = obj.get()`, `a.b.m()`, `get().m()`, a template parameter)
  the call binds nothing: it no longer falls back to a same-named method of the calling class or a
  project free function, or to a bare `extern://cpp/m` placeholder. A callable now records, in a
  hidden `_resolution_refs` property (not an edge), every project class its calls go through, even when
  that class lacks the member. Incremental resync uses it to re-resolve an untouched caller when that class gains a member, loses one, leaves
  the project, or is displaced by a same-named class in the caller's namespace. It also re-resolves
  the caller when a placeholder's class enters the project. On leveldb (a full fast-pass ingest,
  counting `CALLS` edges out of C++ callables in the graph, main -> this change): `CALLS` 3,200 ->
  3,750; calls reaching a project method 666 -> 939; calls to `extern://cpp/` placeholders 1,844 ->
  2,187, of them to `std::` 167 -> 607; placeholder nodes 304 -> 380. An out-of-line definition now
  belongs to the class its whole owner scope names (template arguments dropped), else to the namespace
  it names when the project declares one (`void app::f() {}` is `app::f`), else it stays in the
  namespace it is written in; never to a same-named class elsewhere. A `::f()` call binds only a
  global `f`. Until export-macro classes (`class LEVELDB_EXPORT DB`) are parsed, which is a known gap,
  `DB::Open(..)` calls name the placeholder `extern://cpp/DB::Open`, and calls through such a class
  (`it->Next()` on a `leveldb::Iterator`) reach nothing. Other known gaps: calls do not reach inherited methods,
  members through a typedef, default construction (`Foo x;`), or the right overload (the first by id
  wins). C++ methods carry no `linkage_key`, so a member placeholder does not heal across
  repositories.
- **Call-site evidence for every language (#950).** A CALLS edge now carries `lines`, the sorted
  1-based lines of the call sites that produced it (capped at 20), in Rust, Go, Java, Kotlin,
  TypeScript, C#, PHP, C, C++, CUDA, Bash, Julia, Ruby, Swift and PL/SQL -- before, only Python
  wrote them, so `ask` and compact `locate` could cite a call site
  (`call L733: ...`) only for Python callers. The line is the callee identifier's (the method name
  on a continuation line, the last segment of `a::b::f()`), and calls of one target merge into one
  edge. The deep passes keep it too: the shared SCIP resolver (Rust, Go, Java, TypeScript, C++)
  records each resolved reference's line, and the Roslyn extractor each invocation's. A caller id
  defined in more than one file (Rust's collapsed `mod tests` functions, Go `init`, C# partial
  methods, a C function defined twice) gets `lines: null` instead: a line means nothing without its
  file. PL/SQL also stores `site_code`, as Python does for module-level callers, since its routines
  have no `line_start`. On FalkorDB every C, Bash and Python edge and all but 109 of 13,771 Rust
  fast edges carry lines; every sampled Rust and C line contains the callee's name, and 99.6% of
  rust-analyzer deep-edge lines do (the rest are real `Index`/`Deref` operator calls and
  `use ... as` aliases). Not covered: the optional PL/SQL C++ accelerator (`plsql_accel`) reports
  no call positions, so with it installed PL/SQL edges carry none; and C++ template calls
  (`f<int>()`) are still not captured at all. An existing graph gains `lines` as its files change;
  to refresh it all at once, `auryn forget` the repo (this drops its graph, embeddings included)
  and ingest it again.
- **GraphQL seam — new `auryn-graphql` plugin (#951).** A client's GraphQL operation now links to
  the resolver that serves it, across languages and repos. Each schema root field
  (`Query`/`Mutation`/`Subscription`) is an `APIEndpoint` keyed by its coordinate (`route`
  `Query.user`, `http_method` `QUERY`/`MUTATION`/`SUBSCRIPTION`, `protocol` `graphql`), so the seam
  reuses the HTTP vocabulary with no new labels or edge types: `client -CALLS_API-> APIEndpoint
  <-EXPOSES_ENDPOINT- resolver`, plus `INVOKES {via: graphql}`. Graph traversals (`related`, `path_between`,
  `auryn impact`) cross the GraphQL boundary as they do HTTP. Reads the schema from `.graphql`/`.gql`/
  `.graphqls` files and `gql` literals; clients from `gql` documents inline or as a module-level
  constant (`useQuery(GET_USER)`); resolvers from methods on root types (Strawberry, graphql-ruby,
  Graphene, gqlgen), Ariadne `@query.field` and graphql-js/Apollo resolver maps. Safe across repos
  sharing one graph: ingesting one repo never drops another's links or schema. Root fields only in
  this version. Install with `auryn-core[graphql]` (included in `falkordb-auryn`); toggle with
  `auryn hooks disable graphql-schema`.
- **Rust: type aliases are nodes, and calls and impls resolve through them.** `type CowBTree<..> =
  PageTree<..>;` becomes a `TypeAlias` node (with the right-hand side as `aliased`) and a `DEPENDS_ON`
  to the type it names. `CowBTree::from_sorted()`, a `t: Tree` receiver, and `impl Default for
  CowBTree` now reach `PageTree`'s methods instead of a fake `extern://rust/CowBTree::..`
  placeholder or a foreign-type stub. A qualified target (`crate::pool::Pool`) resolves by its last
  segment. A call through an alias of an external type is named by that type (`Map::new()` with
  `type Map = HashMap<..>` -> `HashMap::new`). An alias that is not a type path (`(Pool, u8)`,
  `[Item; 2]`, `*mut Wrapper`) names no type, so nothing binds through it, never to its element type.
  A real type wins a name tie over a same-named alias. Callers and impl methods bound through an
  alias depend on every alias in the chain, so an incremental resync re-resolves them when any link
  is retargeted, and also when a new real type takes the alias's name. On FalkorDB: 143 aliases.
  Of the 221 CALLS that went to an alias-named placeholder, 139 now name the aliased external type,
  20 reach the project method, and 62 are dropped (turbofish calls, raw-pointer aliases, enum-variant
  constructors), so 96 placeholder nodes are gone. 43 calls newly reach a project method. An existing graph picks up aliases as their files
  change; to index them all at once, `auryn forget` the repo (this drops its graph, embeddings
  included) and ingest it again.
- **Compact, budgeted agent answers + a one-call `ask` tool (#845).** `locate` and the
  natural-language `ask` tool return compact text by default — one `L<line>  name(signature)` line
  per node under its file, with the call-site lines and code that make each answer citable, tests
  hidden, capped at a ~2K-token
- **Viewer: collapsible, resizable side panel (#918).** Hide the left panel with a toggle, or drag
  or arrow-key its edge to resize it; the width is remembered across sessions and clamped (not
  overwritten) on narrow viewports. Node/edge counts move into the panel.
- **Compact, budgeted agent answers + a one-call `ask` tool (#845).** The traversal tools
  (`who_calls`, `callees`, `impact_of`, `trace_entrypoint`, `locate`, `get_context`) now return
  compact text by default — one `L<line>  name(signature)` line per node under its file, with the
  call-site lines and code that make each answer citable, tests hidden, capped at a ~2K-token
  budget. New `ask(query, budget)` answers a structural question (who calls X, what X calls, what
  breaks if X changes, which endpoints reach X, the path between two symbols, trace a route) from
  plain words or a symbol name in a single call. `auryn install` now installs a SessionStart rule
  and a first-tool-use PreToolUse nudge so agents actually reach for the graph, and `~/AGENTS.md`
  becomes opt-in rather than always-on.
- **TypeScript/JavaScript: React component usage and module-scope calls are `CALLS` edges.** A JSX
  element (`<Card />`, `<Tabs.Panel>`) is recorded as a call site of the component -- a function
  component, or a class component's `render` -- so `callers`/`impact` on a component are no longer
  empty. Code with no enclosing callable (test `describe`/`it` callbacks, `createRoot(..).render(<App />)`,
  route tables, `export default memo(Page)`) calls from its `Module`, as Python's top-level code
  already does. The fast pass resolves only unambiguous names; a `Module` caller resolves only plain
  `f()`, `new X()` and bare component tags (guessed module-scope edges would never be corrected --
  Modules are not deep-pass callers). The deep pass retires wrong guesses inside declared callables
  and resolves member tags for `function`-declared components; module-scope sites, arrow-const
  components and class components get no edge from either pass yet (known gaps). The TS parse cache
  moves to v6 (one-time reparse).
- **Go: app→dependency reachability — vendored dependencies are deep-indexed (#909).** `scip-go`'s
  default `./...` skips `vendor/`, so a call *into* a dependency used to dead-end at an `external`
  marker. The deep pass now indexes each `go.mod` requirement's packages (forcing `-mod=vendor` so
  Go reads the vendored tree, not the module cache), so an app→dependency call resolves to the real
  vendored function. On the GitHub CLI (`cli/cli`), deep coverage went 18%→90% (3,465→17,298
  callables) and resolved CALLS 10k→36k. Opt-in with `--include-deps` (the dependency source must be
  in the graph). A partial multi-module deep (one module's `scip-go` failed) stays `depth="fast"`
  and self-heals on the next deep run instead of applying an incomplete result.
- **Go: interface dispatch is crossable for reachability (#915).** A dispatched call (`r.Render()`,
  `sub.Connect()`) resolves only to the bodiless interface-method spec. The deep pass now emits a
  method-level `IMPLEMENTS` edge (concrete method → the interface method it satisfies) from
  `scip-go`'s implementation relationships, so the edge-agnostic `related` / `path_between` tools
  cross the dispatch to the concrete body with no new parameters. On gh CLI this bridges 2,627 edges
  (2,305 into vendored deps); the govulncheck chain `grpc.DialContext → golang.org/x/net
  http2.Framer.ReadFrame` now resolves end-to-end.
- **Claude Code plugin (#825).** `/plugin marketplace add FalkorDB/Auryn` then
  `/plugin install auryn@auryn` installs Auryn in Claude Code with no `pip install` and no
  `auryn install`. The plugin in `claude-plugin/` runs the MCP server with `uvx`, pinned to an
  exact `falkordb-auryn` release, and ships the packaged skill. It reads the same
  `~/.auryn/config.toml` as `auryn install`. The packaged skill now names both tool prefixes:
  `mcp__auryn__*` after `auryn install` and `mcp__plugin_auryn_auryn__*` from the plugin.

### Fixed
- **TypeScript: calls to functions written as `const` values get deep edges.** scip-typescript names `const f = () => {}` and `const g = function () {}` as terms (`f.`), not callables (`f().`), so the deep pass skipped them: a call to one got no resolved edge, and where another project function had the same name the fast pass dropped the call too, leaving no edge at all. As callers, the same functions were never covered, so their own name-matched edges were never replaced. Their locations are now flagged `is_function_value`, as Go flags interface methods, and only a flagged location accepts the term. JSX tags for arrow-function components resolve the same way, and a declaration Prettier splits after the `=` (`export const f =\n  async () => {`) matches by the line of its name. The TypeScript parse cache moves to v12 (one-time reparse). A `let` or `var` binding stays a name match, since it can be reassigned.
- **TypeScript: a call through a getter keeps its edge.** scip-typescript names a getter `<get>x` (``Context#`<get>newResponse`().``), while the fast pass names its node `x`. The deep pass mapped the getter's definition to no node, so in a caller the deep pass covered it counted a call through the getter (`c.newResponse(...)`) as a call to outside code and removed the caller's name-matched edge without a resolved one in its place. Getters now map to their nodes the way `<constructor>` already did, and the call gets a resolved edge; a setter doesn't, since a call through the property never runs it.
- **A new Python test module runs its own tests, not its folder's.** A test function's runner id was read from its qualified name, which is named from the top of its package: in `tests/sync/` (a package) under `tests/` (none), `sync.test_x.test_a` did not match the path `tests/sync/test_x.py`, so a new module's tests got no id. They were flagged as code no test runs, and its helpers fell back to the folder's tests, and to every test that runs code under it: a pull request adding one test file ran 3606 of 3606 tests. The id now matches the module name at any depth of its path.
- **Rust: a test that shares its node with production code counts as a test.** When a `#[test]` function and a `#[cfg(not(test))]` one have the same name and signature, they are one node, and the production one cleared its `test_role`, so `auryn impact` left the test out. The node is now a test if any of its definitions is.
- **`tests-for` reads the right file after a name with a line break (#1167).** It reads a commit's files through one `git cat-file --batch`, which takes one name per line. A changed file whose name holds a line break was two requests, so each file read after it got the text of an earlier one, and its changes were judged on that. Such a name is now read on its own.
- **Rust: tests are recognised by their attribute.** Rust marks a test with `#[test]`, usually beside the code it tests and under any name, but Auryn judged tests by file path and name. So `auryn impact` reported "no test coverage found" on a blast radius full of tests, and `locate` listed test helpers among production code. The Rust ingestor now records `test_role` on each function and method: `test` for `#[test]`, `#[tokio::test]` and the like, `support` for other code under `#[cfg(test)]`. `impact` counts only `test`; `locate` and the other compact answers treat both as test code. A symbol without the property is judged by path and name as before. A graph built earlier gets it as its files change. `auryn forget . --keep-registration --yes && auryn sync .` adds it at once, but drops the repository's graph data, recorded test coverage included, so coverage must be collected again.
- **A pull request's new test file runs itself.** A command runner's tests are files no name marks as tests (Valkey's `tests/unit/*.tcl`), so `tests-for` couldn't tell a new one from any other file: it ran the tests near it instead, and not the file. A runner in `.auryn/tests.toml` can now declare `tests = ["tests/unit/*.tcl", ...]`, the files that are its tests; `tests-for` selects each file the change adds or edits that one matches. Nothing is run to find them (the runner's `list` stays for recording), and no other runner's tests are affected.
- **Java: delta sync re-resolves calls matched by method name alone (#1073).** A call on a receiver the resolver can't type (a field inherited from a superclass) or a bare call to a method the calling type doesn't declare is bound to a project method of that name. When another file added, removed or changed such a method, the caller's unchanged file kept its old `CALLS` edge, while a fresh ingest bound it anew. The resolver now records these calls under the method name, and a resync re-reads their files whenever any type gains, loses or changes a method of that name, as the Rust plugin already does. Graphs built before this change pick up the fix as their caller files are re-read; `auryn forget . --keep-registration --yes && auryn sync .` rebuilds one at once, in the same graph and project, but it drops the repository's graph data (its project subgraph, in a shared graph), including its embeddings. On jsoup's history this removed every `CALLS` mismatch against a full ingest (17 of 24 commits had one), re-reading 172 files instead of 120 over the 24 commits.
- **Test-impact analysis: a test module's uncalled helper went unreported when a nearby file selected its tests.** A changed helper in a test module no coverage run measured, which no test calls, is reported uncovered (`--fail-on-uncovered`) unless that module's own tests are selected. A changed data file beside it (`tests/cases.json`) selecting the module's tests by folder counted as its own tests, so the helper was left out of the report. Now only the module's own tests count: changed or new tests in it, and tests inherited into its classes. Which tests run is unchanged (#1124).
- **Test-impact analysis: a test skipped in every case when recorded runs on every pull request.** A test skipped for a platform or a missing dependency in the recording's environment ran none of what it tests, so no change could select it, though the test jobs may have what the recording lacked (scikit-learn's docstring checks need numpydoc, which only one of its test jobs installs). `auryn coverage collect` now marks such a test (`last_skipped`: every case of it skipped, none failed, passed or ran as an expected failure) for pytest and JUnit, and `tests-for` selects it like a test whose last run failed, until a recording sees it run. A test disabled outright in its source (`pytest.mark.skip`, `unittest.skip`, JUnit `@Disabled` / `@Ignore`, on it or its class) runs nowhere and is left out. A test one runner skipped and another ran counts as run.

- **Container search vectors refresh when their members change (#863).** `File`, `Module`, `Package`, and `Namespace` vectors now invalidate in the same write whenever a member edge (outgoing to a callable/type, or incoming `DEFINED_IN`) is added or removed, or a member node is deleted via `detach_delete`, while keeping the `Embeddable` marker label for lexical search and leaving unrelated containers and idempotent merges untouched. `embed_graph` also captures and checks `_embedding_member_rev` for containers so a vector built during a concurrent membership change is dropped instead of marking the container up to date.
- **Test impact: a new test module's helper could run the whole suite.** A helper in a new test file (`test_x.py`) that no recorded test reaches, such as a builder called in a `parametrize` argument, fell back to the tests of its folder when it came before the file's new tests. Where that folder's code runs once per process, it ran every test. On a scikit-learn PR adding one test file, this selected all 5,618 tests. The file's own new tests run the helper, so now only they are selected, whatever the order.
- **Test impact: a dependency lock or spec outside the repository root ran no tests.** A changed non-code file selects the tests of its folder, and none for a folder no test reads (CI, deployment). A dependency lock or spec is different: CI installs the tests' environment from it, wherever it is, such as scikit-learn's `build_tools/github/*_conda.lock`. A change to one (`*.lock`, `*_lock.txt`, `requirements*.txt`/`.in`, `constraints*.txt`, `environment*.yml`, `Pipfile`), including one under `docs/`, now runs every test. JavaScript lockfiles keep their per-workspace selection.
- **Test impact: pytest coverage recorded under Python 3.14 credited a line only to the first test to run it.** coverage.py's sys.monitoring core, the default from Python 3.14 (or set by a project's `COVERAGE_CORE=sysmon`), records each line once per process. With per-test contexts, a test running code an earlier test had already run recorded none of it, so its test was left out of selections for changes to that code. `auryn coverage collect` now records with a tracer that credits every test: the C tracer (`COVERAGE_CORE=ctrace`), or the Python one (`pytrace`) where coverage.py has no C extension. On scikit-learn under Python 3.14, 7,365 of 55,249 tests had been recorded as running; a recording made before this fix under Python 3.14 should be redone.
- **Test impact: a change inside a Cython function no longer runs every test.** Compiled code leaves no Python coverage, so any change to a `.pyx` ran the whole suite. A change made only inside function bodies (read from the file's block structure, on both sides of the diff) now selects as if the Python code running the module had changed: the functions calling into it and the files importing it. Anything else takes the rules for code no test covers, as before: a change that may run at import, a `.pxd` or `.pxi`, or a module another Cython source may `cimport`.
- **Test impact: a change at a test module's top level no longer runs every test.** Importing a test module always imports its own file first, so the import pass counted the module's own top-level lines (its imports, its constants) as code every test depends on: adding an import to one test file ran the whole suite. Those lines now belong to the module's tests, plus the tests of the test modules importing it (per the import graph, as for any code coverage can't see being read). On scikit-learn, 3 of 25 recent PRs went from the full suite to a few tests.
- **Test impact on JVM builds that rewrite their own classes (shadow jars).** A class relocated into a shadow jar runs with different bytes than its compiled file, so its coverage couldn't be read and collection stopped (Kafka's clients module). JaCoCo now also dumps the bytes each class ran as, and such a class is analyzed from those, credited to the module that compiled it; relocation keeps line numbers, so lines stay exact. On Kafka's `clients-integration-tests`: 603 tests recorded.
- **Test impact on JVM builds whose tests compile code while they run.** Classes a test compiles at run time from sources kept as test resources (Kafka's Connect test plugins) are test data; they no longer stop collection as "project classes whose coverage can't be read".
- **Test impact on Gradle builds that set their own test JVM arguments or configure every module from the root.** A build that assigns `jvmArgs = [...]` on its test tasks (Kafka's does) dropped the JaCoCo and Auryn agents, so its tests ran but recorded nothing; the agents now ride on `jvmArgumentProviders`, and failures are ignored again when the task runs. A module without a build file of its own is the folder whose `src/` holds its tests, so its classes under `<module>/build` are found. On Kafka's `raft` module: 842 tests recorded, and a planted quorum bug selects 106, 7 of which fail.
- **Test impact: Jest coverage of transformed code lands on the right lines.** Jest instruments the
  output of a transformer that can't instrument (SWC, as Backstage's CLI uses) and keeps the
  transform's source map in each file's coverage as `inputSourceMap`. Auryn read those positions
  as the file's own, but the generated code has other lines (types and comments are gone), so
  coverage went to the wrong lines and functions: on Backstage, every recorded file was off, and a
  change to a tested function could select no test. Positions now go back through the map first,
  as istanbul-lib-source-maps does (a new dependency-free reader in `auryn.core.sourcemap`); a
  location that doesn't map is left out. Checked on Backstage: each test file's lines now equal
  Jest's own remapped report.
- **Tcl reader (`auryn-tcl`): static `{*}{...}` expansion, `try`/`coroutine`/`fileevent` scripts, quoted `switch` bodies, CRLF continuations, and `walk_concat` trimming (#1092).** Expand static `{*}{...}` lists when extracting commands, track script positions for `coroutine`, `fileevent`, and `try` handlers/variables, scan quoted `switch` branch bodies containing `$`, handle `\r\n` line continuations and `[` comments in the reader, and clamp/trim non-empty fragments in `walk_concat`.
- **Test-impact analysis: `.gitmodules` edge cases, deleted test files, unmeasured type-only modules.** A `.gitmodules` `path` key in any case, or continued with a backslash, still marks a submodule (a comment line or a comment holding the backslash doesn't continue). A deleted `test_x.py`, `x_test.py` or `x_test.go` is recognized as a deleted test by its name, while a deleted fixture under `tests/` still selects its folder's tests. A changed module with only non-callable symbols (an enum, a type) that no coverage run measured and nothing imports now selects its folder's tests, or the whole suite at the top of the repository, instead of nothing.
- Benchmark gate: the graph digest that checks a repeated run builds the same graph now skips `test_secs`. Measured test times differ between runs, so the `tia_collect` stage failed its repeat check on every run.
- `auryn coverage collect`: a temp folder that can't be removed (a process the test run started still writing into it) no longer replaces the run's own outcome with an `OSError` (#1095).
- **Deleting `foo.c` no longer deletes `foo.c.test.c` in a C, C++, Go, Java or Rust delta sync.** A file whose id continued the deleted one's past the separator lost its file-scoped nodes (C statics and macros) until the next full ingest; the delete now keeps every node a present file owns, as the other languages' delta already did.
- **C: a function used as a value is called by the function handing it on.** A thread's entry (`pthread_create(.., worker, ..)`), a callback argument, a handler stored in a struct (`.proc = fn`), `p = fn`, `&fn` and `return fn` had no edge, so the function looked uncalled: a change to it reached none of the code (or tests) that runs it, and test-impact analysis fell back to every test. Each now gives a `CALLS` edge with `resolution: "reference"` at the lines it is named. Only names of project functions count: a parameter, a local or a file-scope variable of that name, or a libc symbol, adds no edge and no placeholder. For test-impact analysis such an edge selects the tests of the function handing it on, but, like an import, does not clear the "no test runs it" flag or skip the folder fallback: handing a function on doesn't show it runs.
- **Resync: deleting a file no longer deletes a sibling whose name continues it.** Removing `foo.c` also deleted `foo.c.test.c`'s functions and types (C, C++, Go, Java, Rust, and the other languages on the same engine): the delete matched every id starting with the removed file's, and `foo.c.test.c`'s continue `foo.c`'s past the separator. It now uses the longest-match ownership rule the read-back already used. Mapping a node to its file is also faster: it probes the id's own prefixes instead of scanning every file.
- **Test-impact analysis: a folder's build or config file also selects the tests that run the folder's code.** `src/Makefile` selected only the tests under `src/` (say C++ unit tests in `src/unit`), missing the suite in `tests/` that runs the server it builds. When the folder holds code a coverage run measured, every test seen running that code is selected too, wherever it lives. Found on Valkey, where adding the unit tests as a runner turned a `src/Makefile` change from "run everything" into "run the unit tests".
- `auryn coverage collect` names the tests that failed (up to 20, then a count), not just how many: each one reruns on every pull request until a recording sees it pass, so a test failing only in the recording environment is now easy to spot.
- **A test suite's own data and helpers select its tests even when the coverage only measures the code under test.** A suite driving a server in another language (Valkey's Tcl tests of a C server) records no coverage of its own tree, so a change to `tests/assets/default.conf` or to a helper the tests start as a process selected nothing. Such a file now climbs to the nearest folder holding tests.
- **Test-impact analysis: code the coverage run never measured is no longer skipped.** A changed function in a file no test was ever seen to run a line of (a test helper running in the test runner's own process while the run measured the application, e.g. Playwright page objects) was only flagged "uncovered" and selected nothing. It now selects, besides the tests of its callers, every test whose file imports it, directly or through other files: imports are complete where calls through an untyped value are not. Code in a file the run did measure that no test entered is still only flagged. A test file run as a whole (Jest, Vitest, Playwright) is now found among a folder's or an importer's tests without a runner test list too.
- **Test-impact analysis: a non-code file among code with no tests in its folder widens to the nearest tests.** A stylesheet or data file the application loads (`app/globals.css`, `pkg/assets/x.json`), its tests kept in `tests/` or `e2e/`, selected nothing: its own folder holds no tests. It now selects the tests of the nearest folder above that has some -- every test when only the repository root does -- as long as the folders it climbs through hold code the tests were seen to run. A file among code no test runs (CI scripts, deployment manifests) still selects nothing. A code file no test was seen to load selects the tests importing it, or, with none (a tool's config), falls back to these folder rules.
- **`tests-for` in a partial clone no longer fails on a change that adds or moves a submodule.** CI checkouts with `--filter=blob:none` read file contents on demand; asked for a submodule's entry, `git cat-file` tried to fetch the submodule's commit from the repository's own remote ("not our ref"), and `tests-for` exited 1 with no answer. A submodule's entry is now never read as a file: the change runs every test, as a dependency change does. A submodule whose path `.gitmodules` quotes (`path = "deps/a b"`) is recognized too.
- **Test-impact analysis for Java: Spring Boot projects collect again.** Coverage collection rejected classes made at run time (Spring's CGLIB proxies such as `App$$SpringCGLIB$$0`, lambdas, ByteBuddy, Hibernate and Mockito subclasses) as project classes whose coverage couldn't be read, so a Spring Boot suite failed to record. They are now left out of that check.
- **Test-impact analysis for Java runs on Windows.** `auryn coverage collect` found no `mvn` there (it is `mvn.cmd`); it now finds the build tool on the runner's own `PATH`, and the `mvnw.cmd` / `gradlew.bat` wrappers. A project with `gradlew.bat` beside a `pom.xml` counts as Gradle.
- **`auryn quickstart` opens the viewer as soon as the graph is built.** It used to compute every embedding first, which on a mid-size repo kept the viewer closed for minutes. The vector pass now runs on a thread of the quickstart process, the only one that can reach its embedded database, while the viewer serves. Until it finishes, the viewer's semantic search returns keyword matches; stopping the viewer stops the pass, and the next run embeds what is left.
- **`auryn quickstart PATH` no longer rebuilds an unchanged repository each time it is reopened.** Its graph file lives in `PATH/.auryn/`, and when the repository doesn't gitignore that folder, the file was part of the content hash a re-ingest compares to decide whether anything changed. Each run rewrote the graph, so the next run parsed, deep-analyzed and embedded every file again. Auryn's own `.auryn/` folder at the repository root is now skipped like `.git`, in a git working tree and in a plain directory, and incremental resyncs don't report its files as changed; a `.auryn/` folder deeper in the tree is still ingested.
- **Python: calls late in a long method keep their `CALLS` edges.** Jedi stops inferring inside a
  function once it has inferred 300 nodes there, and counts for the life of a Script. The deep pass
  asks all of a file's queries on one Script, so a method the file asks about a lot ran out part
  way through: every later call in it, a plain `self._helper()` included, got no answer and no
  edge, and the callee could look like code nothing calls. Each query now starts with a full
  budget, as it would on its own Script; what the Script already inferred stays cached.
- **The MCP server works with mcp 2.2 and later**, whose fixes cover advisories in the SDK's OAuth and HTTP clients and its StreamableHTTP sessions (none reached Auryn's stdio server). Since mcp 2.1 an exception in a tool reached the agent as a bare "Error executing tool X", so Auryn capped mcp below 2.1 to keep its errors readable. Tool errors now go out as the SDK's `ToolError`, which mcp passes through on every version: the agent still reads "no symbol ... try locate(...)" or FalkorDB's Cypher syntax error. An unexpected failure keeps its type in the message and its traceback in the server log (#1065).
- Auto-install now recognizes every file type the language plugins read: `.mts` and `.cts` (TypeScript), `.ipp`, `.tpp` and `.inl` (C++), and `.cshtml` (C#) were missing from the catalog, so a repository with only those files never got its plugin. A test now checks that the catalog covers each plugin's file types.
- Test-impact analysis no longer fetches a missing commit's whole history to check that it exists. In a partial clone (what CI's `--filter=blob:none` fetches make), git fetched it on the spot; a missing coverage commit then looked present, and the check took seconds.
- `tests-for` no longer misses tests when the coverage is older than the change's base: a pull request pushed while the main branch's last commit is still being recorded, or a branch rebased onto newer commits. The graph now remembers the commit its coverage was recorded at (`coverage collect` stamps it after a whole-suite run on a clean checkout, and moves it on after a `--tests ... --since COMMIT` run of the tests the changes since that commit need), and `tests-for` diffs from that commit instead of `--base`. A commit the clone doesn't have runs every test (`run_all_reason` says why). `tests-for --json` reports `diffed_from` and `run_all_reason`; `graph info` reports `coverage_commit`.
- **Test selection: a Python function whose signature spans several lines no longer runs every test when it changes.** Python evaluates decorators and default values when the module is imported, so coverage shows those signature lines as import-time code. `auryn coverage collect` credited them to the function, which then looked like code every test depends on, and any edit to it ran the whole suite. A function's header now counts as its module's code, as its `def` line already did. On GraphRAG-SDK's last 23 merged PRs, the PRs that ran the whole suite went from 13 to 3, and the test time saved from 43% to 70%. A whole-suite `coverage collect` now recomputes the flags it sets for import-time code, rather than only adding to them. Flags set by `coverage ingest --order-check` stay, and so do flags an earlier version set, whose origin isn't recorded. Re-record coverage into a fresh graph to drop those; the auryn-test-impact action does this by starting a new cache entry.
- **Go call-site evidence:** retain and combine line numbers for calls from multiple `init` declarations in the same file. Shared caller IDs spanning multiple files still omit ambiguous line numbers (#971).

- **`auryn coverage collect` no longer hangs in CI.** The project's tests ran with the job's own
  Auryn settings: under the action's pinned graph (`AURYN_GRAPH`), every sync lock is one lock,
  and a test taking two repos' locks waited for ever on itself. The tests now run without
  `AURYN_*`, unless the runner's `env` in `.auryn/tests.toml` sets them. Every command the
  collector runs writes its output to files instead of pipes, in a process group of its own: a
  server or worker pool a test leaves running no longer holds the run up, and is stopped when the
  command ends, runs out of time or the collector is interrupted (Ctrl-C stops the commands
  running in parallel too).
- **A capped answer no longer hides part of the result.**
  - `impact` (CLI, MCP `impact_of_diff`) always walks the whole blast radius. Before, its totals,
    endpoints, tests and cross-service consumers covered only the first 500 affected nodes, so
    `--fail-on cross-service` could pass a change that reached another service.
  - Only the `affected` list is paged: `--limit`/`--offset` (MCP `limit`/`offset`), with `0` for all.
  - `run_cypher` (MCP and the viewer) takes `limit` and `offset` too; it was fixed at 1,000 rows.
  - Every paged answer returns `next_offset`, where the next page starts.
  - A `run_cypher` page is `limit` result rows: the edges those rows hold and the nodes they join, not every
    edge each time; `next_offset` counts rows.
  - Both lift the server's `RESULTSET_SIZE` cap (a restart puts its 10,000 default back); a connection that
    can't lift it gets `truncated` and `server_capped` when a read reaches the cap, never a silent cut.
  - A negative or boolean `limit`/`offset` is refused, on an empty diff too.
  - Measured coverage (`tests_covering_by_symbol`) is per changed symbol, so it is not paged; the MCP
    tool's `tests_per_symbol` cap still trims its ids.
- **Git resync hooks keep working after the Python that installed them is gone (#874).** The hook
  ran the interpreter recorded at ingest. Under the Claude Code plugin's uvx launcher that is a uv
  cache path, so after a cache clean or a reinstall every commit's resync failed, and its output
  went to /dev/null. The hook now falls back to `auryn` on PATH when the recorded interpreter is
  missing, and a failed resync is appended to `resync.log` under Auryn's run directory. `auryn mcp`
  also re-points the hooks of commit-triggered repos to its own interpreter on start, in the
  background; the user's own hook lines are kept. Hooks are now written through a temp file
  renamed over them, so two servers starting together can't drop those lines. A hook holding a second Auryn block (an older one, or a
  duplicate) is rewritten to one, and the refresh never sweeps the shared hooks a registered sibling
  worktree still runs.
- **Go: a call on a typed package-level var gets its CALLS edge.** `client.Do(req)` on `var client *http.Client` (or `nc.Publish(...)` on `var nc *nats.Conn`, `store.Put()` on `var store *Store`) got no edge, not even an `extern://go/...` placeholder. The fast pass now types a receiver by the explicitly typed package vars of the function's own file (a sibling file's var is not used, so an incremental resync resolves exactly as a full ingest). A local, a named result, a nested-function parameter or a local type of the same name shadows the var; the var shadows a same-named receiver field.
- **Go: a call into a versioned module (`chi/v5`, `yaml.v3`, `go-redis/v9`, `nats.go`) gets its CALLS edge.** A non-aliased import was keyed only by its last path segment (`v5`), but Go code writes the package name (`chi.NewRouter()`), so the call got no `extern://go/...` placeholder and no cross-repo linkage. The import is now also keyed by the name Go tooling assumes (goimports' rule), a weaker key than an alias, a last segment, or the real clause name of an imported project package. A local value that shadows an import's name (`yaml := load(); yaml.Decode()`) is no longer dispatched as a package call.
- **A fastembed model outside Auryn's 6-model table gets its real vector size.** `AURYN_EMBED_MODEL=BAAI/bge-large-en-v1.5` (1024 dimensions) built a 768-dimension index, because any model not in the table was assumed to be 768. The size now comes from fastembed's registry, on first use.
- **The PostToolUse hook's related search embeds with the configured model.** With `AURYN_HOOK_VECTOR=1`, it built its embedder with the default model even when `AURYN_EMBED_MODEL` picked another one, so on a graph embedded with that model its vector half found nothing.
- **`coverage collect` records import-time coverage again when the project's pytest addopts turn on pytest-xdist** (`-n auto --dist loadgroup`, as Auryn's own do). The pass that records what each test module's import runs left that distribution on, so pytest-cov set up for workers that never started and recorded nothing: code run at import counted for every test. Tests were never missed, but a change to such code selected more tests than needed.
- **A trace of ORM-backed code names its tables.** `trace_entrypoint` (behind `ask`'s trace answers) collected tables only from `READS`/`WRITES` edges, so SQLAlchemy code that builds `Order` and `Payment` rows reported none. It now returns `tables_mapped`: every table an ORM model in the call closure maps to (constructed, or one of its methods called). It is a separate list because `MAPS_TO` says which table a model stands for, not whether the code reads or writes it.
- **`impact_of_diff` maps a diff to the symbols it really changed** (MCP tool, `auryn impact`, the post-edit hook). Only the `+`/`-` lines count, so a plain `git diff` no longer reports the function above the change through its context lines. A change inside a method maps to that method, not its class, in every language whose ingestor records line spans (a field or class-declaration change still maps to the class); C# indexed without Roslyn has no line spans, so its files are reported as unmapped. A diff path taken above the repo (`payments-lib/src/x.py`) maps to that repo's file only. A caller that ran git prefers the project indexed from that folder, and once a project is known to come from it, a path only other repos hold stays unmapped; otherwise a path two projects share is mapped in each and flagged. Endpoints are reported once per route, by the handler's declared name. C++/PHP `.`-separated ids no longer make every class its own cross-service consumer.
- **Go: a local binding shadows a generic call only where it is in scope.** `F[T]()` is no longer dropped because a value named `F` is declared later in the function or in a sibling block or closure; the body is walked in source order with block scopes (#1003). The walk keeps its own stack, so a very deep generated expression can't hit Python's recursion limit, and calls inside a `for a[i()] = range` / `case a[i()] = <-ch` target are kept.
- **An explicit `--host` gets the schema-upgrade notice for its own DB** (#1027). Once this machine's stamp was current, a command aimed at another database with `--host` never read that database's graphs, so a graph there built under an older schema got no notice. The `--host` check now always reads that database's graphs; the configured backend still skips the read once its stamp is current.
- **A local FalkorDB daemon that times out starting is stopped, with its redis-server** (#1006). The daemon now publishes its record while it is still starting -- marked `starting`, with the redis-server's pid as soon as falkordb-lite has spawned it -- so a timed-out `ensure_server`, or `auryn stop`, terminates both processes instead of leaving them running unrecorded (where the next start could spawn a second server on the same store). The record is written atomically.
- **`locate` takes `kind` in any case and says when the graph has no such kind.** `kind="function"`
  finds Functions; a system label (`Entity`, `Embeddable`) or a kind the graph holds no nodes of
  finds nothing and answers with the kinds it does hold, instead of matching every node or coming
  back silently empty. `format="json"` now ranks its matches exactly as the text answer does (one
  shared ranking: real definitions before `extern://` placeholders, then exact, prefix, substring)
  before `limit` applies, so `limit` no longer drops an exact match stored after longer names. The viewer search box and the
  PostToolUse enrich hook (`search_nodes`) rank the same way: exact, then prefix, then substring.
- **Rust: a resync links an untouched caller to a function or method added in another file.** `bag.frob()`, `Bag::frob()`, `self.frob()`, a bare `fresh()` and a call on a receiver of unknown type left no trace when nothing matched, so adding the callee elsewhere didn't re-resolve them until the caller's own file changed. The caller now records the name it looked for. An existing graph gets the records as its files change.
- **Rust symbols are found by their path, `MvccGraph::commit`.** Rust types, functions and methods had no `qualified_name`, so a lookup by owner found nothing and a common method name listed candidates that all read `commit`. They now carry the path Rust code writes (`crate::module::Type::method`), and text answers show the owner: `MvccGraph::commit`. In every language, `locate` also matches a name with its owner in front (`Store.save`), prints the id where the name alone names several symbols, and no longer tells you to pass ids it didn't print; an ambiguous answer offers `qualified_name` only where retrying with it works. An existing graph gets the names as its files change, or all at once with `auryn forget --keep-registration` then `auryn sync` (this drops recorded test coverage: run `auryn coverage collect` and `ingest` again if you use it); the renamed Rust symbols are embedded again.
- **Rust: a call is no longer linked to a method its caller can't call.** A method call on a receiver of unknown type goes to the project's only method of that name and argument count, even a private one in another module: every `node.data()` on another crate's type was linked to one private `data`. Methods the caller can't reach (private, `pub(super)`, `pub(in path)`) no longer count (between targets of one package and through `#[path]` modules, where file paths don't tell the module tree, nothing is ruled out; a trait's methods count wherever the call is, since the filter doesn't read a trait's visibility), so a private namesake doesn't make a call ambiguous either. A changed visibility re-resolves untouched callers on resync. In an existing graph a restricted method keeps counting until its file is next re-read; `auryn forget --keep-registration` then `auryn sync` applies the rule at once.
- **Go: a function or method is found by the name Go code writes (`mfs.NewRoot`, `mfs.Root.Flush`).** A Go function or method node had no `qualified_name` (types did), so `related(node_id="dspinner.New")` and `ask("who calls mfs.NewRoot")` matched nothing. Go functions and methods now carry `qualified_name` = `<package clause>.<name>` (methods `<package>.<Type>.<name>`), so the exact qualified-name lookup finds them; `Root.Flush` matches by suffix, two packages sharing a name stay ambiguous, and a bare name is unchanged. An existing Go graph gets the names as its files change (ingesting an unchanged repo again skips it, since its commit is already in the graph); to name them all at once, run `auryn forget --keep-registration` on the repo (same connection flags; it drops the repo's graph, embeddings included, but keeps its registration and filters), then `auryn sync` it.
- **Embedding no longer holds a repo's sync lock (#910).** `auryn sync`, `auryn ingest dir`, the MCP `index_repository` tool and the deepen daemon's replay ran the post-ingest vector pass while holding the per-repo sync lock. That pass runs inline on an explicit `--host` and can take minutes, so a commit hook's or the save watcher's resync, or a follow-up `--deep` pass, waited for the whole embed (once deadlocking a deep pass behind a 24k-node embed). The vector pass now runs right after the lock is released (`ingest_directory(defer_embed=True)` + `embed_after_ingest`) -- or, with `--deep background`, as before only once that deep pass has finished writing; the lexical index is still built under the lock. Only the timing changes: the ingest keeps the caller's embed mode, so an explicit `--host` still keeps the git-info sync in-process and a queued deepen replay still embeds the nodes it changes.
- **A removed HTTP call no longer stays in the graph after a resync.** Deleting an outbound call
  (`fetch`, `$.get`, `requests.get`, `http.Get`, a C# `HttpClient` call) left its `CALLS_API` edge,
  and the `INVOKES` edge the HTTP stitch builds from it, so `who_calls`/`impact_of` still crossed
  into the handler. The full-recompute diff now owns `CALLS_API` edges into `extern://http/`, and the
  TypeScript, Python and Go delta resyncs claim the same edges (one shared rule in core, so a GraphQL
  operation's `CALLS_API`, which the GraphQL hook owns, is left to the hook). The HTTP stitch
  also collects orphaned endpoints before it re-resolves, so an endpoint whose last caller is gone
  is removed; an endpoint an Ingress routes to (with or without a backend) is kept, and a handler
  that both declares a route and matches it by MVC convention keeps its declared edge. A delta resync
  now checks that a placeholder or endpoint has no referrer in the same statement that deletes it, so
  another repo's concurrent resync can't lose a reference it just added.
- **Go: a method call into another module of the same repo gets its `CALLS` edge (#978).** scip-go indexes each Go module on its own, so in a repo with several modules (a `go.work` workspace, or Kubernetes' `staging/src/k8s.io/*`) a call from one module into another was external in the caller's index. A plain `pkg.F()` call kept its fast edge, but a method call the fast pass can't resolve by name (`pod.ObjectMeta.SetAnnotations()`, `f().M()`, `pkg.Var.M()`) got no edge, and an `IMPLEMENTS` edge between modules was missing too. Each module now keeps its unresolved calls to project callable names, and after all modules are indexed they are resolved against the other modules' definitions (symbols matched without their version). A symbol that two modules define, or that a module defines but can't pin or locate, resolves nowhere, and a call that resolves nowhere keeps its fast edge even when a same-named call of the same function did resolve. Each index is still parsed once. On Kubernetes (measured on an earlier revision of this change, which also resolved calls to symbols now left unresolved), missing calls between modules went from 38% to 6%.
- **Callers of a method include calls made through its interface or base method.** `related(direction="in", edge_types=["CALLS"])` only followed edges into the method itself, but a call written against an interface (`this.fileService.readFile()`, typed `IFileService`) lands on the interface method. Callers now also include the callers of the same-named method on any type the owner implements or extends (and Go's method-level `IMPLEMENTS`), marked `via_dispatch` when the plain call walk doesn't reach them (direct callers come first under `limit`). The interface hop does not use up a level, constructors are never dispatched (by their constructor/initializer kind; by name only for Python's `__init__`/`__new__` and Ruby's `initialize`, which carry no kind), an overloaded base method dispatches only to the same parameter count (in Java, C# and Kotlin, whose overrides keep the base's parameter list, any base method does), and a sibling override's `super.m()` call (a same-named method of a subtype calling the base method) is not counted. On VS Code, `FileService.readFile` went from 4 callers to 276.
- **A commit resyncs the worktree it was made in.** Linked worktrees of a repo share its git hooks, and the hook named the worktree ingested last, so a commit in any other one resynced that one (and `git worktree add` did too). The hooks now run `auryn sync --if-registered .`, which resyncs only what is registered with the `commit` trigger in the committing work tree (a worktree nobody ingested gets no graph), runs every target even if one fails, and skips a registered folder that was deleted. `forget` keeps the hooks while another registered worktree still runs them (checking every hooks directory it cleans, including the shared `.git/hooks` of a worktree with its own `core.hooksPath`), and rewrites a kept pre-upgrade block so it can't rebuild the forgotten graph; a kept hook it can't rewrite, or a block it can't remove, stops `forget` before anything is deleted. Hooks written by older versions switch to the new form on the next `auryn ingest` of any worktree.
- **`auryn stop` and `uninstall` stop the background deepen and embed daemons, and a daemon left over from a wiped `AURYN_HOME` steps aside.** Both daemons reconnect through `ensure_server()`, so one left running started the local FalkorDB again for its next queued request; they now stop first (deepen, then embed, then the server), and `auryn stop` reports a daemon still finishing a request as such rather than as stopped. Deleting `AURYN_HOME` under a live daemon deleted its lock file, so the next ingest could start a second daemon on the same queue and both kept draining it (two embed passes over one graph); the old daemon now exits between requests once the file at its lock path is gone or replaced, and removes the pidfile only while it still names itself, as `auryn stop` does.
- **The background deep pass keeps the dependency setting of the ingest that queued it.** The deepen
  daemon replays each request as a full ingest under its own environment, which it inherits from the
  ingest that started it. So `--include-deps` / `--no-include-deps` could be undone (or a plain
  ingest's default overridden) by a daemon started earlier with another setting, and dependency
  directories (`vendor/`, `node_modules/`, ...) were kept or dropped against the request. The request
  now carries the producer's setting, and the replay uses exactly that -- or none, so the config default
  applies -- then restores the daemon's own.
- **Answers name the file that defines a symbol, not a sibling file of its package.** (#911) A Java, Go or
  Rust method or function that stores no file of its own got its file from the first container the
  lookup returned, often another file of the same package or module, so `ask`, `locate`, `who_calls`
  and `callees` printed the right line next to the wrong file. The nearest container now wins.
- **A session in a folder of repos that share one graph gets that graph** (#900). An agent started in
  a plain folder above several repos ingested with the same `--graph-name` (a multi-repo workspace)
  used to get no graph: `auryn mcp` opened an empty `<folder>-<hash>` graph and the SessionStart hook
  and grep nudge stayed silent. Now such a folder resolves to the graph of the registered repos below
  it, when at least two lie below and all share one named graph; repos in different or default
  graphs still give no graph, and a session inside a repo keeps that repo's own registration.
- **`search_code` embeds the query with the configured model.** The MCP server built its query
  embedder with the default model even when `AURYN_EMBED_MODEL` chose another for indexing (as
  `auryn embed`, the auto-embed pass and the viewer already honor). On a graph embedded with a
  model of another dimension, `mode="semantic"` returned nothing and `hybrid` fell back to the
  full-text index alone, with no error.
- **Agent skill: two wrong statements in the workflow.** It said names work wherever an id is
  asked for, but `get_entities` takes ids only (a name comes back in `missing`); only `related`
  and `path_between` take a name. It also didn't say `path_between` searches at most `max_depth`
  hops (default 8) and, unless `directed=false`, only from the first node to the second, so a longer
  or reversed chain came back with no path and could be reported as "no path exists".
- **TypeScript: an ESM import of `./x.js` resolves to `x.ts`.** ESM-style projects (NodeNext, VS Code) name the emitted file in an import, and the resolver appended extensions to it (`x.js.ts`), so these imports reached no module. When no `x.js` file exists in the project, a `.js` specifier now maps back to `x.ts` / `x.tsx` / `x.d.ts` and a `.jsx` one to `x.tsx` / `x.d.ts`, as TypeScript does; an existing `x.js` still wins.
- **Auryn no longer imports Python files from the repository it works in.** `python -m` puts the working folder first on Python's import path, and Auryn starts its processes that way inside your repository: the MCP server, the git-hook and watcher resyncs, the embed and deepen workers, `git-info` and the pip auto-install. A repository with its own top-level `click.py`, `pydantic/` or `fastembed.py` was imported in place of Auryn's dependency, which crashed Auryn or ran that file. Every such start now passes `-P`, so Python no longer adds the working folder to the import path on its own (a `PYTHONPATH` you set yourself still applies). Existing setups keep the old command until refreshed: run `auryn install` again for the MCP server and agent hooks, index each repository again for its git hooks, and restart a running watcher (`auryn watch --stop`, then `auryn watch`).
- **TypeScript: functions inside a `namespace` are extracted.** The parser skipped `namespace N { ... }` bodies, so their functions, classes and nested namespaces (VS Code's `Event.any`, `ThemeIcon.asClassName`) had no nodes. They are now extracted like top-level declarations; ambient `declare` blocks stay skipped. A member's id carries its namespace path (`a.ts.func.Range.from(value)`, `a.ts.class.Ev.Inner.C`) and the node a `namespace` property, while `name` stays simple, so `Range.from` and `Position.from` in one file are two nodes. A bare name reaches a namespace member only from inside that namespace (nested ones walk outward), so module-scope `parseInt(...)` never links to a private `Hidden.parseInt`. Parse cache v10.
- **TypeScript: `new X()` reaches X's constructor in the deep pass.** scip-typescript names a constructor `<constructor>` and the fast pass names it `constructor`, so no `new X()` matched a constructor and the deep pass counted every one as external (0 resolved constructor calls). The deep pass now maps the SCIP name to the fast-pass name. On VS Code, 18,779 calls now resolve to a constructor (was 0). A wrong fast-pass constructor guess is now retired too: `import {Real as Foo}` beside an unrelated project class `Foo` no longer keeps an edge to that `Foo`'s constructor beside the deep edge to `Real`'s.
- **TypeScript: `extends X` / `implements X` follow the file's import when several modules declare X.** Base types were looked up by unique name only, so a common base (`extends Disposable`, declared by 10 classes in VS Code) got no `EXTENDS` edge. A base is now the type of that name in the same file, else the one the file imports, else the project's only one. A renamed import (`{ Real as Base }`) resolves by its exported name, `implements` picks the interface of a merged `class X` + `interface X`, and a qualified base (`extends mod.Base`, `Outer.Nested`) or a mixin call gets no edge instead of one to the qualifier's class. A renamed import from a package (`{ Real as Base } from "pkg"`) gets no edge rather than one to a project class `Real` or `Base`.
- **TypeScript: `super(...)` and `super.m()` calls reach the base class.** The parser ignored `super` callees, and scip-typescript records no occurrence for `super(...)`, so every subclass constructor lost its call to the base constructor. Both are now recorded and resolve to the base class found through the file's import. Parse cache v11. A `super` call with no matching method on the direct base, or one inside a class or object method nested in the caller, gets no edge rather than a by-name guess. The deep pass keeps the `super(...)` edge even when the same constructor makes a `new X()` call it resolves. `super.m()` and `this.m()` in a static method reach a static `m`, in an instance method an instance `m`.
- **`auryn forget --project P` in a shared graph leaves nothing of the repo behind.** It used to delete only the `<lang>://P/` id range. It now also deletes the ids that continue the project with `.` (PL/SQL tables, C++/Rust top-level items; a nested project such as `P.v2` is kept), reclaims the placeholders, framework routes, topics and HTTP endpoints only that repo used, and re-runs the post hooks so INVOKES edges and endpoint `resolved` flags match the remaining repos. `forget --graph G --project P` now removes the repo's registration and resync trigger even when it was indexed without `--project-name` (always the case through the MCP index tools), and a local `ingest repo` records the project name the graph holds. The HTTP stitch now collects an endpoint whose last caller is gone; an endpoint a k8s Ingress still routes to stays.
- **No false "schema changed" warning on a fresh machine.** A shared graph now carries the
  schema version it was built under, and an ingest warns only when *that graph* is older,
  naming it. Before, the check used the machine's own stamp, so every fresh CI runner warned
  that the shared graph might be stale.
- **Rust: `super` in a file loaded with `#[path]` uses the declaring module.** Calls and
  type dependencies follow the parent's receiver type or alias even when a different
  module defines the same name; an ambiguous parent binding (cfg alternatives, two loaders)
  abstains, and a name the parent only re-exports reads as its `crate::` spelling would.
  Incremental sync revisits the file when changes in the parent make a previously ambiguous
  type unique.
- **Rust calls on `self.field` use the field's type when a parameter shares its name.** Calls on
  the field and parameter keep their own targets and call-site lines.
- `auryn sync` and its commit/save triggers now retain the file filters and dependency
  policy recorded at ingest. Older registrations still use the current defaults.
- **Rust: items in file modules are scoped under their module, so same-named functions in different files are separate nodes (#860).** A file's items hung off its crate root (`rust://p/crate/lib.graph.fn.register(...)`) whatever module the file was, so the 13 `fn register(&mut Functions)` under FalkorDB's `runtime/functions/` became one node with one body, one line span and every caller of all 13. A file's scope now follows the standard Cargo layout (`src/runtime/functions/agg.rs` is `{crate}/module/runtime.functions.agg`; `lib.rs`, `main.rs`, `src/bin/x.rs` and an unconventional flat file stay at the crate root), in the fast pass, the incremental resync and the SCIP join alike. With items apart, a name picks among same-named candidates by the module it is read from: the caller's own, the one a `use` or a written path names (`crate::`, `self::`, `super::`, relative, or a 2015-edition crate-relative `use`), then its glob imports (`use super::*`); an `impl` binds its `Self` the same way (`impl crate::a::Cfg` in `b` extends `a`'s), and a method body reads names from its impl block's module, not its type's. A written path resolves by that path wherever it names a type -- a parameter, field or alias type, a typed receiver, an implemented trait or a supertrait (`impl crate::a::T for X` in `b` implements `a`'s `T`, not `b`'s) -- and only a bare name prefers the caller's module (a path into `std`/`core`/`alloc`, written or through a `use`, names no project type: `fmt::Result` no longer depends on a project `Result`); a field-typed receiver (`self.child.load()`) and an alias's target (`use crate::z::Cfg; type Pool = Cfg;`) read their types where they are declared, through that module's imports. A `#[path = "actual.rs"] mod logical;` file keeps its path-derived module (`actual`), and `logical::f()` reaches its items. A name none of those decide keeps the old id-order pick, and a resync re-resolves an untouched referrer when a new same-named definition could take it over. On ripgrep, functions/methods defined by more than one file drop from 49 (126 definitions) to 3 (an unconventional `crates/core` layout); on clap from 65 (271) to 0; on ripgrep ~470 `CALLS` edges that bound a call to a same-named item in another crate are gone, and ~350 now reach the caller's own crate's item. A resync that retargets a `#[path]` module also re-decides an untouched methodless or inherent `impl` and a struct field that name an item through it. Ids change for every item in a file module, so the graph schema version is now 2. **Existing Rust graphs are not rebuilt automatically:** ingesting an unchanged repo again keeps its old ids, so run `auryn forget` on the repo (same connection flags; `--project <name>` in a graph shared by several repos; it drops that repo's graph, embeddings included), then ingest it again. The first ingest or sync after the upgrade names each graph that needs this, once. This replaces the #851 upgrade step, which deleted and re-ingested every local graph: Auryn no longer deletes a graph on its own (a rebuild can't know a remote-URI project or the filters an ingest used), and only a graph holding a language the bump changed is named (each bump lists its languages; this one, Rust). A repo's registration now records the `--include-dir/--exclude-dir/--include-ext/--exclude-ext` filters and dependency policy its last ingest used.
- **A type's search vector follows its members.** Adding or removing a method, field or property
  -- including deleting the member or the file that declares it (a Go method, a Rust `impl` file, a
  Swift extension) -- now sends the owning type back to the embed worker, even when the type's own
  text is unchanged. Other types keep their vectors (#1007).
- **Go deep calls:** Retain calls with explicit type arguments declared in another file of the same package.
- **MCP: `locate` with `format="json"` honors `include_tests` (#1013).** The JSON answer ignored the flag, so test symbols came back even when hidden, and a page of test matches could push the production definition past `limit`. Tests are now dropped before the limit applies, by the same classification as the text answer: one shared helper reads each symbol's file (its own, else its container's, so a TypeScript property or a parameter in `foo.test.ts` counts; parameters now inherit their callable's file through `HAS_PARAMETER`, so the text answer also lists them under that file instead of "(no file)") and classifies the full path and qualified name before the reply trims them. Both answers also share one read loop: when the first read of name matches is full and every match is a test, they read on (keyset pages, at most 5 reads) instead of answering empty; a partial answer stands, with its "N in tests hidden" note. If that cap is reached with every match read a test, the answer says so (JSON `hint`, a note in the text header) rather than looking like an exhaustive miss, so a production symbol behind 100+ test matches is found on the text answer too. The usual one-read case costs the same as before, and with `include_tests=true` the JSON query is unchanged.
- Python ingestion now writes the root package node for a checkout with a top-level
  `__init__.py`, preserving its function, import, and call relationships. `from . import name`
  imports the root package and binds calls to its members (the jedi engine also follows the root's
  re-exports to their definitions), and an incremental resync matches a full ingest when a member
  is added or removed.
- **Go deep pass keeps `F[Widget]()` when `Widget` is declared in another file of the package (#1003).**
  The parser knows only its own file's types, so it left this call without a call site and the deep
  pass dropped scip-go's edge. The site is now kept when the package declares the type. The fast pass
  is unchanged and still adds no edge for these calls.
- **Skipped edges name their missing endpoints.** A batch that drops edges (of any type) for a
  missing endpoint keeps its aggregate warning and samples up to five rows whose endpoints are
  still missing on a follow-up check. The diagnostic names the endpoints, which side is missing,
  and the source's file when available. The check runs only after a batch comes up short.
- **MCP: a lexical `search_code` miss says why it came back empty (#1011).** An empty
  `mode="lexical"` answer told the agent to run `auryn embed`, which the lexical index doesn't
  need. A miss now reads the full-text index's status once and says which case it is: no keyword
  matches (try other keywords, or `locate()`), no lexical index (re-run `index_repository()`), or
  the index is still building (retry shortly). A query error on a ready index is reported as an
  error, not a miss. A hit costs nothing extra; a miss costs one `db.indexes()` read (~0.4 ms on a
  50k-node graph). Hybrid and semantic answers are unchanged.
- Refresh a type’s search embedding when a method, field, or property is linked or unlinked.
- **The local database starts again when its store is large.** A store that takes more than 5s to
  load (a 400 MB store takes ~18s) made every start fail: redis-py 8 lowered
  its default socket timeout to 5s, and the server is silent while FalkorDB decodes a graph. The
  CLI, the MCP server and the viewer all failed with "local FalkorDB daemon exited early". The
  bundled server's client now waits the load out.
- **MCP: the 'fast depth' note names only the projects an answer comes from (#967).** A repo ingested as several language projects (`go://moby` deep, `ts://moby` still fast) had every answer, including a fully-deep Go one, carry the TypeScript project's "may be missing deep-only edges" warning. The note is now scoped to the Projects that own an id in the result, on both the JSON and the compact-text paths (every node a compact answer read counts, even ones the budget cut to "+N more"), and it lists their `project_ids`. The before/after re-check around the read is kept, so a deep pass landing or a resync downgrading a project mid-call still errs toward warning. An answer with no language-qualified ids keeps the unscoped note.
- **Go: calls with explicit type arguments get their `CALLS` edge (#970).** tree-sitter parses `sets.New[string]()`, `Empty[T]()` and `fetch[K, V](ctx, cc)` as a call over an index expression, so they recorded no call and no call site and lost both the name-pass and the deep (scip-go) edge. An indexed callee now counts as a generic call only with evidence: a known type or type parameter in the brackets (grouped `[K, V any]` and a generic receiver's parameters included), or several bracketed arguments, and a callee that is not a local value or an imported package's selector. Invoking an indexed value (`handlers[i]()`, `r.GET[0](...)`) still gets no edge and no route.
- **Python: the deep pass no longer depends on the order Jedi lists candidates in (#933).** Jedi's per-process caches can reorder the definitions it returns, so taking the first one made `CALLS` edges and inferred types differ between runs and between process-pool batch layouts (10-40 edges on click and werkzeug), and a full ingest could differ from a resync. A call whose candidates name different callees (`text.endswith` on `str | bytes`, `x.run()` with `x` an `A | B`) now binds none of them and falls back to the ast rules, instead of guessing; one callee defined in several places binds the project's copy, then a fixed order. A position Jedi infers several types for records them all, sorted (`NoneType | str`). Single-process and parallel paths share the same rule.
- **Symbol lookups that hit the 50-row cap are never answered as unique (#990).** `find_symbol` returns at most 50 rows per name, and a single survivor of narrowing (one callable among the rows) was taken as the only match, so `related`/`who_calls`-style tools and `compact` answers could confidently pick one `save` while another sat past the cap. A capped lookup now always returns the candidate list ("matches at least 50 symbols"), in `compact.resolve` and the MCP name resolution alike, as `ask` already did; calling again with a candidate's id resolves it.
- **Python: a call through a module-level alias reaches the real function.** A re-export by assignment (`execute = utils.execute` in neutron's `agent/common/utils.py`) stopped Jedi's `goto` at the assignment, so `utils.execute(...)` got no `CALLS` edge. The deep pass now binds such a call where a direct call to the alias's right-hand side would (so a decorated function, or a project alias of a stdlib name, gets the same edge as calling it directly), only when the alias is `name = dotted.name` or a plain `name = other` (`run = real`, `start = _impl`) at module scope in a project file with a single value, through a chain of up to four such aliases. Locals, `self.x` callbacks, branch-dependent aliases and the stdlib's own aliases are left as before, so they never get a guessed edge.
- **Python: the deep pass no longer drops edges when Jedi processes share a cold cache.** parso writes its on-disk parse cache in place, so one Jedi process (a pool worker, or an editor's language server) could read a typeshed stub's cache file while another was still writing it. The read raised `EOFError`, and the call being resolved silently lost its `CALLS` edge, so which edges went missing depended on timing (seen as a flaky CI test on a fresh runner). An unreadable cache file is now a cache miss and parso parses the source again.
- **Python: `@mock.patch(...)` test decorators are no longer read as HTTP PATCH endpoints.** The route parser took any verb-named attribute call as a route, so `@mock.patch("nova.utils.execute")` became an `APIEndpoint` `PATCH nova.utils.execute`, and an OpenStack graph got hundreds of them. A verb decorator called directly on a test double (`mock`, `unittest.mock`, `mocker`, `respx`, `respx_mock`, `requests_mock`, `httpx_mock`, or a `self.` or `cls.` attribute with one of those names) is skipped, and a dotted Python name like `"pkg.mod.func"` is not taken as a `PATCH` route path. Names match whole, and only the immediate receiver counts, so `mock_app.get`, `api_mock.get`, `mock.router.get` and `api.mock.get` keep their routes, as does a path without a leading slash (`"{item_id}"`, `"items.json"` on a non-PATCH verb) that a router prefix completes.
- **Lean: imports are per Lake project (#979).** Two Lake projects in one repository may each have a
  module `Main`; binding used one import set for both, so one project's `Main` could see what only the other
  imported. Visibility is now keyed by (Lake project, module), an `import` resolves within the importer's own
  project first, and a resync reads each file's own imports. Also: a `srcDir` starting with a dot
  (`.src`) keeps it, and a Lean type's embedding keeps its parameters and result type
  (`inductive Box {α : Type} : Type`), not just its name.

- **Large ingests and resyncs no longer time out on a list lookup, and a failure is no longer silent
  (#975).** On newer FalkorDB engines (`edge`, and the one falkordblite bundles, i.e. the default
  local backend), `WHERE n.key IN $list` costs about keys × rows even on an indexed property. The
  cross-repo linkage lookup sends one key per symbol the ingest touched. On 7 Python repos (about
  7.6k files) one such query took 5 s and timed out the whole Python pass at the 1 s default; a
  300-commit Django resync hit 2.4 s. The same query takes about 45 ms on FalkorDB 4.22.
  - Every lookup whose list can grow with the repo now goes through one helper,
    `ro_rows_chunked`, which splits the list into 2,000-key slices and runs them in parallel over
    up to 8 pooled connections. On 80k keys: 7.2 s as one query, 81 ms chunked.
  - Covered: the linkage lookups, the resync engine, every language's resync index reads (which
    sent every file id in the project even for a one-file edit), the GraphQL, HTTP and gRPC
    stitches, C# endpoint resync, impact, git tags and the viewer's Expand All.
  - `NOT x IN $list` filters, which can't be split, now filter in Python instead.
  - Reads now carry the same 30 s per-query timeout as writes (#857), instead of the server's 1 s
    default.
  - A read that still sends more than 2,000 items in one query is logged, so a new one is caught.
  - `auryn ingest` and `auryn sync` exit non-zero when a language's pass fails, not only its deep
    pass. Before, the summary printed `python: ERROR ...` and exited 0.
  - When the background deep pass gives up after its retries, the reason is recorded on the
    project. `auryn_status` and `auryn list` now report it, instead of a log line only.
- **`ask` no longer answers for a project named in passing.** `who calls delete_if_exists (oslo.utils fileutils)` answered for the `oslo.utils` Project ("no callers") because the function name was ambiguous and the project name was the first unique hit. Names in the question that say where a symbol lives (code-like names, or words after `in`/`under` or in parentheses) now narrow an ambiguous subject, matched as whole segments of its qualified name or file path (split on `.`, `/`, `::`, `#` and `\`, so C++, Rust, Java and PHP names narrow too); a place that matches none of the candidates, or two places that disagree, leave the list of candidates. A uniquely resolved Project/Module/Package/File/Namespace/Crate (or a C# Solution, Oracle Schema or Database, or a type that holds the method: Class, Interface, Struct, Trait, Enum, Record, Protocol, Object, Union) is passed over when the question writes it as a place (`in X`, `(X)`) or it places a code-like callable the question names (and doesn't exclude), wherever it sits in the question, so `show usage of oslo_utils.fileutils` still answers for the module. A name after `from` says where the callers are, so it does not narrow (`who calls delete_if_exists from nova.utils`), and `in images.py` is not a place cue for `images`. A place named right after an excluding or alternative word (`excluding nova`, `not in nova`, `apart from nova`, `oslo.utils or nova`) is not used to narrow: the question gets the list of candidates. In a path question a module stays an endpoint, even one that holds the other end (`path from fetch_image to images`), unless the question marks it as a place (`in X`, `(X)`). A name whose lookup filled its 50-row cap is never answered for, narrowed or not: a same-named symbol may lie past the cap, and the candidate list says "at least 50".
- **Incremental resync: a file pulled in late re-authors shared nodes with their other definers.**
  The authored-shared engine re-closed the co-member closures over files that its displacement and
  placeholder steps add, but not the co-definer closure. An untouched file pulled in that way, sharing
  a node with another untouched file, re-authored that node alone, and the other file's half of it
  was dropped (incremental != full). Lean hit it when two Lake projects each had a module `Main`.
- **Lean: same-named modules in two Lake projects keep their private declarations apart.** Each one's
  `private def helper` used to share one node; a private id now carries its Lake project (#974).
- **Lean: constructors and fields written on a declaration's first line are members.** `structure P
  where x :: (a : Nat)`, `inductive D | yes | no` (also with a `deriving` line after it) and several
  `| ctor`s on one line used to give no members, so `T.ctor` didn't bind (#974). A `|` inside a
  structure's field default (a `match`) is not a constructor, and a guillemet name (`«field name»`)
  stays one member.
- **Python: a stalled Jedi worker pool no longer hangs the deep pass.** With several workers the deep pass could sit at 0% CPU forever, waiting on a pool whose workers had stopped making progress. If no batch finishes for `AURYN_POOL_STALL_SECONDS` (default 900), the pool's workers are killed and the unfinished batches run one after another in the calling process, so a stalled pool no longer stops the pass (inference that itself hangs on some file would still hang there: the inline rerun has no timeout). If the pool still can't hear that its workers died (a wedged forkserver) and no other process pool or forkserver-started child process is running, the forkserver is killed as a last resort so the process can exit; multiprocessing restarts it on next use. Otherwise the shared forkserver is left alone and a warning says the process may not exit on its own. The check is a snapshot taken just before the kill, so a pool or process started in that moment is not seen. A forkserver that is already wedged before the pool starts its workers is not covered.
- **Type embeddings list the members stored on the type node.** A type's embedding document now also
  includes the `members` its node stores, so semantic search can tell variants apart: Lean inductives,
  and C, C++ and TypeScript enums.
- **Swift: a call on the right of a binary operator is no longer dropped.** tree-sitter-swift parses
  `return a + helper()` as a call whose callee is `a + helper`, so `helper` got no CALLS edge.
- **`path_between` with `directed=false` no longer crashes FalkorDB (#891).** The undirected search
  used a variable-length pattern between two bound endpoints, which segfaults FalkorDB 4.22. It is
  now a bidirectional breadth-first search of one-hop queries. Each reply has one row per distinct
  neighbour and is paged below FalkorDB's result-set cap, so a hub can't truncate a level. A
  node's self-relationship counts as a one-hop path. If a concurrent sync removes the found route
  before it is fetched, the search runs again. The whole search has one time budget (15 s), and
  each query gets only the time left of it; it also caps the nodes it visits. Running out of time,
  reaching the cap, a query timing out, or every retry losing its route makes the result carry
  `stopped_at_limit: true`, and `ask` then says the search stopped instead of reporting no path.
- **Java: a call on a local variable or parameter resolves on its declared type.** `Store s = …;
  s.put(x)` used to edge to whichever project method was named `put`, or to nothing when the project
  had none. The fast pass now types an identifier receiver the way Java looks it up: a local or
  parameter in scope (`Foo x`, `final Foo x`, `var x = new Foo()` / `(Foo) y`, for-each, catch,
  try-with-resources, typed lambda parameters, `instanceof` / `case` patterns where the pattern
  matched; inner blocks shadow outer names and fields), then a field declared on the calling class,
  then a type name for a static `Type.m()`. The call binds to that type's method, or to the nearest
  project supertype's (superclasses first, then interfaces; a supertype name shared by two project
  types ends the search, since only imports could tell them apart; among interfaces, an interface overridden by another declaring
  interface is skipped, and unrelated ones give no edge; a superclass's private method is not inherited:
  only its visible overloads are candidates, and none gives no edge), or to an `extern://java/<fqcn>#<m>`
  placeholder when the type isn't in the project (`Map<..> m; m.put(..)` -> `java.util.Map#put`). A
  type pinned by an import or written qualified (`import a.Store`, `java.util.List<..>`) binds only
  the project type of that fqcn, never a same-named one in another package; a nested `Outer.Inner`
  binds only the `Inner` nested in the `Outer` that name means there (a member type, else a top-level
  type), never another package's `Outer.Inner`; an unqualified name prefers a member type of the calling
  class or its enclosing classes, even over an import; `new Outer.Inner()` creates that nested type (`new p.@A Foo()` is `p.Foo`); and a nested type's public method carries the
  `linkage_key` a consumer's placeholder uses (`p.Outer.Inner#m`, was `p.Inner#m`). A receiver whose type
  can't be read from its declaration (`var x = foo()`, an untyped lambda parameter, a type variable
  `T`, the enclosing class's too) gets no edge instead of a guess. A field inherited from a superclass
  is not typed yet and keeps the old name match, as does a `CONSTANT_CASE` receiver (`LOG.info()`). A
  field typed `List<Store>` now resolves on `List`, not on `Store`. On gson's main sources: 544 wrong
  project `CALLS` removed (e.g. `buffer.toString()` on a `StringBuilder` went to
  `FieldAttributes.toString`), 307 correct ones added (`in.peek()` -> `JsonReader.peek`), and 434 more
  calls reach a JDK/external placeholder. An incremental resync re-resolves such a caller when the
  receiver's type, or a supertype it was looked up on, is added, removed or re-parented, or gains or
  loses the called method or changes its accessibility; it also re-resolves a caller left on a placeholder (`extern://java/Store#put`
  or `extern://java/com.lib.Client#send`) when that type is added to the project, which fixes the same
  staleness for `new Store()` and `Store.m()`. A new overload of the called method counts as a change.
  Two methods whose names differ only by case share one node, named by the first; a call spelled like
  the other gets no edge. A method turned private loses its stale `linkage_key` on resync.
  These callers are found through the resolution refs every callable now records (shared with Rust).
  An existing graph picks up the new call resolution as its files change; to refresh it all at once,
  `auryn forget` the repo (this drops its graph, embeddings included) and ingest it again.
- **Incremental resync: a file that newly defines an existing symbol id re-reduces it as a full
  build does.** The co-definer closure followed only DEFINES edges already in the graph, so a file
  added (or edited) to define a second `fn main`, a same-id Rust function or a C function another
  file already defines never pulled the existing definer in: the shared node took the new file's
  props, where a full recompute keeps the first definer's. The closure now also seeks the existing
  definers of every symbol id the changed files parse to. Found by a new Rust differential step.
- **C#: a call on a local variable resolves through the variable's type, never its name.** The
  tree-sitter pass made `var client = new HttpClient(); client.GetAsync(url)` a call of
  `extern://csharp/client.GetAsync` (the variable name as the type), and bound an untyped
  `x.Save()` to whichever project `Save` sorted first. Locals and parameters are now typed from
  their declarations, with block scoping and shadowing of same-named fields: `Foo x`, `var x = new
  Foo<T>()`, target-typed `Foo x = new()`, casts and `as`, `foreach (Foo f ...)`, `using var` /
  `using (...)`, `catch (FooException e)`, `out Foo x`, `is Foo f`, typed lambda parameters. A call
  on one resolves like a call on a typed field: to the one instance method of the type (or of its
  nearest project base class, or nearest base interface when the receiver is an interface) that
  can take the call's arguments, the type looked up through the
  caller's namespace (nearest first) and `using`s, by full name when written qualified, and by
  generic arity. A call on an external type becomes a placeholder; a project type that lacks a
  fitting method, several fitting overloads, or a name that could mean two types, gets no edge. Project extension methods called as
  `x.Ext()` are left to the Roslyn deep pass (no edge, and no placeholder for that name). Placeholder ids are namespace-qualified where
  the file's `using`s (incl. aliases, `global using` and the SDK's implicit usings; a namespace block's
  `using`s only inside that block) settle it for
  well-known types, so they match the Roslyn deep pass: `extern://csharp/System.Net.Http.HttpClient.GetAsync`,
  `System.Console.WriteLine`, `System.String.Trim`, `int.Parse` → `System.Int32.Parse`. Other external
  types stay bare (`Widget.Spin`), as before. A receiver whose type isn't known (`var x = Make()`, `x =>`)
  follows the Rust fast pass's rule (#884/#919): it binds only if the arity-fitting project methods
  of that name are on one type and the name isn't a common BCL method (`Add`, `ToString`, `Where`,
  ...); otherwise the call stays unresolved, with no placeholder. An undeclared capitalized receiver
  (`Console`, an external base's `Response`) never binds a project method by name. Also: `AddScoped<IFoo, Foo>()` is a call of `AddScoped` (type arguments used to be
  part of the name, so it never bound), and a receiver typed `List<Repo>` no longer binds to a
  `Repo` method. On eShopOnWeb (254 files) / MediatR (160): variable-name placeholders 153 / 384 → 0;
  fast placeholders whose id matches a Roslyn placeholder 0 of 55 / 0 of 160 → 32 / 82; external
  CALLS 598 / 1242 → 428 / 695; project CALLS 254 / 675 → 242 / 490. The dropped project edges were
  mostly arbitrary picks among same-named methods (`licenseValidator.Validate` → a test class's
  `Validate`, `mediator.Send` → a test mediator), calls with several overloads of the right
  arity (`mediator.Send(..)` on `ISender`'s three `Send`s), and extension-method calls (`services.AddMediatR()`,
  `type.IsConcrete()`, `json.FromJson<T>()`), which the deep pass binds by type. Existing graphs pick up the new ids on the next
  resync to a new commit: C# recomputes the whole project, removes the stale `CALLS` and deletes
  placeholders left with no callers. Cross-repo healing (ADR 0004) is unaffected: real methods keep
  their fully-qualified `linkage_key`, and the only placeholders that changed spelling are the
  well-known types now qualified the way a real definition is keyed.
- **Rust deep indexing respects the workspace's toolchain.** Auryn asks rustup for
  `rust-analyzer` in the indexed workspace, so a long-running server can honor different
  toolchain pins. An explicit `AURYN_RUST_ANALYZER` still takes precedence, and, as with the
  other SCIP indexers, a `rust-analyzer` inside the indexed tree is never run.
- **Rust deep call attribution uses source columns.** Calls reported by rust-analyzer, including
  calls inside macros, attach to the function that contains them when several functions share a
  line. Declaration ranges distinguish same-named definitions with distinct SCIP symbols.
  Conflicting definitions that reuse a SCIP symbol on the same line remain ambiguous.
- **`ask` resolves a node id passed back to it.** When a name is ambiguous, `ask` lists candidates with `id=<id>` and says to "call again with one qualified name (or id)". Passing one of those ids back split it at the first `(`, so `ask` answered for a word from the parameter list instead: `who calls rust://..pending.method.get_node_attribute(nodeid,u16)` returned the callers of struct `NodeId`, and a Python `..func.dataset_dir(cache,sf)` answered for `cache`. `ask` now takes a written-out id whole, including parameter lists with spaces (`&dyn sink`), generic arity markers (``pagetree`1``), and an id wrapped in backticks or `(...)`. On the FalkorDB graph, 400 of 400 sampled callable ids now answer for the right node. Before the fix, the same sweep aborted on a query timeout.
- **MCP: reading a graph that was never built returns the empty-graph hint, not a Redis error.** On a fresh install, or after a `FLUSHALL` wiped the graph (a dev server shared with test runs), the session's graph key does not exist. `locate` (its default text form), `related`, `get_entities`, `run_cypher` and the other read tools then failed with FalkorDB's `Invalid graph operation on empty key`, which gives an agent nothing to act on. They now answer with the hint `auryn_status` gives, which names the recovery step (`index_repository(path='.')`, or `list_graphs` when it is exposed). Only the JSON form of `locate` handled this before.
- **Rust: a path call binds a project free function only when its leading segment names project code.** `fs::write(..)`, `env::var(..)` or `PH::make()` used to fall back to any project function with the same name (`tests::write`, `widgets::make`), whatever the path said. The path's leading segment now decides, as it already did for external placeholders. `crate::` or a project module (`util::sub::helper()`, `crate::util::helper()`) keeps functions whose module path fits the written one, or at a crate root, never ones inside differently named inline modules (`other::sub::helper`); `crate::f()` keeps crate-root functions only. `self::f()` and `super::f()` keep every same-named project function. All of these prefer the caller's own crate over another workspace crate's same-named function. A workspace crate (`native_deps::util::build()`) keeps that crate's functions whose module path fits the rest of the path; anything else, including `othercrate::util::helper()` when the project has a `util` module, goes to the external path, so `fs::write` becomes `extern://rust/fs::write`. A `use` alias of project code is spelled out first (`use crate::util as u; u::helper()`, `use crate as c; c::f()`, `use dep::util as u` for a workspace crate `dep`). A fully qualified `<T as Trait>::f()` no longer becomes a placeholder named after the whole `<..>` text. On FalkorDB this removes 98 wrong internal CALLS edges, and internal-edge precision against rust-analyzer goes from 0.941 to 0.950 with recall unchanged. On an incremental resync, each such call is re-resolved when the project gains or loses what decided it, even when it was dropped or bound to a fallback: each callable records the module and function names its path calls were decided by (an internal `_resolution_refs` property), and adding or removing a module, removing a type, adding or removing a workspace crate, or adding a free function, of one of those names pulls the caller; adding a module or type also re-resolves callers on an `extern://rust/<name>::..` placeholder, and adding a function to a workspace crate re-resolves callers of that crate's matching placeholders. Not followed: a function re-exported by `pub use` (`util::f()` for `pub use self::inner::f` in `util`) is not bound to it, and may stay unbound or fall back to a same-named crate-root function.
- **Rust: a bare call routed through a local `let` binding no longer edges to a same-named project function (#934).** A `let callback = …; callback();` (and `if/while let`, `for`, `match` arms, let-chains, closures, block-local items) shadows a project function of the same name; the call now counts as unresolved instead of a false `CALLS` edge. A block-level `use crate::f` that provably names an authored crate-entry function restores a static edge. Extends #924 to local scopes.
- **Rust: a foreign impl no longer attaches to a same-named project type through a nested `use` group (#936).** `use std::{collections::{BTreeMap as Map}}` was only partially expanded, so the alias failed to bind and `impl Trait for Map` picked up `IMPLEMENTS`/`HAS_METHOD` edges on an unrelated project struct named `Map`. The whole `use` tree is now flattened to qualified paths (aliases, absolute `::` prefixes, grouped `self`, globs), with malformed entries dropped so valid siblings still resolve.
- **Rust and C#: a resync without rust-analyzer / Roslyn no longer rebuilds the fast graph.** When
  the deep tool couldn't run, the deep phase fell back to a full tree-sitter recompute even when the
  graph already was that fast pass at the same commit -- on every resync of a machine without the
  tool. It re-parsed the project, rewrote every `extern://` placeholder (outside the project's id
  prefix, so always counted new) and deleted and re-created the cargo `DEPENDS_ON` edges. It now
  leaves the graph alone, as Go, Java, C++ and TypeScript already did. On FalkorDB an unchanged-tree
  Rust deep phase drops from 39 write and 43 read queries to 0 writes and 4 reads (1.6 s → 0.6 s),
  and the ingest log stops reporting `+892 nodes, +393/-4 edges` for a tree that didn't change.
- **Rust: a turbofish path call no longer binds to the caller's own method.** `Vec::<u8>::new()`
  parsed its owner (`Vec::<u8>`, a generic type) to no qualifier, which resolution reads as
  `Self::`, so inside `impl Pool` it became a call of `Pool::new`. The owner's type arguments are
  now dropped: the call resolves against `Vec` (a project type's method, or a `Vec::new`
  placeholder with no `::<u8>` in its id). On FalkorDB this removes 24 wrong `CALLS` edges (e.g.
  `Graph::get_label_id_mut -> Graph::new` for `VersionedMatrix::<bool>::new`), resolves ones such as
  `Matrix::<bool>::new` to `Matrix::new`, and folds 15 turbofish placeholder ids into their plain form.
- **Rust: the SCIP deep pass no longer attributes a nested `fn`'s calls to the enclosing function (#935).** The fast parse skips block-local named functions and the Rust deep pass is un-gated, so a rust-analyzer reference inside a nested `fn` resolved against the enclosing (or a same-line) indexed function, adding a false `CALLS` edge. The parser now records each nested function's byte span and the shared resolver drops references contained in one before caller attribution; outer macro and generic calls stay eligible. Completes #924 for SCIP-derived edges.
- **Rust incremental: moving a methodless impl no longer leaves a stale `IMPLEMENTS` edge.** Editing
  `impl Marker for Pool {}` into `impl Marker for Other {}` kept `Pool IMPLEMENTS Marker` when `Pool`'s
  own file was not re-synced. The read-back now claims every impl edge the edited file authored.
- **Rust method IDs distinguish specialized impls.** Written receiver reference qualifiers and
  generic arguments distinguish impl methods with the same name and signature, so `Slot<u8>::read`
  and `Slot<String>::read` are two nodes (`..method.read()#impl=%3Cu8%3E`) and each caller reaches
  only the body for the arguments it spells. The arguments are keyed as written, so two different
  types brought into scope under the same spelling (`a::Foo` and `b::Foo` in `Slot<Foo>`) still
  share an id. Ambiguous specialized calls stay unresolved in fast mode. Rust-analyzer can recover
  their edges during a deep ingest. An incremental resync re-decides an untouched caller when a
  candidate is added, removed, re-identified or reshaped: a caller bound to a sibling is found by its
  `CALLS` edge, one left unresolved records the tie (`Slot::read`) in its internal resolution refs
  (`_resolution_refs`), and a method call on a receiver of unknown type records its name
  (`*::read`), since every project method of that name decides it. An existing graph picks up the
  new IDs as their files change; to refresh them all at once, `auryn forget` the repo (this drops its
  graph, embeddings included) and ingest it again with its original options.
- **Rust: a call to an external type's method no longer loses its edge when the type is named two
  ways.** `Arc::clone(&a)` made its `extern://rust/Arc::clone` placeholder a `Function` and
  `self.a.clone()` made the same id a `Method`; the node is written once, so the call site whose
  label lost missed it in the writer's endpoint `MATCH` and its `CALLS` edge was skipped (the
  "had a missing endpoint" warnings). A path call's placeholder is now a `Method` when the segment
  before the name is a type (capitalized, or a primitive such as `u64`) and a `Function` only when
  it is a module (`std::mem::swap`). On FalkorDB this restores 26 `CALLS` edges and clears every
  missing-endpoint warning of the Rust pass.
- **`auryn_status` says why a project is stuck at `fast` depth.** When a deep tool can't run
  (rust-analyzer not installed as a rustup component, scip-go not on PATH, scip-clang not opted
  in, no .NET SDK for Roslyn, ...) the project stays at `depth="fast"`, but the reason only went to
  the ingest log -- or, for the default async deep pass, to `~/.auryn/run/deepen/daemon.log` -- and
  the status note told agents a deep pass was "usually still landing -- poll auryn_status". Rust,
  Go, Java, C++, TypeScript and C# now record the tool's message on the Project
  (`deep_unavailable`), stamped with the commit the pass was tried at (`deep_unavailable_sha`). Go
  also records the per-module scip-go errors when no module indexed, or when only some did (the
  partial result also stays `fast`), and a standalone Roslyn sync records the reason on the Project
  its fallback creates. While the project is `fast` and still at that commit, the note lists it under
  `deep_unavailable`. When every shallow project has one, it says `fast` is final until the tool is
  fixed, instead of asking to poll. A reason from an earlier commit is ignored, and each new deep
  attempt (through `ingest`, or a standalone Roslyn `sync`) clears the reason its own language
  recorded at that commit, so a re-index whose deep pass is still running -- at a new commit or the
  same one -- keeps the poll wording. Other languages of the project keep theirs.
- **A no-op resync is nearly free (#928).** Re-syncing an unchanged tree read about as many
  records as a cold ingest and issued ~200 queries that changed nothing. With the built-in hooks it
  now writes nothing and reads a few dozen records (on the benchmark corpus: 215 → 0 write queries,
  ~23,000 → 47 records read), and a one-commit resync reads ~37% fewer records. Built-in post hooks
  declare themselves `pure` and are skipped when nothing they read changed since they last fully
  succeeded: the tree, the source filter, the hook set, versions and code, the graph's node/edge
  totals and its indexes. A property-only edit by a writer other than Auryn isn't detected; use
  `--force-hooks` (or `AURYN_FORCE_HOOKS=1`) to run the selected hooks anyway. Local and third-party
  hooks still run every time unless they declare `pure=True`, and a pure hook ordered after one that
  isn't runs too. The stale-language check is an index seek on this project's own Project node: it
  no longer scans every node, and another repo's C/C++ nodes no longer trigger this repo's cleanup.
  Schema setup creates only missing indexes, and the git-info purge skips its deletes when there's
  nothing to purge. The docker, ORM and gRPC hooks now report a database or listing failure instead
  of returning an empty result. No graph schema change.
- **Embedded mode now works on Ubuntu 22.04, Debian 12, RHEL 9 and Amazon Linux 2023.** The
  `embedded` extra now requires `falkordblite>=0.13.1`. It ships `manylinux_2_34` wheels and
  bundles FalkorDB's RHEL 9 module, which needs glibc 2.34 instead of 2.39. Before that release,
  pip fell back to building from source on these distros, and the embedded server then failed to
  load (`GLIBCXX_3.4.31 not found`). An older falkordblite that is already installed is upgraded on
  first use (same opt-out as auto-install, `AURYN_AUTO_INSTALL=0`), or kept with a warning naming the upgrade.
- **Go functions are reachable by id again.** A Go function's id ends in `()` (`…/go.func.Handler()`),
  and symbol lookup dropped a trailing `()` before matching ids, so `related`, `path_between` and
  `ask` answered "no symbol" for the exact id `locate` had just returned. The id is now matched as
  given first.
- **One bad value or filename no longer takes down an ingest.** Follow-up to #921. A file whose
  name isn't valid UTF-8 (possible on Linux, and in any git tree) crashed the *whole* ingest with
  `UnicodeEncodeError` (every language, exit 1). Such a file is now skipped, with a warning naming
  it, since no graph string can hold the name. This covers the full listing, incremental change sets
  (`git diff` prints the name raw under `core.quotePath=false`) and the tree materialized for deep passes. Separately, a row-level bad value (NaN, +/-inf, a lone
  surrogate) made FalkorDB reject the whole batched write, dropping a whole language. The batch is
  now split to isolate the bad row, like the #857 timeout split, and only that row is skipped, with
  a warning naming its id. Errors raised while a query runs (such as a map-valued property, which is
  an ingestor bug) still fail loudly. No cost on the happy path.
- **Incremental resync no longer misses files with non-ASCII names.** Under git's default
  `core.quotePath`, `git diff` printed `café.ts` as `"caf\303\251.ts"`, which failed the suffix match,
  so edits to such a file were silently never resynced (only a full re-ingest picked them up). Change
  sets now come from `git diff -z` / `git ls-files -z`, which print names unquoted.
- **Rust: a bare call through a parameter no longer resolves to a same-named function (#924).** In
  `fn dispatch(callback: impl Fn()) { callback(); }` the fast pass used to emit a false `CALLS` edge to
  a project `fn callback()`. Function and closure parameters (including destructured and `r#` raw
  identifiers) now shadow project functions; the call counts toward `unresolved_calls` instead.
  Qualified calls (`crate::callback()`) still resolve. Calls inside a nested `fn` are no longer
  attributed to the enclosing function.
- **A NUL character in source no longer drops a whole language from the graph (#921).** A
  literal U+0000 in any string Auryn writes (for example a NUL byte inside a TypeScript template
  literal) made FalkorDB reject the batch with `Failed to parse query parameter 'rows' value`, so
  every node of that language went missing. `GraphWriter._write` now replaces U+0000 with U+FFFD
  in every string parameter it writes (one character for one, so character offsets stay aligned).
  Fingerprints are still computed from the raw properties, so a resync stays a no-op. Limits: a
  node or edge whose key (id) holds a NUL is skipped with a warning rather than written, since the
  replaced id could match a different node; and read-only queries (`ro_query`) are unchanged.
- **Rust: an untyped receiver no longer sends std method calls to a same-named project method (#919).**
  The fast pass took the only project method with a call's name and arity as its target when the
  receiver's type was unknown (a `let` binding, or a chain like `xs.iter().map(f)`), so on a real
  repo every `.map(` became a caller of the one project `map`, every `set.insert(x)` a caller of
  the one project `insert`, and so on. A std method with the same name and arity (`Option::map`,
  `Iterator::sum`, `HashSet::insert`, `Mutex::lock`, `RefCell::borrow`, ...) is now a second
  candidate, so such a call is ambiguous: no edge, counted in `unresolved_calls`, left to the deep
  pass. A project method whose arity no std method of that name takes (`t.iter(a, b, c)`) still
  resolves. On FalkorDB this drops 1,066 of 14,960 `CALLS` edges; 39 of 40 sampled were wrong.
- **`related`, `path_between` and `get_entities` name the file of Rust, Go, Java, C++ and C# symbols (#920).**
  These ingestors store no `file_path` on a symbol (the `File` that `DEFINES` it is where it lives),
  and only `locate`/`get_context` and call-site evidence looked it up, so a traversal answered with uncitable nodes and
  `get_entities(ids, ["file_path"])` came back without the field the tool's own docs suggest. The
  traversal center, every `related`/callers/callees node, every path node and `get_entities` (whole records, or a
  field list naming `file_path`) now carry it, from the same lookup `locate` uses.
- **The file lookup is ~1,000x faster on big graphs.** Its containment fallback ran as an `OPTIONAL
  MATCH` over a variable-length pattern, which FalkorDB plans as an All Node Scan of the far end
  per input node: 4.2 s for 242 symbols on FalkorDB's own repo, paid by every `locate` and call-site
  evidence lookup. It now runs as a plain `MATCH`, only for symbols the `DEFINES` step didn't place:
  3 ms, same answers.
- **Rust: methods in `impl LocalTrait for other_crate::Type` blocks get nodes** (#861). They
  used to vanish — unsearchable bodies, diffs inside them mapping to no function, and (after
  #859) the deep pass retiring their call edges with nothing to re-point at. They now land on a
  per-crate foreign-type stub (`Struct` with `resolved: false` and the type's written or
  `use`-resolved path), carry full source/line spans, `IMPLEMENTS` the local trait, and are
  resolved as call targets when the receiver's type is known (`node.get_vars()` on a
  `DynNode`-typed value) or via path syntax (`DynNode::make()`). Unknown-receiver calls still
  conservatively bind to the trait declaration; blanket impls (`impl<T> Tr for T`) are
  unchanged.

### Changed
- **Auryn branding in user-facing surfaces.** The viewer's page title and header read "Auryn" instead of "Code Graph", the MCP server instructions name the Auryn codegraph, the Claude plugin, marketplace and PyPI descriptions lead with "Auryn: the codegraph for ...", and the user-facing docs (CLI, portability, product page, plugin README, the source skill, demo READMEs) say "codegraph" (one word). The plugin's pinned skill copy picks up the wording at the next release sync (#1041).
- **`auryn coverage collect` is much faster after the tests.** pytest coverage is read straight from coverage.py's data file in parallel instead of through `coverage json --show-contexts`, which wrote a 6.9 GB file for Auryn's own 3,300 tests. Each line is mapped to its function once, and `COVERS` edges are written while the mapping goes on. On Auryn's suite the work after the tests fell from about 5.5 minutes to about 10 seconds (a full collection: 15 min → 9 min); the graph it writes is identical. Older coverage.py versions fall back to the JSON report.
- **Third-party notices for the viewer's VivaGraphJS bundle.** The full licenses of the libraries
  bundled into `vivagraph.min.js` (ngraph.*, w-gl, amator) now ship next to it in `auryn-core`, a new
  `THIRD_PARTY_NOTICES.md` lists the vendored code, and the README credits VivaGraphJS by Andrei Kashcha.
- **BREAKING (MCP output): `locate` returns compact text by default**, not JSON. A client that
  parses the old structured records must pass `format="json"` to `locate` to get the full-record
  view back. Interactive agents get the cheaper compact text automatically.
- Relicensed the project from the Server Side Public License (SSPL-1.0) to the
  **MIT License**. MIT covers Auryn's own code in the repository and all subsequent
  releases; vendored third-party components (e.g. the ANTLR-generated PL/SQL grammar
  in `auryn-oracle`) retain their own licenses — see that package's `LICENSE`. The
  already-published 0.1.0 packages on PyPI keep their original SSPL metadata (PyPI
  releases are immutable).
- `auryn run` and `auryn git-sync` use the configured backend when `--host` isn't given, like
  every other command; they used to connect to `localhost:6379`. Pass
  `--host localhost --port 6379` for the old behaviour. A `--port`, `--username`, `--password`
  or `--ssl` given without `--host` is now an error instead of being applied to that default.

### Removed
- **BREAKING (MCP): the superseded call-graph verbs `who_calls`, `callees`, `impact_of`,
  `trace_entrypoint` and `get_context` (#916).** Each was a strict special case of the
  edge-agnostic `related` / `path_between`, which answer the same questions over any edge type
  (including the new `IMPLEMENTS` bridge). `AURYN_MCP_TOOLS=all` now adds only the natural-language
  `ask` tool plus the graph-admin tools. Migrate: `who_calls(x)` → `related(x, direction="in",
  edge_types=["CALLS"])`, `callees(x)` → `related(x, direction="out", edge_types=["CALLS"])`,
  `impact_of(x)` → `related(x, …, edge_types=["CALLS","DEPENDS_ON","READS","WRITES","REFERENCES"])`,
  `trace_entrypoint` / `get_context` → `path_between` / `related` + `get_entities`.
- The ablation-only `AURYN_SURFACE` surfaces (`evidence`, `prototype`) (#916). The default
  `combined` behavior is now the only surface.

## [0.1.0] — Initial public release

First public release of Auryn: point it at a repository and it builds a queryable
FalkorDB knowledge graph your AI agent traverses over MCP — citing file and line
instead of grepping.

### Added
- **Zero-infrastructure quickstart** — `pip install "falkordb-auryn[all,embedded]"` then
  `auryn quickstart` boots an in-process FalkorDB (no server, no Docker) and opens the viewer.
- **Sixteen languages**, auto-detected in one pass: Python (tree-sitter → Jedi deep),
  TypeScript/JavaScript, C#, Java, C, C++, CUDA, Go, Rust, PHP, Julia, Ruby, Kotlin, Swift,
  Bash, and PL/SQL; plus live SQL (any SQLAlchemy dialect) and live Oracle schemas.
- **Cross-ingestor seams** that tie separate subgraphs together: HTTP call ↔ endpoint,
  ORM model ↔ DB table, gRPC/Protobuf contract (client ↔ server), and message/event bus
  (publisher ↔ subscriber).
- **MCP server + `auryn install`** — one command registers the graph with Claude Code,
  Cursor, Windsurf, and other MCP clients.
- **Incremental resync** — after the first pass, re-ingestion is a delta; unchanged files
  are a no-op. Commit-hook and save-watcher triggers keep the graph fresh.
- **Semantic + lexical code search** over the graph.
- Umbrella distribution `falkordb-auryn` with per-language `auryn-<lang>` plugin packages,
  so you install only the languages you need.

### License
- Released under the Server Side Public License v1 (SSPL-1.0).

[Unreleased]: https://github.com/FalkorDB/Auryn/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/FalkorDB/Auryn/releases/tag/v0.1.0
