# Changelog

All notable changes to Auryn are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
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

### Fixed
- **A session in a folder of repos that share one graph gets that graph** (#900). An agent started in
  a plain folder above several repos ingested with the same `--graph-name` (a multi-repo workspace)
  used to get no graph: `auryn mcp` opened an empty `<folder>-<hash>` graph and the SessionStart hook
  and grep nudge stayed silent. Now such a folder resolves to the graph of the registered repos below
  it, when at least two lie below and all share one named graph; repos in different or default
  graphs still give no graph, and a session inside a repo keeps that repo's own registration.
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
- **BREAKING (MCP output): the traversal tools return compact text by default**, not JSON. A
  client that parses the old structured records must pass `format="json"` to `who_calls`,
  `callees`, `impact_of`, `trace_entrypoint`, `locate` and `get_context` to get the full-record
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
