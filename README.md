<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/auryn-wordmark-dark.png">
  <img src="docs/images/auryn-wordmark-light.png" alt="Auryn" width="420">
</picture>

### The codegraph for your coding agents

Auryn turns any codebase into a queryable codegraph in FalkorDB.<br>
Your agent traverses it over MCP and answers from real structure, with file and line citations, instead of grepping and guessing.

<br>

**[Quickstart](#quickstart)** &nbsp;·&nbsp; **[Connect your agent](#connect-your-agent)** &nbsp;·&nbsp; **[Languages](#what-it-can-read)** &nbsp;·&nbsp; **[Docs](#documentation)** &nbsp;·&nbsp; **[Website](https://www.falkordb.com/products/codegraph-auryn)**

<br>

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue?style=flat-square)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-ready-5980a6?style=flat-square)](https://modelcontextprotocol.io/)
[![FalkorDB](https://img.shields.io/badge/graph-FalkorDB-5980a6?style=flat-square)](https://www.falkordb.com/)
[![PyPI version](https://badge.fury.io/py/falkordb-auryn.svg)](https://badge.fury.io/py/falkordb-auryn)
[![Coverage](https://img.shields.io/codecov/c/github/FalkorDB/Auryn/main?style=flat-square)](https://app.codecov.io/gh/FalkorDB/Auryn)
[![Forum](https://img.shields.io/badge/Forum-falkordb-blue)](https://github.com/orgs/FalkorDB/discussions)

<sub>WORKS WITH</sub><br>
**Claude Code** &nbsp;·&nbsp; **Codex** &nbsp;·&nbsp; **Cursor** &nbsp;·&nbsp; **Windsurf** &nbsp;·&nbsp; **GitHub Copilot** &nbsp;·&nbsp; **VS Code Copilot Chat** &nbsp;·&nbsp; **Gemini CLI** &nbsp;·&nbsp; **Antigravity** &nbsp;·&nbsp; **Aider** &nbsp;·&nbsp; any agent that reads AGENTS.md or connects over MCP

</div>

---

## Results

Claude Code on Django, hard structural questions (transitive closure and impact), with and without Auryn:

| | Without Auryn | With Auryn | Change |
|---|---|---|---|
| **Accuracy** (key facts covered) | 22% | 92% | **4x** |
| **Run time** per task | 208s | 70s | **-66%** |
| **Cost** per task | $0.72 | $0.38 | **-47%** |
| **Tokens** per task | 466k | 355k | **-24%** |

The agent stops reading its way through the tree. It asks the graph who calls a function, what a change reaches, or how a request gets from a button to a table, and gets an answer it can cite.

## How it works

```mermaid
flowchart LR
    Y([You]) -- plain-language question --> A[Your coding agent]
    A -- MCP tools --> M[Auryn]
    M -- read-only queries --> F[(FalkorDB codegraph)]
    R[[Your repo<br/>18 languages + SQL]] -- ingest / incremental resync --> F
```

1. **Parse.** Auryn reads every file and builds a codegraph of functions, types, tables and endpoints, plus the edges between them (`CALLS`, `EXTENDS`, `READS`/`WRITES`, `DEPENDS_ON`).
2. **Store.** The codegraph lives in [FalkorDB](https://www.falkordb.com/), on your machine or a server you run.
3. **Query.** Your agent traverses it through MCP and cites file and line for every claim.

## Quickstart

Two commands, zero infrastructure. The first installs Auryn. The second, run inside your repo, connects your coding agents and builds the repo's codegraph. [uv](https://docs.astral.sh/uv/) brings its own Python 3.12, so this works whatever Python your system has.

```bash
uv tool install --python 3.12 falkordb-auryn
auryn install
```

No uv? `brew install uv`, or see [uv's install page](https://docs.astral.sh/uv/getting-started/installation/). With Python 3.12 or newer, pip works too: `pip install falkordb-auryn`.

If your shell cannot find `auryn`, run it by its full path this once: `~/.local/bin/auryn install`. To fix it for good, run `uv tool update-shell` and open a new terminal.

> **Requirements:** Python ≥ 3.12 (Ubuntu 22.04's system Python is 3.10). `falkordb-auryn` includes every plugin out of the box; for a custom install, see [Choose your plugins](#choose-your-plugins). The local database is downloaded by `auryn install` when you pick **Local** or by the first `auryn quickstart`, on Apple-silicon macOS and on Linux with glibc ≥ 2.34 (Ubuntu 22.04+, Debian 12+, RHEL 9+). On native Windows, Intel macOS or older Linux, point at a remote FalkorDB with `auryn install --backend remote`. Add live-DB drivers with `"falkordb-auryn[all]"`. With uv 0.12.14 or newer, `uv tool upgrade` keeps the local database that `auryn install` added; with an older uv, run `auryn install` again after an upgrade. For an install that must work offline, include the DB up front: `uv tool install --python 3.12 "falkordb-auryn[embedded]"`. From a clone: `uv sync`, then `uv run auryn quickstart`.

## Connect your agent

The payoff is your agent querying the graph itself. `auryn install`, run once inside your repo, asks a few short questions, and Enter takes each default:

- the FalkorDB backend: **local** (setup downloads the database; it starts on demand) or **remote** (host, port, credentials);
- how to keep the graph fresh: on commit, on save, or manual;
- whether to also collect full Git history and public GitHub issues, pull requests, releases and tags (off by default);
- whether to index the repo you are in now (yes by default; not asked for a repo Auryn already knows).

It then registers the `auryn` MCP server with every agent it detects (Claude Code, Codex, GitHub Copilot and Cursor also get a skill and two hooks) and builds this repo's graph, so your first question finds it ready. It waits for that for up to a minute; a bigger repo finishes in the background. For another repo, run `auryn ingest dir .` in it, or let your agent index it on first use.

Apart from the index, `auryn install` writes only to Auryn's own installation, `~/.auryn`, and the agents' own config and skill folders. Indexing a repo with the default refresh, on commit, also adds Auryn's resync block to that repo's git hooks. Index only repositories you trust: indexing can run a project's own build code, such as a Rust crate's build scripts. `--no-index` skips the index.

On Claude Code you can install the plugin instead, with no `pip install` step. It needs [uv](https://docs.astral.sh/uv/) and an installed Python 3.12, and reads the same settings as `auryn install`, so it uses a local FalkorDB unless you configured another backend. The local FalkorDB needs an Apple-silicon Mac or Linux with glibc 2.34 or newer. If you already ran `auryn install`, first remove what it added to Claude Code (the [plugin README](claude-plugin/README.md#your-auryn-settings) lists the steps), or Claude Code loads two servers:

```text
/plugin marketplace add FalkorDB/Auryn
/plugin install auryn@auryn
```

See [claude-plugin/README.md](claude-plugin/README.md) for what it runs and downloads.

Google Antigravity users can install the plugin from an Auryn checkout with
`agy plugin install ./antigravity-plugin`; after Marketplace approval, it will also be available
from **Customizations > Marketplace**. See [the plugin README](antigravity-plugin/README.md) for
setup details. If `auryn install` already registered the MCP server, remove its `"auryn"` entry
from `~/.gemini/config/mcp_config.json` before enabling the plugin to avoid loading both copies.

Once the index is done, open your agent in this repo (if it is already open, close it and open it again) and ask:

> **You:** What breaks if I change the signature of `charge_card`?

```text
● auryn_status()          → this repo's graph is ready
● locate(name="charge_card")   → Function  app/billing.py:9  id: python://…charge_card(...)
● related(node_id="python://…charge_card(...)", direction="in")
    → create_charge (app/api.py) -[EXPOSES_ENDPOINT]->  POST /charges
```

> **Agent:** One direct caller: `create_charge` in `app/api.py`, which handles **POST /charges**, so the endpoint's contract changes with it. `charge_card` itself calls `get_account`, `_guard_limit` and `Connection.execute`. None of them are affected by a signature change. Update `create_charge` and the `/charges` request shape together.
> *(cites `app/api.py:15`, `app/billing.py:9`)*

No file dumps, no guessing — id-backed answers you can cite. Each repo gets its own graph.

<details>
<summary><b>The tools your agent gets</b></summary>

<br>

| Tool | | What it does |
|---|---|---|
| `auryn_status` | read | Is there a graph yet, and what's in it? **Called first.** |
| `index_repository` | **write** | Build or update the graph for a local directory. |
| `locate` | read | Find a node by name → its `id`, exact name first; `kind` in any case. The entry point: other tools take the `id` it returns. |
| `search_code` | read | Find a node by meaning (semantic/vector) when you don't know the name. On by default — the vector index builds automatically in the background. |
| `related` | read | The **set** of nodes connected to one node — callers/callees (`CALLS`), sub/supertypes (`EXTENDS`/`IMPLEMENTS`), change-impact. `direction` in/out/both, `edge_types` (blank = any edge), `max_depth` for transitive. |
| `path_between` | read | How two specific nodes connect: does X reach Y, and how. |
| `get_entities` | read | Full records (or just the attributes you name) for a list of ids — the hydrate step after a traversal returns ids. |
| `get_schema` / `run_cypher` | read | The meta-model, and arbitrary **read-only** Cypher for aggregates. |

`AURYN_MCP_TOOLS=all` adds the natural-language `ask` tool, `ingest_repository` (build from a git repo), `list_graphs` / `use_graph` (switch between multiple graphs on one instance), `impact_of_diff` and `reachable_cves`.

</details>

## See the graph yourself

The viewer is a one-shot look that needs no agent. You'll be looking at a real graph in about a second:

```bash
auryn quickstart
```

This boots FalkorDB **embedded** (in-process, no daemon), ingests a small payments API that ships inside the package, and opens the viewer at <http://127.0.0.1:8080>.

![The quickstart viewer showing the sample app's call graph: endpoints, the charge_card billing path, and the Account class hierarchy.](docs/images/quickstart-viewer.png)

Your own project is the same command with a path:

```bash
auryn quickstart path/to/your/repo
```

Find a path between any two symbols and the viewer shows every hop, with the edge it followed:

![The viewer tracing a path from GB_uop__identity_fc32_int32.c to GB_nnz_full in 3 hops: INCLUDES, INCLUDES, DECLARES.](docs/images/auryn-viewer-path.png)

The codegraph persists at `<path>/.auryn/graph.db`, so re-running reuses it.

## Why a graph

| Question | grep | Auryn |
|---|---|---|
| Who calls this? | every textual match, no callers of callers | exact inbound edges, N hops deep |
| What breaks if I change it? | you read and hope | traversal with file:line citations |
| Does this endpoint touch that table? | unanswerable | one path query |
| How does a request get from the UI to the database? | open files one by one | one path, across languages |
| Is the answer current? | always re-read | incremental resync on every commit |

One query traces a change across languages. Changing `OrderController.Submit` (C#):

```mermaid
flowchart LR
    A["SubmitOrderButton<br/>TypeScript component"] -- CALLS --> C(["OrderController.Submit<br/>C# method"])
    B["NightlyReorderJob<br/>C# scheduled job"] -- CALLS --> C
    C -- DISPATCHES_TO --> D["PKG_ORDERS.SUBMIT<br/>PL/SQL procedure"]
    D -- WRITES --> E[("ORDER_LINES<br/>Oracle table")]
```

Blast radius: the two callers on the left. Closure: everything it reaches on the right.

## Under the hood

- **Stored in a graph database.** The graph lives in [FalkorDB](https://www.falkordb.com/) and stays loaded, so caller and impact lookups are a query, not a file scan.
- **Incremental resync.** On a commit or branch switch, Auryn re-parses only the changed files and the code they affect. On Django that is about 150x faster than a full re-ingest. See [ADR 0002](docs/adr/0002-incremental-resync.md).
- **Two levels of analysis.** Every language gets a fast structural pass. Python (Jedi), C# (Roslyn), Rust (rust-analyzer), TypeScript/JavaScript, Go, Java and C++ (SCIP indexers) and Lean 4 (`lake`) also get a deep semantic pass, inline or in the background, so calls land on the code that actually runs.
- **Search plus structure.** Semantic search is on by default — embeddings build in the background after each ingest, off the critical path, so the graph is queryable immediately while the vector index fills in. Semantic search finds the code; the graph returns what that code calls, imports and depends on.
- **Cross-repo references.** When code points at a symbol in another repository, Auryn records it and links it once that repo is ingested. See [ADR 0004](docs/adr/0004-cross-repo-symbol-resolution.md).
- **One vocabulary for every language.** Every ingestor writes the same node and edge types, so a single query follows a request from a TypeScript button, through a C# API, to the PL/SQL procedure and table it writes.
- **Run only the tests a change needs.** `auryn coverage collect` records which functions each test ran (pytest, Go, Cargo, Jest, Vitest, JUnit on Maven or Gradle, xUnit v3 on .NET, or any runner via LCOV/Cobertura/istanbul) as `COVERS` edges; `auryn tests-for` prints the tests a diff needs, falling back to the tests of the nearest callers for code no test has run; with `--pytest-plugin DIR` it also writes a standalone pytest plugin that runs the selection in a job without Auryn, even where a selected module is skipped at import. The [`FalkorDB/auryn-test-impact`](https://github.com/FalkorDB/auryn-test-impact) GitHub Action runs this on pull requests. See [docs/cli.md](docs/cli.md#tests-for).

## Your code stays yours

> [!NOTE]
> Parsing runs locally. The graph lives on your machine or on a FalkorDB server you run, with no hosted service in the path and no telemetry. Embeddings are made locally too, unless you point Auryn at your own embedding API with [`auryn embedder set`](docs/cli.md#embedder-set--embedder-show--embedder-reset), which asks before code leaves your machine. Read tools issue only `GRAPH.RO_QUERY`, so an agent cannot write to your graph, and `install` does not edit your source files: it writes to Auryn's own installation, `~/.auryn` and your agent's config, and with the on-commit refresh the index adds Auryn's block to the repo's git hooks. `auryn uninstall --purge` also deletes `~/.auryn`, including config and graphs.

## What it can read

Eighteen languages plus live SQL and Oracle schemas, all **auto-detected** by `auryn ingest` in a single pass. Live databases are read with `auryn run <name>`. With a custom install (see [Choose your plugins](#choose-your-plugins)), only the built-in ingestors and installed plugins run. A missing plugin for one of the 17 programming languages is installed the first time its files are found (unless `AURYN_AUTO_INSTALL=0`). The others are never installed automatically: name them on the core, e.g. `auryn-core[oracle]` for PL/SQL files (`.pks`, `.pkb`, `.sql`, …), `auryn-core[sql]` for live SQL databases, and `auryn-core[http,orm,grpc,graphql,events]` for the cross-language links.

<details>
<summary><b>All sources and engines</b></summary>

<br>

| Source | Plugin | Engine |
|---|---|---|
| Python | `python` | tree-sitter → Jedi (deep) |
| TypeScript / JavaScript | `typescript` | tree-sitter → scip-typescript (deep) |
| C# | `csharp` | Roslyn (deep), tree-sitter fallback |
| Java · C++ | `java` `cpp` | tree-sitter → scip-java / scip-clang (deep, opt-in) |
| C · CUDA | `c` `cuda` | tree-sitter |
| Go · Rust | `go` `rust` | tree-sitter → scip-go / rust-analyzer (deep) |
| PHP · Julia | `php` `julia` | tree-sitter |
| Ruby · Kotlin · Swift · Bash | `ruby` `kotlin` `swift` `bash` | tree-sitter |
| Tcl | `tcl` | built-in reader |
| Lean 4 | `lean` | line scanner → Lean itself via `lake` (deep) |
| PL/SQL files | `oracle` | vendored ANTLR |
| Oracle (live DB) | `oracle-live` | oracledb + ANTLR |
| SQL schema (live DB) | `sql` `sql-all` | SQLAlchemy, any dialect |
| Cross-language links | `http` `orm` `grpc` `graphql` `events` | HTTP call → endpoint, ORM model → table, gRPC call → handler, GraphQL operation → resolver, publisher → subscriber |
| Docs: Markdown | `docs` (built in) | pulldown-cmark (pyromark); doc section → the code it names |

The built-in `docs` ingestor reads Markdown. It puts a repo's docs in the graph: a section per heading, linked to the code it names (a code span, an import in an example, a link to a source file). `related(id, edge_types=["LINKS_TO"])` lists the doc sections that name a symbol (`in`) and the code and docs a section points at (`out`). Translated docs (a folder or file name with a non-English locale code, like `docs/de/` or `README.zh-CN.md`) are left out (`AURYN_DOC_COPIES=keep` reads them), and so are the two kinds of link that are wrong too often: a bare name and a name several symbols share (`AURYN_DOC_LINKS=all` links them). See [ADR 0009](docs/adr/0009-documentation-layer.md).

The deep C# engine needs the [.NET SDK](https://dotnet.microsoft.com/) on `PATH`. Without it, C# falls back to tree-sitter automatically. The SCIP engines run when their indexer is found (`scip-typescript`, `scip-go` and `rust-analyzer` on `PATH`, or `AURYN_SCIP_TYPESCRIPT` / `AURYN_SCIP_GO` / `AURYN_RUST_ANALYZER`); deep Java runs the project's build and deep C++ runs Clang with the flags in an existing `compile_commands.json`, so they need `AURYN_SCIP_JAVA` / `AURYN_SCIP_CLANG` set and are never found on `PATH`. Without its engine, a language keeps the fast pass.

The deep Lean engine is **opt-in**, like deep Java and C++: `lake build` runs the project's lakefile and builds its code (for a git URL, code from that remote), so set `AURYN_LEAN_LAKE` to a `lake` binary from [elan](https://github.com/leanprover/elan) (e.g. `~/.elan/bin/lake`) to enable it; it is never auto-discovered on `PATH`. It runs `lake build` in each Lake project: a local directory **in place**, writing the project's own `.lake/`; a git URL in a checkout kept under the cache (`lean-builds/`), so the next commit rebuilds only what changed (`AURYN_LEAN_BUILD_CACHE=0` builds in a fresh temporary copy instead). Without the opt-in, Lean keeps the fast scanner and `auryn_status` says why.

</details>

### Choose your plugins

`pip install falkordb-auryn` installs every plugin above. For a custom install, name the plugins on the core instead:

```bash
pip install falkordb-auryn                    # everything
pip install "auryn-core[python,http]"         # core + only the plugins you name
pip install auryn-core my-auryn-plugin        # core + your own plugin
```

Optional extras on either package: `[embedded]` (the in-process FalkorDB), `[oracle-live]` and `[sql-all]` (live-DB drivers); `[all]` adds both drivers (`auryn-core[all]` also adds every plugin, the same as `falkordb-auryn[all]`).

## CLI

```bash
auryn ingest dir /path/to/repo --project-name MyApp   # auto-detect every language
auryn ingest repo https://github.com/you/repo.git --ref main
auryn sync                    # incremental resync of a repo's graph
auryn coverage collect        # run the suite once, recording which functions each test ran
auryn tests-for --merge-base origin/main   # the tests this branch needs
auryn view                    # open the viewer against the configured backend
auryn serve | stop            # run/stop the local FalkorDB daemon explicitly
auryn uninstall [--purge]     # reverse install
```

Omit `--host`/`--port` and it uses the backend from `auryn install`. Full reference: [docs/cli.md](docs/cli.md), or `auryn <command> --help`. Runnable walkthroughs live in [`demo/`](demo/).

## Documentation

| | |
|---|---|
| [Architecture](docs/architecture.md) | Plugin discovery, the ingest pipeline, delta-sync, backends. |
| [Graph model](docs/graph-model.md) | Labels, edges, ids, provenance, cross-repo linkage, and what each ingestor extracts. |
| [CLI reference](docs/cli.md) | Every command and flag. |
| [Adding a language](docs/adding-a-language.md) | A worked, line-by-line new ingestor. |
| [Docs index](docs/README.md) | Everything, including the ADRs. |

## Contributing

```bash
uv sync --group dev
uv run pytest --cov=auryn --cov-report=term-missing
```

Tests run against embedded FalkorDB by default, with no server and no Docker. Set `AURYN_TEST_BACKEND=server` for a real one. New language ingestors are very welcome: start at [CONTRIBUTING.md](CONTRIBUTING.md). Issues and pull requests are welcome too.

## Acknowledgements

The graph viewer is rendered with [VivaGraphJS](https://github.com/anvaka/VivaGraphJS) by
[Andrei Kashcha](https://github.com/anvaka), used under the BSD-3-Clause license. Thank you. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for it and the libraries it bundles.

<p align="center">If Auryn helps your agent, a ⭐ helps other developers find it.</p>

<div align="center">
<br>

Built by [FalkorDB](https://www.falkordb.com/) · [falkordb.com/products/codegraph-auryn](https://www.falkordb.com/products/codegraph-auryn)

</div>
