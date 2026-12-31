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
| **Use the graph** | `mcp`, `view`, `embed`, `embedder set`, `embedder show`, `embedder reset`, `impact`, `coverage`, `tests-for` |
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
every detected agent (e.g. Claude Code). Run inside a git repository, it also indexes that repo,
so the first agent session there starts with a graph.
- `--backend local|remote` — bundled falkordb-lite vs. an existing server (prompted if omitted).
- `--host/--port/--username/--password/--ssl` — the remote server (with `--backend remote`).
- `--trigger manual|commit|save` — how the graph is kept fresh after an edit (prompted if omitted).
- With the local backend, `install` also installs its database when it is missing: falkordb-lite
  is a package of its own (a download), fetched here, before the index, rather than
  unseen on first use. With `AURYN_AUTO_INSTALL=0`, or when the download fails, `install` names
  the command that installs it and starts no index; the install itself still succeeds.
  Where Auryn was installed with a plain `uv tool install falkordb-auryn`, `install` has uv add the
  database to the tool itself, as `uv tool install "falkordb-auryn[embedded]"` does, so that
  `uv tool upgrade` keeps it — an upgrade removes a package that is in a tool's environment and
  not among the tool's own requirements. Like an upgrade, this step removes the packages Auryn
  fetched on demand earlier (for embeddings, say); each is fetched again when it is next needed.
  Auryn itself, its Python and the tool's own settings stay as they are. This needs uv 0.12.14
  or newer. A tool installed from a folder, at a pinned version or with options of its own is
  left as it is, and so is one outside the folders uv keeps its tools and launchers in now, one
  where uv would now pick another Python than the tool's own, or one where uv has settings that
  a `uv tool install` goes by (a `UV_…` variable such as `UV_PYTHON` or `UV_CONSTRAINT`, or a
  `uv.toml` for the user or the machine): there, and where uv fails, the database is fetched as
  on any other install. Should uv leave the tool without Auryn itself, `install` stops with an
  error that names the command to run.
- `--git-info on|off` — collect local Git history and public GitHub metadata after ingestion
  (prompted if omitted; defaults to the saved setting, else off).
- `--include-deps on|off` — machine-wide default: also ingest dependency source (vendor,
  `node_modules`, …) on every ingest and resync (default: the saved setting, off). Makes graphs much larger.
- `--agents-md/--no-agents-md` — also write an Auryn block into `~/AGENTS.md` (off by default).
- `--no-agents` — set up only the backend: no agent's config is touched (each agent's user-wide MCP entry and Claude Code's hooks). Use it in CI, with a scratch `AURYN_HOME`, or from a throwaway environment, whose path would otherwise end up in every agent's config. The agents' entries don't carry `AURYN_HOME`, so registering them from a custom home prints a note.
- `--index/--no-index` — index the git repository the command runs in (prompted if omitted,
  default yes; with `--no-agents` the default is no). The question needs a terminal: where there
  is none and `-y` is not given (a script or an agent's shell that passes the other answers as
  options), `install` does not index, and one line says so. The question says what a yes does to the
  repo: with the `commit` trigger the index adds Auryn's resync block to the repo's git hooks. The
  index is `auryn ingest dir <repo>`, the same index an agent's `index_repository` builds, run as
  a process of its own with its output in `~/.auryn/run/index.log`. It registers the repo as its
  last step, once the graph can be queried; the deep pass and the embeddings go on after that. A
  repo that is already indexed is resynced instead (`auryn sync`, not asked about and not waited
  for), which changes nothing when the code hasn't changed. Its resync trigger is set up again (with
  `commit`, the git hooks, which `auryn uninstall` takes out). Outside a git repository, and in a
  home directory that is itself one, nothing is indexed and one line says how to index later. A
  failed index never fails the install: `install` shows each language's error (or the end of the
  log, when the index ended before its report) and the command to run again. For another repo, run `auryn ingest dir .` in it.
  When this install changes the backend, a registered repo's graph is still in the database used
  before: `install` builds it in the new one with `auryn sync --deep inline` (a plain `sync` is
  the fast pass alone), follows that run and sums it up like a first index.
- `--wait/--no-wait` — `install` follows the index for up to a minute, with a live progress line
  on a terminal, and ends with what was indexed (files per language, the repo's own functions and
  methods) and the index's line about the resync trigger (with `commit`: the git hooks it
  installed). After a minute, or on Ctrl-C, it stops following and the index runs on in the
  background. Each run ends its part of the log with a line of its own, `index <id> done` or
  `index <id> failed (exit code N)`: `install` prints the two to look for, since the log also
  holds earlier runs. `--no-wait` returns at once (for scripts). Open the agent once the index is
  done. One that is already open has to be closed and opened again: an agent connects to Auryn
  when it starts. In Claude Code, `claude --continue` keeps the conversation. A repo
  with no code, infrastructure files or Markdown that Auryn can read has nothing to index: `install`
  says so, and leaves the repo unregistered and its git hooks as they were. When its files need a plugin that is not
  installed, `install` names the plugin and the commands to run.
- `-y/--yes` — non-interactive (local backend unless `--backend` is given; an omitted `--trigger`
  or `--git-info` keeps the saved setting). Indexes the repository it runs in unless `--no-index`
  or `--no-agents` is given.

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
Stop the background deepen and embed daemons (with either backend), then the local bundled FalkorDB if running.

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

The deep pass of Go, Rust and TypeScript/JavaScript needs a tool Auryn doesn't ship: `scip-go`,
`rust-analyzer` or `scip-typescript`. Without it, calls are linked by name only. When one is missing,
`ingest` asks before it builds the graph whether to install it, and shows the command it would run
(`go install …`, `rustup component add rust-analyzer`, `npm install -g …`):
- Yes installs the tool, and the graph gets its exact links. If the install fails, the graph is built without it.
- No is remembered for that repo. The command is still shown after the ingest. To be asked again, delete
  the repo's entry under `[declined_tools]` in `~/.auryn/config.toml`. `auryn forget` on the
  repo deletes it too, also when no graph was built.
