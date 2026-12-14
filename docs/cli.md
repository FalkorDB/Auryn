# `auryn` CLI reference

Every command is also self-documenting: `auryn <command> --help` (or `python -m auryn
<command> --help`). This page is the consolidated map of the whole surface.

The commands fall into seven groups:

| group | commands |
|-------|----------|
| **Set up / tear down** | `install`, `uninstall`, `serve`, `stop` |
| **Ingest** | `ingest dir`, `ingest repo`, `quickstart`, `run <ingestor>`, `git-sync <ingestor>`, `git-info sync`, `enrich` |
| **Hooks** | `hooks list`, `hooks new`, `hooks enable`, `hooks disable` |
| **Keep fresh** | `sync`, `watch` |
| **Manage what's ingested** | `list`, `forget`, `stats` |
| **Use the graph** | `mcp`, `view`, `embed`, `impact` |
| **Agent hooks** | `hook session-start`, `hook pre-tool-use` |

**Shared FalkorDB connection options** (on the connecting commands): `--host`, `--port`,
`--username`, `--password`, `--ssl`, and (where a single graph is targeted) `--graph-name` (the
`git-info sync`/`git-info watch` commands spell this option `--graph`).
Omit them and the command uses the backend chosen at `install` time (a local bundled FalkorDB is
started on demand); the default graph is one per repository/directory.

---

## Set up / tear down

### `install`
Set up Auryn on this machine: choose a FalkorDB backend and register the MCP server with
every detected agent (e.g. Claude Code).
- `--backend local|remote` — bundled falkordb-lite vs. an existing server (prompted if omitted).
- `--host/--port/--username/--password/--ssl` — the remote server (with `--backend remote`).
- `--trigger manual|commit|save` — how the graph is kept fresh after an edit (prompted if omitted).
- `--git-info on|off` — collect local Git history and public GitHub metadata after ingestion
  (prompted if omitted; defaults to the saved setting, else off).
- `--include-deps on|off` — machine-wide default: also ingest dependency source (vendor,
  `node_modules`, …) on every ingest and resync (default: the saved setting, off). Makes graphs much larger.
- `--agents-md/--no-agents-md` — also write an Auryn block into `~/AGENTS.md` (off by default).
- `-y/--yes` — non-interactive (local backend unless `--backend` is given; an omitted `--trigger`
  or `--git-info` keeps the saved setting).

### `uninstall`
Reverse `install`: stop the local server and deregister Auryn from every agent.
- `--purge` — also delete `~/.auryn` (config **and all graphs**). It is kept, with the agent on
  record, when an agent can't be deregistered: fix that and re-run, or add `--force`.
- `--force` — finish even when an agent can't be deregistered (its CLI is gone for good): forget it anyway.
- `--yes` — skip the confirmation prompt.

### `serve`
Run the local bundled FalkorDB (falkordb-lite) in the foreground.
- `--port` — default: a random free loopback port. `--db-path` — default: `~/.auryn/store.db`.

### `stop`
Stop the local bundled FalkorDB daemon if running (no-op for a remote backend).

---

## Ingest

Two families:

- **`ingest` / `quickstart`** — the multi-language endpoint. Auto-detects and ingests **every
  supported language** under a source in one pass. This is how the file-based languages
  (Python, TypeScript/JS, C#, Java, Kotlin, C, C++, CUDA, Go, Rust, PHP, Julia, Ruby, Swift, Bash,
  Lean 4, PL/SQL) are ingested — detected by file suffix; only C# and PL/SQL also have a named
  command (below).
- **`run <ingestor>` / `git-sync <ingestor>`** — a single named ingestor, for sources that aren't
  just "a directory of files": live databases, an Oracle export, or when you want one language in
  isolation. Registered ingestors: `sql`, `oracle`, `oraschema`, `plsql`, `csharp` (`run`) and
  `csharp`, `plsql` (`git-sync`).

### `ingest dir <path>`
Ingest every supported file under a local directory, recursively (no git required). Re-running
derives a precise delta.

Options on the `ingest` group go **before** `dir`/`repo`: the connection options, `--graph-name`
(default: one graph per repo/dir; set it to put several codebases in one graph), and
`--include-deps/--no-include-deps` (override the install-wide dependency-source setting for this
ingest), e.g. `auryn ingest --graph-name system dir .`. The options of `dir` itself:

- `--project-name` (default: dir name), `--solution-name`.
- `--trigger manual|commit|save` — resync trigger registered for this repo.
- `--include-ext/--exclude-ext`, `--include-dir/--exclude-dir` — repeatable white/black-lists.
- `--skip-hook/--only-hook` (repeatable) — per-run post-hook overrides (see [hooks](#hooks)):
  `--skip-hook` drops a hook for this run, `--only-hook` runs exactly those (ignoring disables).
  `--force-hooks` runs the selected hooks even when nothing changed.
- `--deep async|inline|background|off` — deep semantic pass for two-phase languages (Python via
  Jedi, C# via Roslyn, Rust via rust-analyzer, TypeScript/JS, Go, Java and C++ via SCIP indexers,
  Lean via `lake`; Java, C++ and Lean only with `AURYN_SCIP_JAVA` / `AURYN_SCIP_CLANG` /
  `AURYN_LEAN_LAKE` set): `async` (default: return on the fast graph and deepen in a detached
  daemon; an explicit `--host`, include/exclude filters or `--solution-name` fall back to
  `inline`), `inline` (fast then deep, synchronous),
  `background` (an in-process thread, for long-lived processes only), `off` (fast structural
  only — much quicker; no .NET SDK needed for C#).
- `--workers N` — parse-pool size (default: CPU count).

Python's fast and deep passes use the same filtered file list, honoring the include/exclude
options and, for local git working trees, `.gitignore`. Generated files and vendored directories
(including CMake's `_deps/` downloads) are skipped by default; set `AURYN_INCLUDE_GENERATED=1`
to include them. To omit all dependencies explicitly, use `--exclude-dir deps`.
Python 2 source is not supported by the Python 3 parser: such files are logged and skipped,
not executed. Invalid escape sequences in otherwise parseable Python files produce
`SyntaxWarning` diagnostics with the source filename and line number.

### `ingest repo <repo_uri>`
Like `ingest dir` but for a git repository — a remote URI is `git clone`d into the current
directory first. Same `--project-name/--solution-name/--trigger/--include-*/--exclude-*/--deep/--workers`
options, plus `--ref` (branch/tag/commit; default: the repo's default branch, or for a local path the branch it has checked out). A local path is
ingested at that ref, so `--deep async` runs inline.

### `quickstart [<path>]`
Zero-setup: ingest `PATH` into an **embedded** FalkorDB and open the viewer — no server, no Docker.
- `--db-path` (default: `<path>/.auryn/graph.db`), `--graph-name`, `--project-name`.
- `--host/--port` (viewer bind), `--no-open`, and the same `--include-*/--exclude-*/--deep` filters.

### `run <ingestor>` (shared: `--host/--port/--username/--password/--ssl/--graph-name`)
With no `--host`, `run` and `git-sync` use the configured backend (the local one starts on demand),
like every other command. `--port`, `--username`, `--password` and `--ssl` need `--host`.

- **`run sql`** — reflect a live SQL database's schema (tables, columns, FKs, indexes,
  constraints, views, sequences). `--dsn` (SQLAlchemy URL), `--database-name`, `--schema` (repeatable).
- **`run oracle`** — Oracle PL/SQL from a **live** DB (packages, procedures, functions, triggers,
  types). `--dsn` (python-oracledb), `--database-name` (**must match `run sql`'s** to link),
  `--schema` (repeatable). Run `sql` first.
- **`run oraschema`** — reconstruct an Oracle schema catalog from a Redgate-style export folder.
  `--path` (export root), `--database-name`, `--strict` (+`--diagnostics-dir`), `--workers`,
  `--max-parse-seconds`.
- **`run plsql`** — a directory of PL/SQL **source files** (also extracts SQL DDL). `--path` or
  `--files-from FILE|-`, `--project-name`, `--strict` (default on; `--no-strict` for best-effort)
  `--diagnostics-dir`, `--workers`, `--max-parse-seconds`.
- **`run csharp`** — a C# codebase (classes, interfaces, methods, API endpoints, DTOs). `--path`,
  `--project-name`, `--solution-name`, `--target-framework`, `--dto-suffix` (repeatable), `--workers`.

### `git-sync <ingestor>` (shared connection options as `run`)
Ingest (first run) or move (every run after) a **git-tracked** project's graph to `--ref`.
- **`git-sync csharp`** — `--repo-uri`, `--project-name`, `--solution-name`, `--target-framework`,
  `--ref`, `--dto-suffix`, `--workers`, `--engine roslyn|treesitter` (roslyn = semantic + DI, needs
  the .NET SDK; treesitter otherwise).
- **`git-sync plsql`** — `--repo-uri`, `--project-name`, `--solution-name`, `--ref`, `--workers`.

### `enrich <path>`
Run post-ingestion **enrichment passes** over an already-ingested graph — they read a specific
input file under `PATH` (unfiltered) and synthesize derived edges onto what the language/DB
ingestors already built (e.g. the C#↔PL/SQL message-routing seam). Run it **after**
`run sql`/`run oracle`/`ingest`. `--only <name>` (repeatable) runs specific enrichments;
`--skip <name>` (repeatable, applied after `--only`) drops some; each is idempotent. Plus the
shared connection + `--graph-name` options.

> Enrichments run **automatically** at the tail of every `ingest` and every incremental `sync`
> (see [Hooks](#hooks)); `enrich` is the manual, unfiltered-input rerun for an already-ingested graph.

---

## Hooks

Post-ingestion **hooks** (a.k.a. graph enrichments) are passes that run after the language
ingestors finish — on **every** `ingest` **and** every incremental `sync` — reading the finished
graph and synthesizing derived nodes/edges (e.g. the C#↔PL/SQL routing seam). Two sources, one
registry: **plugins** shipped as `auryn.enrichments` entry points, and **local** drop-in files
under `~/.auryn/hooks/*.py`. A local file just defines `run(writer, repo, target_sha)` — no
packaging, no install. See [authoring-a-hook.md](authoring-a-hook.md).

### `hooks list`
Show every registered hook: name, phase, run order, source (`plugin`|`local`), and whether it's
enabled. `--repo <path>` shows enabled/disabled as it applies to that repo. Broken local files are
reported too.

### `hooks new <name>`
Scaffold a local hook at `~/.auryn/hooks/<name>.py` from a starter template (idempotent
`run` stub). `--force` overwrites.

### `hooks disable <name>` / `hooks enable <name>`
Turn a hook off/on. Persists to `config.toml` — **install-wide** by default, or **per-repo** with
`--repo <path>` (additive to the install-wide set). Default is opt-out: a hook runs unless disabled.
For a one-off run, use `ingest`'s `--skip-hook`/`--only-hook` instead of persisting.

---

## Keep fresh

### `sync [<path>]`
Resync a repo's graph **incrementally** — the target of the commit hook / save watcher (ADR 0002).
Reads the git diff + graph blast radius; re-parses only what changed. Post [hooks](#hooks) run at
the tail (honouring install-wide/per-repo disables). `--deep off|inline|background`
(default `off` = the fast freshness path) + connection options.

### `git-info sync [<path>]`
For a repository verified as **public** on GitHub, collect all reachable commits, contributors, local
branches/tags, issues, pull requests, releases, and remote tags. A private or unverifiable repository
contributes nothing — the entire layer (local history included) is skipped. Git information collection is opt-in
through `auryn install --git-info on`; when enabled, normal ingestion also refreshes it. `git-info
enable [<path>]` changes the machine-wide setting and immediately syncs that checkout. `git-info disable`
turns it off and removes Git-information nodes from existing graphs without touching code nodes.
`git-info watch --interval <seconds>` is a **multi-project** daemon: each interval it force-refreshes
GitHub metadata for **every registered repository across every graph** (re-reading the registry each
tick, so newly ingested repos are picked up automatically), so new issues/PRs/releases/CI are seen even
when the code isn't changing. Pass a `<path>` to watch a single checkout instead. One watcher runs per
machine (a second invocation exits immediately); run it in the foreground under a process manager
(systemd, nohup, a container) alongside the ingest client.

### `watch`
The save-trigger watcher daemon: resyncs a repo's graph when its files change (ADR 0003).
- `--foreground` (run in this process, blocking), `--stop`, `--status`. Normally managed
  automatically when the `save` trigger is chosen at install.

---

## Manage what's ingested

### `list`
List the repos ingested into the backend, with languages, commit shas, and node/edge counts.
Connection options only.

### `forget [<path>]`
Delete an ingested repo from the graph — the counter to `ingest`. Give a `<path>`, or `--graph`
(by graph name) / `--project` (one project in a shared multi-repo graph). `--dry-run` shows what
would be deleted; `--yes` skips the prompt. (Cross-repo references into the removed repo demote to
placeholders rather than vanish — ADR 0004.)

After an upgrade that changes the graph schema for a language (1.0.0 did for Rust), the first
`ingest` or `sync` on the configured backend names each graph that needs rebuilding, once (a
`--host` DB is checked only until then). Auryn never deletes or rebuilds a graph by itself: `forget`
the repo (same connection flags; `--project <name>` in a shared graph; this drops its embeddings too,
which the re-ingest rebuilds unless embedding is off), then ingest it again with the same
`--graph-name`, `--project-name`, `--solution-name`, `--trigger`, `--include-deps` and filters —
`forget` drops the repo's registration, so none of them carry over.

### `stats`
How an agent is using the code graph: MCP tool-call counts by operation, error rate, and result
sizes — visibility into how well the graph is being used. Reads the local usage log only.
- `--since 30m|24h|7d|<ISO>`, `--graph <name>`, `--by tool|op|session|graph`, `--json`.

---

## Use the graph

### `mcp`
Serve an MCP server exposing curated, read-only-by-default tools over one graph (stdio transport) —
the agent access layer. `--graph-name` (default: one per repo, from `CLAUDE_PROJECT_DIR`/cwd) +
connection options. Normally launched by the agent, not by hand.

### `view`
Serve a web UI for browsing every graph on a FalkorDB instance. `--host/--port` (viewer bind) and
`--falkordb-host/--falkordb-port/--falkordb-username/--falkordb-password/--falkordb-ssl`.
Bound to loopback (the default), the viewer answers only loopback Host names (`localhost`,
`127.0.0.1`) and the `--host` name itself; any other name gets 403 "Host not allowed". Through an
SSH port forward, open it as `localhost`. A name that resolves to loopback on the viewer's own
machine (an `/etc/hosts` alias there) works when given as `--host`.

### `embed`
Build vector + full-text indexes for a graph's callables/types/files — what powers the MCP
`search_code` (hybrid: lexical + semantic) tool. Idempotent (only un-embedded nodes are
processed). `--model` overrides the local embedding model; `--reembed` rebuilds everything (after
a model change); `--graph-name` + connection options. The local model auto-installs on first use
(opt-out; `AURYN_AUTO_INSTALL=0`). Semantic search is local-only: Auryn disables the telemetry that
onnxruntime and the Hugging Face hub ship on by default — it sets `ORT_DISABLE_TELEMETRY=1` and
`HF_HUB_DISABLE_TELEMETRY=1` before the model loads and also calls onnxruntime's telemetry-disable
API (the Windows TraceLogging path the env var doesn't cover), all automatically, no configuration
needed. To re-enable, export `ORT_DISABLE_TELEMETRY=0` yourself.

### `impact`
"What will this change break?" — the blast radius of a diff. Diffs the working tree (or a git
range via `--base/--head`, or `--staged`), maps changed lines to graph symbols, and reports the
reverse-dependency closure: direct + transitive callers, API endpoints reached, tests covering it,
and cross-service consumers. `--json` for a PR bot; `--fail-on none|any|cross-service|endpoint`
exits non-zero to gate a merge in CI. `--path` (repo to diff), `--max-depth` (default 4),
`--graph-name` + connection options.

---

## Agent hooks

### `hook session-start` / `hook pre-tool-use`
Claude Code hooks that `auryn install` registers: at session start, a short note when the repo has
a graph; on an agent's first text search for a symbol, a nudge toward the graph. Run by the agent,
not by hand. (Not the same as the post-ingestion [`hooks`](#hooks).)

---

## Examples

```bash
auryn install -y                       # local backend, register the MCP server
auryn ingest dir .                     # ingest the current repo (all languages)
auryn ingest --graph-name system dir . # …into a SHARED graph (cross-repo edges; see demo/multi-repo)
auryn list                             # what's ingested
auryn sync .                           # incremental resync after edits
auryn stats --since 24h                # how the agent used the graph today
auryn view                             # browse it in the web UI
auryn run sql --dsn postgresql+psycopg2://u:p@host/db --database-name shop
auryn forget . --dry-run               # preview removal
```
