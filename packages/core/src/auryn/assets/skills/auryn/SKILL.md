---
name: auryn
description: "Use for any structural question about a codebase — where a function/class/module is defined; who calls X or what X calls; everything that depends on a symbol; what will break, what's affected, or how risky it is to change or refactor a function, type, or field (change impact / blast radius); the call path between two functions (does X reach Y, and how); or tracing what an entry point / endpoint / function drives end to end. Prefer this over grepping and reading whole files: it queries a persistent codegraph via the `auryn` MCP server and returns the precise answer -- node connections with their file:line locations -- in a single call, without pulling files into context. If the `auryn_*` tools aren't already listed, they're deferred — load them first with the ToolSearch tool (query \"auryn\")."
---

# Auryn

The working repository can be indexed into a queryable codegraph (FalkorDB) exposed by the
`auryn` MCP server. **The graph is the map — use it to *find*, not to *search*.** A
single query returns the exact structural answer with ids; reading and grepping whole files
to reconstruct the same fact is slower, costs far more tokens, and is easy to get wrong.

## When to reach for it

Any question about structure or relationships: "where is X", "who calls X / what depends
on it", "what does X call / depend on", "does X reach Y, and how", "what breaks if I change
X", "what does this endpoint/handler do end to end", "list the public API / entry points".

## Workflow

0. **Load the tools if needed.** If the `auryn_*` tools aren't in your tool list, they're
   deferred — call the `ToolSearch` tool (query "auryn", or `select:` with the exact name:
   `mcp__auryn__related` after `auryn install`, `mcp__plugin_auryn_auryn__related` with the
   Claude Code plugin) to load them first. In Codex that tool is `tool_search`. In GitHub Copilot
   it is `tool_search_tool`, and the names look like `auryn-related`. In Cursor, call them on the
   `user-auryn` server.
1. **FIND a node → its id.** **`locate(name=...)`** by name (a line has the file, `L<line>` and
   the signature; `format="json"` adds `line_end` and the `id`), or **`search_code(query=...)`**
   by meaning when you don't know the name (a hit has the `id`, `qualified_name` and a `snippet`).
   `related` and `path_between` also take a name in place of an id; `get_entities` takes ids only
   (from `search_code`, `path_between`, or `locate` / `related` with `format="json"`).
2. **EXPLORE from an id.**
   - **`related(node_id, direction, edge_types?, max_depth?)`** — the SET of nodes connected to one
     node. `direction="in"` = nodes pointing AT it (callers over `CALLS`, subtypes over
     `EXTENDS`/`IMPLEMENTS`, what-breaks-if-it-changes); `direction="out"` = nodes it points at
     (callees, supertypes). `edge_types` blank = calls and every other use, such as type references
     and subtypes (for a class or file: its own and those of its methods/functions); name types to
     follow only them, e.g. `["CALLS"]` or `["EXTENDS","IMPLEMENTS"]`, or a structure link, e.g. `["IMPORTS"]`.
     Raise `max_depth` for transitive (e.g. all subtypes). One call, not many hops; the answer lists every
     node, one line each with its file and line (direct callers with their call line), and names
     the links it did not follow; `format="json"` gives ids to hydrate with `get_entities`.
   - **`path_between(from_id, to_id)`** — how two specific nodes connect (does X reach Y, and how;
     `edge_types=["CALLS"]` for a pure call chain). It searches up to `max_depth` hops (default 8,
     limit 10), from `from_id` to `to_id` only unless `directed=false`: raise `max_depth` for a long
     chain, and report `found: false` as "no path within N hops" in the direction and edge types
     searched, not "no path". If the answer also has `stopped_at_limit: true`, the search ran out of
     budget first: say it stopped before completing, not that no path exists.
3. **HYDRATE ids.** **`get_entities([ids], fields?)`** — the full records (or just the `fields`
   you name) for a list of ids. Omit `fields` for the whole node incl. source.
4. **AGGREGATE or anything bespoke.** **`run_cypher(query)`** — call **`get_schema()`** first for
   the labels + edge types (e.g. "which interface has the most implementations").
   If a query comes back empty, **`auryn_status`** tells you whether the graph has data;
   **`index_repository(path=".")`** builds it once.

## Rules

- Prefer a graph query over grepping; cite the `file_path:line` and code the answer gives.
- Open a file only for lines the answer doesn't show.
- The graph is honest about confidence: call/inheritance edges carry `resolution`
  (resolved | inferred | external). Trust `resolved` over `inferred`, and say so when it
  matters. Check `truncated` on traversal results before calling them complete.
- If `ask` is in your tool list (Codex, GitHub Copilot and Cursor have it), call it first for a question about a symbol you can
  name: one call in plain words returns the lines and code. For subtypes, use `related`.
- `AURYN_MCP_TOOLS=all` adds `ask` where it's missing, and the admin/escape-hatch tools
  (`list_graphs`, `use_graph`, `impact_of_diff`, `ingest_repository`).