- Nothing is asked or installed without a terminal (CI, a script), with the output in a file or a pipe
  (`> ingest.log`, `2> errors.log`, `| tee`), or in the background (`&`). The command is only shown.
- When an agent builds the graph, it asks you in the chat. Only a no given in a terminal is remembered, so
  another session can ask again.
- It asks about a language that is at least a tenth of the repo's code files, or 50 files. Generated files
  are left out of both numbers. It doesn't ask when `go`, `rustup` or `npm` itself is missing.

Once a tool is installed by hand, run `ingest` again: an unchanged repo then gets only its deep pass.
`auryn install` asks the same before its first index. When an agent builds the graph
(`index_repository`), the answer it gets names the missing tools and tells it to ask you. Resyncs after a
commit or save never ask.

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
(default `off` = the fast freshness path) + connection options. `--if-registered` resyncs only
what is registered with the `commit` trigger at the path or inside its work tree, and nothing
otherwise — the form the git hooks run, so a linked worktree nobody ingested gets no graph.
A sync keeps the `--include-*/--exclude-*` filters and dependency policy the repo's ingest recorded.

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
placeholders rather than vanish — ADR 0004.) In a shared graph it also removes what only that repo
used outside its own ids — its `extern://` placeholders, framework routes, topics and HTTP endpoints —
and re-runs the post hooks, so the graph matches the other repos indexed without it. The repo's
registry entry and resync trigger go too, whether it was indexed from the CLI or an MCP tool.

After an upgrade that changes the graph schema for a language (1.0.0 did for Rust), the first
`ingest` or `sync` on the configured backend names each graph that needs rebuilding, once (a
`--host` DB is checked only until then). Auryn never deletes or rebuilds a graph by itself: `forget`
the repo (same connection flags; `--project <name>` in a shared graph; this drops its embeddings too,
which the re-ingest rebuilds unless embedding is off), then ingest it again with the same
`--graph-name`, `--project-name`, `--solution-name`, `--trigger`, `--include-deps` and filters —
`forget` drops the repo's registration, so none of them carry over.

### `graph copy|rename|expire|delete|info`
Whole graphs on the backend, for a CI job that gives each branch or pull request a graph of its own.
`AURYN_GRAPH=<name>` pins every other command to one graph -- over a repository's registered graph
too (`sync`, `forget`, `ingest`, `run`, `git-sync`, `tests-for`, `coverage`, the MCP server) -- so a
job never reaches another. An explicit `--graph-name` / `--graph` still wins. A pinned `ingest` or
`sync` leaves the checkout's registered graph as it was: a later unpinned `sync` goes where it went
before.
- `graph copy SRC DST [--expire 7d] [--replace]` — an atomic snapshot of `SRC`, recording on the
  copy where it came from and at which commit. The copy is made beside `DST` and renamed into place,
  so a failed copy leaves `DST` as it was (`--replace` overwrites an existing `DST`; without it, a
  `DST` another job creates meanwhile is not overwritten: the command fails). `--expire` is checked
  first and set on the copy before it is renamed into place. Move it to the branch's commit afterwards
  (`ingest repo . --ref SHA`: a delta sync).
- `graph rename SRC DST [--replace]` — atomic; drops any expiry. Publish a graph updated on the side:
  copy it to a staging graph, update that, then rename it over the original, so a reader never
  copies it half-updated.
- `graph expire NAME 7d` — delete it after this long. Writes don't extend it: refresh it each run.
- `graph delete NAME [--missing-ok]` — when the pull request closes.
- `graph info NAME [--json]` — its commit, where it was copied from and at which commit, its expiry.

### `stats`
How an agent is using the codegraph: MCP tool-call counts by operation, error rate, and result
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
(opt-out; `AURYN_AUTO_INSTALL=0`). Without `--model` it uses `AURYN_EMBED_MODEL`, then the
embedding API from `auryn embedder set`, then the built-in model. It refuses to add vectors to a
graph that another model embedded (each graph records its model); `--reembed` rebuilds it with the
new one. A graph embedded before graphs recorded their model is checked by its vector size only, so
after switching between two local models of the same size (`AURYN_EMBED_MODEL`) run `--reembed`
yourself: the size can't tell which model made its vectors. With the built-in model, semantic search is local-only: Auryn disables the telemetry that
onnxruntime and the Hugging Face hub ship on by default — it sets `ORT_DISABLE_TELEMETRY=1` and
`HF_HUB_DISABLE_TELEMETRY=1` before the model loads and also calls onnxruntime's telemetry-disable
API (the Windows TraceLogging path the env var doesn't cover), all automatically, no configuration
needed. To re-enable, export `ORT_DISABLE_TELEMETRY=0` yourself.

### `embedder set` / `embedder show` / `embedder reset`
Use your own embedding API instead of the built-in local model. Any server that answers
`POST <url>/embeddings` with `{"model", "input"}` fits: OpenAI, Ollama, vLLM, LM Studio, Hugging Face
TEI, or a LiteLLM proxy in front of another provider.

```bash
auryn embedder set --url http://localhost:11434/v1 --model nomic-embed-text \
  --query-prefix "search_query: " --document-prefix "search_document: "
auryn embedder set --url https://api.openai.com/v1 --model text-embedding-3-small --api-key-env OPENAI_API_KEY
```

`set` makes one test call and saves nothing if it fails. It reads the vector size from that call
and asks before code is sent off this machine (`--yes` skips the question; a `localhost` URL never
asks). The setting goes in the `[embeddings]` section of `~/.auryn/config.toml`, read by every Auryn
process: the CLI, the MCP server, the background embedder and the hooks. `--api-key-env` saves the
*name* of the variable that holds the key, never the key; each of those processes needs the
variable in its environment. Afterwards `set` lists graphs embedded with another model and offers
to re-embed them (`--reembed` / `--no-reembed`). The URL, its path and `--document-prefix` are part
of the model a graph records, so changing any of them counts as another model. `show` prints the
current embedder; `reset` removes the API. `AURYN_EMBED_MODEL`, when set, takes precedence over the
API in every process that sees it: `set` then saves the API but offers no re-embed, and `reset`
switches to that local model, not the built-in one. Unset it in your Auryn processes to use the API.
Auryn never follows a redirect from the API (it would carry the key); give the final URL. A query
string in the URL (`?api-version=...`) is kept after `/embeddings`. `set` warns when a key would go
to a non-local `http://` URL unencrypted, but still allows it for trusted internal networks.

If the API fails at search time, a hybrid `search_code` returns keyword matches and says why; a
semantic one returns nothing, with a hint to try `mode="lexical"`. A rejected key or a used-up
quota makes the background embedder drop that graph's request (one log line) rather than retry;
once the cause is fixed, run `auryn embed` (or re-ingest) to embed what was skipped. `auryn list`
shows the model each graph was embedded with.

### `impact`
"What will this change break?" — the blast radius of a diff. Diffs the working tree (or a git
range via `--base/--head`, or `--staged`), maps changed lines to graph symbols, and reports the
reverse-dependency closure: direct + transitive callers, API endpoints reached, tests covering it,
and cross-service consumers. Only the `+`/`-` lines count, never the context around them, and a
change inside a method maps to that method, not to its class — where the ingestor records line
spans (C# indexed without Roslyn has none, so its files show up under unmapped files; check them
before trusting a passing gate). Removed lines are read through the diff's old side, so deleting a
whole function reports that function while the graph still has it. A diff path is matched against the paths each repo stores
(relative to the folder it was indexed from): first as given, in the project indexed from the
folder git ran in if there is one, then with leading folders stripped toward a project indexed
from a folder of that name (a diff taken above the repo). The match as given comes first, so with
projects indexed at both `/w/workspace` and `/w/workspace/alpha`, a workspace diff's
`alpha/src/app.py` is the workspace project's file. A path several projects hold, with no one
of them picked by the folder git ran in, is mapped in each and flagged; once a project is known to come from the diffed folder, a path only other repos
hold stays unmapped. `--json` for a PR bot; `--fail-on none|any|cross-service|endpoint`
exits non-zero to gate a merge in CI; it also fails when the server capped the reads, or when a
file's synced version is unknown (`stale_files`: synced with uncommitted edits and changed again --
run `auryn sync`). `--path` (repo to diff), `--max-depth` (default 4),
`--graph-name` + connection options.

---

## Agent hooks

### `hook session-start` / `hook pre-tool-use`
Claude Code, Codex, GitHub Copilot and Cursor hooks that `auryn install` registers: at session start, a short note when the repo has
a graph, or, in a git repo of code that has none, a note that asks the agent to build it before a question
about how the code fits together; on an agent's first text search for a symbol, a nudge toward the graph.
Nothing is said outside a git repo, in a repo of documents or of infrastructure files alone, or where only a
folder of the repo is indexed.
Run by the agent, not by hand. (Not the same as the post-ingestion [`hooks`](#hooks).) `--agent codex`
words them for Codex, which skips new hooks until you trust them: open `/hooks` in Codex once after installing.
`--agent copilot` and `--agent cursor` word them for GitHub Copilot and Cursor, which need no approval.

### `coverage ingest`
Records which functions each test ran, from a per-test coverage run. The inputs:

- `--manifest FILE`, any language: a JSON map `{test id: coverage file}` (or a list of files per
  test), one test's coverage per file, in a standard format: **LCOV** (coverage.py `coverage lcov`,
  `llvm-cov export -format=lcov`, c8/Istanbul, coverlet), **Cobertura XML**, **istanbul JSON**
  (`coverage-final.json`), or a Go coverprofile.
  The format is read from each file's content, so formats can be mixed; relative file names are
  taken from the manifest's folder. Each file must hold one test's run: run each test alone (they run
  in parallel), or reset the counters between tests.
- `--pytest-json FILE`: `coverage json --show-contexts` of `pytest --cov --cov-context=test`,
  which records every test of a single run apart.
- `--lcov FILE`: one standard LCOV file holding every test, each record named by its test in
  `TN:` (as `lcov --test-name` writes it): no manifest needed.
- `--test-list FILE` (repeatable, one per runner; same formats as `tests-for --test-list`): marks
  the functions the runner lists as tests, whether or not coverage saw them, and unmarks those it
  no longer lists in its languages (renamed, deleted, disabled), dropping their COVERS edges. Can be
  given alone.

Marks
each test's Function/Method node (`is_test`, `test_ids`: the ids the test runner uses) and replaces
its `COVERS` edges, one to every function or method the test ran. Ingest the coverage of the tests
you ran; the other tests keep theirs. `COVERS` edges outlive a resync. They also follow the code when it is renamed,
moved to another file or has its signature changed: each test and covered function keeps a 64-bit
hash of its code with its own name masked out (`_body_hash`), and a resync that removes one
re-attaches its marks and edges to the one new function with the same name (a signature change) or
the same hash (a rename or move), renaming a test's runner ids to match. A rename together with an
edit is a removed test and a new one. A test whose run failed keeps
the coverage it had (a failed run stops early) and is selected again until it passes. A test the
recording saw (listed, ran or skipped) but found no function for in the graph is selected on every
change (`no node in the graph`) until a recording finds its function.
With `coverage collect` (pytest), code a test runs in a child process (a `multiprocessing` child, whatever its start
method, or a Python started by `subprocess`) is recorded as the test's: each such process measures
itself under the test that started it. A test that started a Python process whose coverage didn't
come back (killed, started with `-E`, another Python's coverage.py) is selected on every change
(`starts processes whose coverage wasn't recorded`) until a recording measures it whole. What a
child runs while it imports modules is treated like the test run's own import-time code: a test
covers the functions its child calls, not every function of the modules the child imports.
A function a test compiles with `torch.jit.script` (a module's `forward`, its submodules', the
functions they call) runs compiled, no Python line of it measured: the recording credits its body
to the test (or case) that compiled it, also when TorchScript had compiled it before, for another test.

`--order-check FILE` takes the same coverage from a second run in another test order; code whose
covering tests change with the order is flagged. Setup shared by a class's or module's tests (a
`setup_class`, a module-scoped fixture) is credited to whichever of them ran first, in the same
files in both runs: a change to it selects every test in those files, also the ones the coverage run skipped
or whose own body ran no project code (they still run the setup). Code that runs once per
process (a lazy compile, a cache fill, a singleton's setup) is credited to tests in different files:
a change to it selects every test.

### `coverage collect`
Runs the whole test suite with each test's coverage recorded apart, then ingests it (tests marked,
`COVERS` edges, which tests failed): no coverage files to produce or name. Run it where the suite
normally runs (its dependencies installed), on the commit the graph is at. Runners come from
`.auryn/tests.toml` when the repository has one, else are detected: **pytest** (a pytest
configuration or a top-level `conftest.py`; one run with per-test contexts), **Go** (every
`go.mod`; each package's test binary built once, each test run alone; a test that starts its own
test binary again as the program under test, as a `TestMain` that runs `main()` allows, is measured
in that process too, through `$GOCOVERDIR`; when the test kills such a process before it exits, what
it ran is lost and the test runs on every change (not on Windows, where such a kill goes unnoticed); a test that has the
go tool build or run code (`go test`, `go run`, `go build`, ..., itself or through a script) runs on every change
too, as what that code ran isn't recorded: unnoticed on Windows, and where the test starts go by its path
(`runtime.GOROOT()` + `/bin/go`) or with a PATH of its own; a test that skips here (`t.Skip`: a flag, a
platform) runs on every change until a recording sees it run), **Cargo** (a workspace or
package; test binaries built once with `-C instrument-coverage` in `target/auryn-cov`, each test run
alone and exported as LCOV; needs `rustup component add llvm-tools`), **Jest** and **Vitest** (a
`package.json` that depends on one, or a `jest.config.*` / `vitest.config.*`; the project's own
binary in `node_modules/.bin`, so install the dependencies first). A Jest or Vitest test is a test
**file**, by its repository-relative path: Jest runs the suite once and a reporter takes each file's
coverage, Vitest runs each file alone (it needs a coverage provider, `@vitest/coverage-v8`). The
file's Module node is the test, and the code a file runs as it loads (a module of constants) is
covered through its own Module node: a change there selects the test files that loaded it. A
changed test file runs; a new one is found by Jest's and Vitest's naming (`*.test.*`, `*.spec.*`,
`__tests__/`). A Jest run that records no coverage for any test file that passed stops the recording
with an error. That is a setup where Jest's coverage doesn't reach the tests: a custom `runner`
(`jest-light-runner` runs native ESM without Jest's instrumentation) or a `transform` that skips
babel-jest. **Jest without its coverage:** record each test file under c8 (Node's own V8 coverage,
written as LCOV) with a command runner:

```toml
[[runner]]
name = "jest"
kind = "command"
list = "npx jest --listTests"            # absolute paths: read as repository-relative test files
run = "npx c8 -r lcovonly -o {coverage_out}.d --temp-directory {coverage_out}.t npx jest --ci --runTestsByPath {id}; s=$?; mv {coverage_out}.d/lcov.info {coverage_out}; exit $s"
format = "lcov"
```

**Maven** and **Gradle** (a `pom.xml`, or a `settings.gradle(.kts)` / `build.gradle(.kts)`;
the wrapper `./mvnw` / `./gradlew` when the repository has one) run JUnit 5 tests (any JUnit Platform
engine, so JUnit 4 tests through the vintage engine too) in one `test` run: two Java agents join the
test JVMs (through `JAVA_TOOL_OPTIONS`, or a Gradle init script), JaCoCo's and a small one of
Auryn's whose JUnit listener takes the coverage after every test, and a separate step maps it to
source lines. A test is a method, `path::Class::method` (`path::Outer::Inner::method` for a
`@Nested` class); a test an abstract base class defines runs, and is selected, under each subclass.
A new test is found by its `@Test` (or `@ParameterizedTest`, `@RepeatedTest`, `@TestFactory`,
`@TestTemplate`) annotation. JaCoCo and the agents' dependencies are downloaded once from Maven
Central (checked by SHA-256) into `~/.auryn/cache/junit`; it needs a JDK (8 or newer, `JAVA_HOME` or
on `PATH`). Java is what this has been run on; Kotlin and Groovy tests are recorded but not yet
checked against their ingestors. Tests run in parallel
(`--jobs`, default the CPU count). `--dry-run` shows the runners and commands and runs nothing;
`--runner NAME` runs only that one (the other runners' tests keep their marks). Nothing is ingested
when a runner's list command fails, a configured runner lists no tests, a test passes without
writing its coverage, or more than half of a runner's tests fail -- and more than five (six tests with
four failures are still ingested; of a `--tests` run (with or without `--since`), which a bug in the
change can mostly fail, more than nine in ten, even when it names every test; a run that falls back
to the whole suite keeps the half) -- or pytest stops before every listed test ran (its own `-x` or
`--maxfail` in `addopts` is overridden): that is the wrong environment, and wrong
coverage is worse than none.

**In shards.** A suite CI already splits across a matrix (a pytest marker, a set of files, a
runner per job) is recorded the same way: each shard job runs `coverage collect --save DIR` (its own
part, e.g. `PYTEST_ADDOPTS="-m slow"`), which writes what the run recorded to DIR and touches no
graph. DIR holds standard files where a standard exists:

- `coverage.db`: a coverage.py data file. It has one dynamic context per test id, holding the lines
  the recording credits to that test: its own run, its fixtures' setup, its child processes, and the
  import of its modules. Code run outside every test is under the empty context. Fixture code that
  every test of the shard used is also under `|suite-fixture`; it counts as the whole suite's only
  if every shard's tests used it. Paths are repository-relative. `coverage combine` and `coverage report --contexts` read it.
- `junit.xml`: JUnit XML with a test suite per runner and a test case per test run. It gives the run's time when the test passed,
  `<failure>` when it failed, and `<skipped>` when it was skipped.
- `auryn-recording.json`: what no standard file holds. That is the tests the runners listed, the
  commit, whether the checkout was clean, the runners, `--tests`/`--since`, the format version,
  Auryn's per-test marks (`measured`, `unmeasured`, `unrecorded`, `skipped`), the tests recorded with
  no line, and the run's errors. It is written last.

Then one job, on the same commit, runs `coverage collect --merge DIR [--merge DIR...]` (a DIR may also
hold one folder per shard, as downloaded artifacts are). It combines the coverage with coverage.py's
own API, and writes the graph a single run of every shard's tests writes:

- The suite is the union of the shards' lists, so a test no shard lists is no longer listed.
- A test two shards ran keeps the coverage of both runs, is measured if either ran it, and failed if
  either failed.
- A parametrized test whose cases the shards split took the sum of its cases' times, as one run times
  it. A case both shards ran counts once, with the longer run.

The merge refuses, writing nothing to the graph:

- a shard whose run failed (it is saved with its errors);
- a folder without a finished recording (one a rerun left half-written included);
- shards of different commits, or of another commit than the checkout.

Shards run with `--tests` (and `--since`) re-record only those tests, as one `--tests` run does. The
merge job needs every shard to have run (`needs:` in GitHub Actions), since a missing shard's tests
would read as gone.

`.auryn/tests.toml` names the runners itself, for harnesses no build file reveals:

```toml
[[runner]]
name = "flow"
kind = "command"                         # or pytest | go | cargo | jest | vitest | maven | gradle (then `command` replaces the tool) | dotnet (below)
root = "tests/flow"
list = "python -m RLTest --list"         # prints one test id per line
run = "./run_one.sh {id} {coverage_out}" # runs one test, writes its coverage (lcov | cobertura | go)
format = "lcov"
jobs = 4
timeout = 600
always = ["tests/flow/test_fuzz*"]       # optional: test ids (fnmatch, from the repository's root) every `tests-for` selects
docs = ["tests/test_docstrings.py"]      # optional: tests `tests-for` selects when a docstring or a comment changes
tests = ["tests/flow/test_*.py"]         # optional: for a runner whose test ids are files, the files that are its tests
```

A **.NET** suite (xUnit v3 on Microsoft.Testing.Platform) is a `dotnet` runner. It names its test
projects: globs of project files, or of folders holding them, from the runner's root:

```toml
[[runner]]
name = "unit"
kind = "dotnet"
projects = ["test/*.Tests"]              # the test projects (a folder stands for its project files)
exclude = ["test/Slow.Tests"]            # optional: projects the globs match that this runner leaves out
args = "--max-threads 1"                 # optional: more arguments for each test application
build = true                             # default: `dotnet build` each project first
jobs = 4                                 # test classes at a time; 1 for a suite that shares a database
timeout = 1800                           # seconds per test class
query = "[(Suite=BVT)&(Provider=None)]"  # optional: the traits of an xUnit query filter, as a CI job filters
framework = "net10.0"                    # optional: the target framework of projects that build for several
```

It builds each project (`dotnet build`, with the `dotnet` on `PATH`), lists its tests
(`--list-tests`), then runs **each test class alone**, in a process of its own (`dotnet exec` of the
built application with `--filter-class`, the project's own `TestingPlatformCommandLineArguments` and
`args`), with a JUnit report (`--report-xunit-junit`). Coverage comes from Microsoft's
[`dotnet-coverage`](https://learn.microsoft.com/dotnet/core/additional-tools/dotnet-coverage): before
the runs, `dotnet-coverage instrument` rewrites every assembly the test projects build (each needs its
symbols, a `.pdb`), and every assembly with symbols in the output folder of any other application
the repository builds (a `bin/` folder holding a `*.runtimeconfig.json`, of the runner's `framework`
when it names one): a test that starts one as a process (a server, an older version of a service)
is then measured in that process too. This needs no profiler (there is none for arm64 Linux or macOS) and covers
optimized builds too. Each class
then runs under `dotnet-coverage collect`, which also covers the processes it starts, and its report
is converted to Microsoft's XML coverage format (`dotnet-coverage merge -f xml`). Cobertura holds the
same lines, but writing it took a recording 3.5 times as long as Auryn's former instrumenter, against
1.6 times with XML: each report lists every method of every assembly instrumented. No attribute
excludes a method (the tool's defaults leave out `[ExcludeFromCodeCoverage]`, `[DebuggerNonUserCode]`
and generated code). The tool is the `dotnet-coverage` on
`PATH`, else a pinned version that `dotnet tool install` puts in `~/.auryn/cache/dotnet-coverage` once.
The assemblies are put back afterwards. A test is a **class**, by its file:
`test/Foo.Tests/BarTest.cs::BarTest` (`::Outer::Inner` for a nested class; a partial class by the
file named after it). Its coverage is everything its process ran: its fixtures, and what the process
sets up once (a cache, a singleton), so no other class's order matters. A test method an abstract
base class defines runs, and is selected, under each class that extends it; a new or changed one
(`[Fact]`, `[Theory]` and xUnit's own kinds of fact such as `[ConditionalFact]`, `[Test]`,
`[TestMethod]`) selects those classes, whatever the coverage saw, and so does a new constructor,
`Dispose` or `InitializeAsync` of a base class. A class some of whose tests didn't run (skipped, or
filtered out by the project's own arguments, such as another platform's tests) runs on every change,
as a skipped test does. A project that builds for several target frameworks needs `framework` (it is
built with `dotnet build -f` and that framework's application runs). With `query`, the runner lists
only the tests the query's traits match and runs each class with `--filter-query
/*/<namespace>/<class>/<traits>` (xUnit takes no simple filter beside a query, so a project whose own
arguments use one is refused). Runners whose queries split one class between them record it in parts: record them together (one recording, or shards merged with `--merge`), not each into the graph alone, which would keep only the last part. Only xUnit v3 is supported (VSTest projects and other frameworks are
not yet).

**Build-time code.** A Roslyn source generator or analyzer runs inside the compiler, so no test's coverage names its code. A change to one runs the whole suite (`run_all`, "a build-time code generator/analyzer"), as a build file does. A project counts as one when it says `<IsRoslynComponent>true</IsRoslynComponent>`, when it packs its assembly under `analyzers/`, or when a project or MSBuild file references it with `OutputItemType="Analyzer"`. Sources it links in with `<Compile Include="../Shared/X.cs">` count too.

A process started from an application the repository doesn't build in place (one copied elsewhere
first, or built during the test) runs code no recording measures. If a suite does that, a fallback
is to list its classes in `always` so that they run on every change.

**Known limitation: state shared across processes.** Each class runs alone, once. Tests that share
state across processes through a persistent store (a database or file that whichever class runs
first creates, and the later ones find and clean) record only the path each class took in that run.
The class that created the store never covers the cleaning path, though in CI any class may take
either, so a change to that path may not select it. Mitigation: have the fixture create or clean its
store per class.

`always` is for tests one coverage recording can't bound -- a fuzzer sending random commands, a
test that samples its inputs: what they reach changes from run to run, so `tests-for` adds them to
every selection (matched against the runner's list with `--test-list`, else the recorded tests;
never a test the change deletes). It is read from the side `tests-for` selects -- `--head`'s commit,
the index with `--staged` -- and a malformed rule is an error, not skipped.

`docs` is for tests that check the documentation written in the code: a docstring linter, a test
that compares docstrings with signatures. They read docstrings without running the code, so no
coverage ties them to it, and a change that only touches docstrings or comments selects no test
otherwise. `tests-for` adds them whenever a changed line that is not blank is a docstring or a
whole-line comment, with code beside it or not. Read like `always`.

**Tests no runner lists.** After a recording of every runner (no `--runner`), Auryn looks in the
graph for test classes of the class-based languages (C#, and the JVM's) that no runner listed, in the
languages a runner listed tests for: a concrete class with a test method of its own or inherited
(`[Fact]`, `@Test`, ...). A test project no runner covers (an `exclude` glob that caught it, a
folder no runner is rooted at) has no coverage, so no change can be traced to it. `coverage collect`
warns, with a count per test project (the folder of the nearest `.csproj`, `pom.xml`, ... file) and
an example, and `tests-for` selects each of them on every change (`never recorded (no runner lists
it)`; also with `--test-list`), until a recording's runners list it. `tests-for --json` lists them in
`unrecorded_tests`. A top-level `unrecorded = ["test/Functional.Tests/*"]` in `.auryn/tests.toml`
(patterns on a test's id or its file) acknowledges the ones only another job runs: it silences the
warning, and they are still selected.

`tests` is for a runner whose test ids are files (a Tcl suite run one file at a time): the files that
are its tests, as patterns from the repository's root. No name marks such a file as a test, so a
pull request's new one would be unknown until a recording saw it, and only the tests near it would
run. `tests-for` selects each file the change adds or edits that a pattern matches: a new test file
runs itself, and not its folder's other tests. A deleted one selects nothing in its place (it is
reported in `removed_tests`). Nothing is run to find them, and it touches no other runner's tests.
Read like `always`.

### `tests-for`
The tests a diff needs (same `--base/--head/--staged` as `impact`): tests that `COVERS` a changed
function, changed and new tests, the tests known to run the nearest callers of a changed function
no coverage has seen (and for a method of a test class whose methods are the tests -- its setup,
teardown or a helper -- the tests of that class and of the classes extending it), the tests of a file whose module-level code changed (in Python, a function's
decorators and its non-literal default values and annotations count: they run at import -- but not
those of a test, or a plain module-level function, that a change only inserts into a test module under
a name the module didn't use, with pytest marks as its only decorators and a header that neither calls
nor rebinds the module's own names; a plain function also needs a new test beside it or a header that
can't fail. The new test is selected), and the tests under the
folder of a changed config/data file (every test for one at the top of the repository; a file the
coverage measured that no test ran a line of is code no test runs, listed in `uncovered`, and selects
only the tests that import it or whose files name it: a Python script nothing imports, or a file every
test's per-test report -- LCOV, Cobertura, Go, istanbul, Microsoft XML -- has with every count 0. So
does a new file, or one with no function in it (a Rust `mod.rs`), in a folder of such code no test runs
a line under, instead of the folder above it. A new Python module has no coverage yet. It selects the tests running the files that import it (directly, through other new files, or by an import the graph didn't link), the tests running a loader that goes through its folder by name (a package iterating `__path__`, a glob of its files, `import_module(f"pkg.plugins.{name}")`), a test naming it in a string, and, when its load-time code calls into the project (a registering decorator, a base class), the tests using what it imports. A script that imports it but that no recording measured counts only through the tests naming that script, or another such script naming it. It keeps the folder fallback when something else may load it: an `__init__.py`, `__main__.py` or `conftest.py`; a module named like a test file; a module a framework discovers by its name or place (`models.py`, `admin.py`, `tasks.py`, migrations, ...); a module of a folder with no `__init__.py`; a module named in a string by code; a module whose load-time code changes shared state (`sys.path`, the environment, another object); a module imported only from code loaded by name as the tests start, or from unmeasured code that a manifest or code names. A new top-level module named like an outside one (`json.py`) runs every test, because it may shadow that module. A changed constant there also selects the tests running
code or tests that name it, since a compiled language inlines it. A recording of per-test reports in
which a test was skipped or wrote no report, or one of only part of the suite or its runners, tells no
file untested; a test that failed doesn't stop it, its report counted (it runs on every change, "failed
last run") (pytest's coverage tells its own: the files of its `source` that no test ran a
line of); a file no report has at all (not built with coverage) still widens to the folders above it.
A new Python file, whoever imports it, also selects the tests that ran unchanged code which may load it:
code naming it (an import, a string), or loading or listing files by a computed name
(`pkgutil.iter_modules`, `import_module(name)`, `glob`, `os.listdir`). What a test module does as it loads
selects its tests and those importing it. Every test runs when such code is outside any function of
another module, in a `conftest.py`, in a configuration file or in a file no coverage measured.
A file renamed or moved, edited or not, selects the tests that ran its code, those importing it, and those
running code that still names its old path (an import, a string); every test, when a configuration file
still names it, or when it becomes, or was, a package's `__init__.py`. A moved runner or build setting
(`pytest.ini`, `package.json`, `go.mod`) selects the tests of both its folders; moved documentation, none.
The coverage is that of the build and platform it was recorded on: code only another feature set or
architecture runs looks untested there, as code they alone run in a measured file looks unrun. Record
each in a shard of its own and `--merge` them, and only what every shard saw unrun counts; a CI
pipeline's definition -- `.github/workflows/**`, a local action (`.github/actions/**`), `.gitlab-ci.yml`,
CircleCI, Azure Pipelines, Buildkite, Travis, AppVeyor, Bitbucket, a `Jenkinsfile`, ... -- runs every
test, since it can change the environment they run in (the Python version, environment variables,
install steps): `--json` lists it in `ci_workflow` and `run_all_reason` says so; a CI service's other
config -- `.github/dependabot.yml`, `codecov.yml`, a labeler's -- selects only the tests whose files, or
the code they run, name it, even beside code the tests run, such as `.github/scripts`), and for a Python module whose changed code runs at import
and has no function a test runs (dataclasses, constants) the tests importing it and the tests running
the code of the files that import it or use what it defines (every test when no file does), and every
test for a change to once-per-process code (see `coverage ingest --order-check`), and every test of
its package for a changed Go build directive (`//go:build`, `// +build`), and for a JavaScript lockfile (`yarn.lock` from Yarn 2+, `package-lock.json` from npm 7+, `pnpm-lock.yaml`) the tests of the workspaces whose dependencies now resolve differently, plus the tests that run their code (when the change reaches the lockfile's root workspace, or the lockfile can't be read: every test, or for a lockfile in a subfolder every test under it); docs (`*.md`, `*.rst`,
`README*`, `CHANGELOG*`, `docs/` -- but never a file under a tests or test-data folder, and never a
`.txt` by its suffix alone), licence files, `.gitignore`/`.gitattributes` and lint/format configs (`.golangci.yml`,
`.pre-commit-config.yaml`, `.flake8`, `ruff.toml`, `.eslintrc*`, ...) select nothing; a `pyproject.toml` whose change is only descriptive metadata (`[project]`'s `description`, `readme`, `keywords`, `classifiers`, `authors`, `maintainers`, `license`, `license-files`, `urls`, and Poetry's equivalents under `[tool.poetry]`), told by parsing both sides (values compared with their types), selects only what may read its metadata (the tests whose files name it, those running code that names it, and those whose files or code name its distribution beside `importlib.metadata` or `pkg_resources`), unless it is under a tests or test-data folder; any other change to it (a version, a dependency, an entry point, `requires-python`, `[build-system]`, any other `[tool.*]` table), or a side that doesn't parse, selects as any build file does. Prints one
test id per line, or `--json` with each test's reasons and `durations`: the seconds the last
recording measured for each test the run will run (every timed test on a full run), for a CI job to
split the run across machines by time. A key is the whole test, without a parameter case (`test_x`
for `test_x[1]`), with the time of all its cases. A test never timed is absent. `--fail-on-uncovered` exits 2 when the change
touches a function no test runs. When the change needs every test (`run_all` in `--json`: a build
file at the top of the repository, a submodule, once-per-process code), plain output prints nothing
and **exits 3**, with or without `--test-list` -- a script must run the whole suite then, not read
the empty output as "no tests". `run_all_code` in `--json` lists those of them that may change which functions a test runs: code the
graph holds, a file with a reason (`uv.lock (its code runs once per process)`), a dependency
file when any of the repository's code runs once per process or is shared setup, the coverage's commit
missing, `(.auryn/tests.toml couldn't be read)` (no complete selection then), and any file the code may
read (a root `settings.json`). The rest only change how the suite runs: CI and deployment configuration
(`.github/`, `.gitlab-ci.yml`, `codecov.yml`), lockfiles and requirements files, plugin manifests
(not a package manifest such as `pyproject.toml` or `package.json`: its entry points and settings
can change what runs). When those are all there is, a coverage recording can keep the coverage of the tests they
don't otherwise select, as the GitHub Action does with `full-recording: code`. `tests` is then still
the complete selection as if they hadn't changed, and `run_all_rest` gives its size (`selected_tests`
and the suite's `known_tests`, counted as `known_tests` is) and `time`; it is null otherwise. In a graph shared by several
repositories, `--project` (default: the registered project, else the folder's name) keeps
`tests-for` and `coverage` to this repository's tests.

The graph needn't be synced to the change: its functions are matched to the change's lines through
git, from the commit it was last synced at. A synced graph selects fewer tests for a function the change
adds or renames, which an older graph doesn't know: there it counts as code that runs as its file loads.
When it isn't known which version of a changed file the graph holds (synced with uncommitted edits, and edited
again since; a commit this clone doesn't have; a folder's sync of C#, Kotlin, PHP, Ruby or Swift, which records
no commit), all of the file's code counts as changed: every test that runs it is selected, and each of its
functions the graph has that no test runs is reported, with a note on stderr.

`--merge-base REF` diffs from where the branch left `REF` (e.g. `origin/main`): the branch's own
changes only, as a pull request shows them.

The coverage is of the commit it was recorded at. When that isn't the base (the base branch moved on
while its coverage was still being recorded), the change is counted from the coverage's commit by
default, so the base branch's changes since count too: a lockfile or a workflow another pull request
changed runs every test. `--own-changes` (with `--base`/`--head` or `--merge-base`) counts only
base..head, and runs every test the changes between the coverage's commit and the base select too:
from the first function a test enters that those changes touched, its run may reach this change by any
route (a dispatch table, a `getattr`) that no call edge or name shows, so none of them is left out. Only
their lockfiles and workflows no longer run every test. Code the base branch removed selects nothing.
When the coverage's commit is newer than the base (not an ancestor of it: a re-run of an old merge, a
branch checked out from before the recording), the graph also lacks what only the older code ran: the
tests that ran any code of the files the change touches run too, and every test runs when the change
touches code no recorded test runs, when the code under test has code no recorded test runs (what main
removed since: its tests' recordings lost it), or when the graph isn't known to hold the code under test. A
shallow clone can't show the ancestry, so the coverage counts as newer there; `--coverage-ancestor`
says the caller checked (the GitHub Action does, through GitHub's API). Every test runs too when
the change touches code no recorded test runs and the base's code changed since the coverage's commit
by changes that select no test. `--json` reports it as `coverage_commit_lag`:
the coverage's commit and how many tests those changes selected (`left_out` is always 0).

`--pytest-plugin DIR` also writes, into `DIR`, a pytest plugin (`auryn_select.py`, standard
library only, pytest 7+), the selection (`auryn_tests.txt`) and its Python test files
(`auryn_test_files.txt`), for a CI job that runs the tests in the project's environment, without
Auryn. Run pytest as usual, without the ids, and let the plugin keep the selected tests:

```bash
auryn tests-for --merge-base origin/main --pytest-plugin /tmp/sel > /dev/null && rc=0 || rc=$?
if [ "$rc" -eq 3 ]; then pytest                         # the change needs every test
elif [ "$rc" -ne 0 ]; then exit "$rc"
elif [ -s /tmp/sel/auryn_tests.txt ]; then PYTHONPATH=/tmp/sel pytest -p auryn_select
else echo "no test affected"; fi
```

Passing the ids themselves (`pytest <ids>`, `pytest @file`) stops pytest with "found no collectors"
(exit 4) when two ids come from a module skipped at import in that job (`pytest.importorskip` of an
optional dependency the recording environment had), and the rest of the list never runs. The plugin
collects only the selected test files (others aren't imported) and deselects every collected test
the selection doesn't list (reported as deselected), so such a module is reported as skipped. An
id naming a parameter case keeps that case only (`f.py::test_x[1]`), an id without one every case
of its test, a class, file or folder id every test in it; brackets in folder names and in cases
are fine, and an id matches with `/` or `\` and from the repository's root or pytest's rootdir.

With the plugin (or `--test-list`), a parametrized pytest test only some cases of which ran the
changed code is selected by those cases: a change to one model of a model zoo runs that model's
cases of each test, not every model's. The recording measures each case apart; the graph keeps,
on each `COVERS` edge that not every case ran, which cases ran it. `auryn_cases.txt` lists the
cases the recording measured of each test selected by case, and the plugin also runs any other case
of such a test it collects: a case added since (a new model), one skipped when recorded, one whose
id changes from run to run. With `--test-list` those are named instead. Without either, a test is
selected whole, as nothing would run them. A change to the test itself, its parameter list, a
fixture, code every case runs or code outside any function (a module runs once, under the first case importing it) selects every case; a case that failed last runs again alone, until a run of it passes. A `--test-list` turns this on only when it lists Python tests.
`known_tests` and the new `selected_tests` in `--json` then count cases (a test selected whole by
its measured cases), for a "run everything above N%" rule. `coverage collect --tests` keeps every
case of a listed case's test ($AURYN_SELECT_WHOLE_TESTS=1). When the selection names tests but none runs
here (their modules skipped at import, or outside the paths pytest was given), exit code 5 ("no
tests collected") becomes 0; a collection error or a failing test still fails. A selection that
doesn't fit the checkout never passes that way: when a selected Python test file doesn't exist
here (a container built from a subfolder, no `.git` above it), pytest runs every test; when a selected file is
collected but none of its tests matches, all of that file runs. The ids never reach a command line, so thousands of them are
fine (pytest 9 also refuses a path argument with `[...]` in it). Paths given to pytest still work:
the plugin narrows what they collect. `$AURYN_TESTS_FILE` points it at another list; a missing list
is an error (exit 4). When every test must run (exit 3) the lists are empty. The
FalkorDB/auryn-test-impact action exposes the folder as its `pytest-plugin-dir` output.

`--test-list FILE` (`-` for stdin) is the runner's own list of its tests, taken in the environment
that will run them: `pytest --collect-only -q`, `go test -list . ./...` (once per Go module),
`cargo test -- --list 2>&1`, `jest --listTests`, or one test id per line for any other runner (`--test-list-format`;
`auto` reads it from the content). With it, a function is a test because the runner lists it, not
because of its name: a new test is selected under every id the runner gives it (each subclass that
inherits a test method), a test-named helper is ordinary code, and a listed test with no function in
the graph (a framework whose tests are not named functions) runs when its file changes. Without it,
tests are recognised by their names and files. An id the runner's list does not have is left out (`not_listed` in
`--json`): the runner would refuse it.

A test the change removes -- deleted, or renamed (the new name is a new test) -- is reported
(`removed_tests`: its id and the functions it ran) once the graph is resynced to the change, and
the functions no test runs any more join `uncovered`, until coverage is next ingested. A deleted
test file selects nothing in its place; a deleted file that is no test (a helper, test data) still
selects its folder's tests.

---

## Examples

```bash
auryn install -y                       # local backend, register the MCP server, index this repo
auryn install -y --no-wait             # …without waiting for the index (it runs on in the background)
auryn install -y --no-index            # …without indexing the repo it runs in
auryn ingest dir .                     # ingest the current repo (all languages)
auryn ingest --graph-name system dir . # …into a SHARED graph (cross-repo edges; see demo/multi-repo)
auryn list                             # what's ingested
auryn sync .                           # incremental resync after edits
auryn stats --since 24h                # how the agent used the graph today
auryn view                             # browse it in the web UI
auryn view --public --host 0.0.0.0      # a viewer anyone can reach: graph reads only (see deploy/code-graph)
auryn run sql --dsn postgresql+psycopg2://u:p@host/db --database-name shop
auryn forget . --dry-run               # preview removal
auryn forget . --keep-registration --yes && auryn sync .   # rebuild with the same graph, project, trigger
```
