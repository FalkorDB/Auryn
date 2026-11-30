---
name: auryn
description: "Use for any structural question about a codebase — where a function/class/module is defined; who calls X or what X calls; everything that depends on a symbol; what will break, what's affected, or how risky it is to change or refactor a function, type, or field (change impact / blast radius); the call path between two functions (does X reach Y, and how); or tracing what an entry point / endpoint / function drives end to end. Prefer this over grepping and reading whole files: it queries a persistent code graph via the `auryn` MCP server and returns the precise answer -- with file:line and the code at each call site -- in a single call, without pulling files into context. If the `auryn_*` tools aren't already listed, they're deferred — load them first with the ToolSearch tool (query \"auryn\")."
---

# Auryn

The working repository can be indexed into a queryable code graph (FalkorDB) exposed by the
`auryn` MCP server. **The graph is the map — use it to *find*, not to *search*.** A
single query returns the exact structural answer with ids; reading and grepping whole files
to reconstruct the same fact is slower, costs far more tokens, and is easy to get wrong.

## When to reach for it

Any question about structure or relationships: "where is X", "who calls X / what depends
on it", "what does X call / depend on", "does X reach Y, and how", "what breaks if I change
X", "what does this endpoint/handler do end to end", "list the public API / entry points".

## Workflow

0. **Load the tools if needed.** If the `auryn_*` tools aren't in your tool list, they're
   deferred — call the `ToolSearch` tool (`select:mcp__auryn__ask`, or query "auryn") to load
   them first.
1. **`ask(query)`** — the question in plain words or just a symbol name ("who calls
   parse_config", "what breaks if save_user changes", "path from a to b"): one call, a compact
   answer. Each line is `L<line>  name(signature)` under its file, and under each caller its
   call line and code (`call L<n>: <code>`) — your file:line evidence. Use the narrower tools
   below when you need a specific traversal; they all take names as well as ids.
2. **`locate(name=...)`** — find the symbol; or **`search_code(query=...)`** when you don't
   know its name. A `locate` line already has the file, `L<line>` and the signature
   (`format="json"` adds `line_end` and the `id`). A `search_code` hit has the `id`,
   `qualified_name` and a `snippet` only: call `get_context(id)` before citing its location.
3. Answer with the smallest tool that fits:
   - **`who_calls(id)`** / **`callees(id)`** — callers / callees, with the call line and code
     of each call. `max_depth` for transitive; `format="json"` gives each edge's `file`,
     `lines` and `sites` (`{line, code}`).
   - **`get_context(id)`** — a compact view: location, signature, a numbered preview, and
     callers/callees with call sites. **`get_context(id, lines="a-b")`** returns exactly those
     numbered source lines, so you rarely need to open the file.
   - **`find_path(from_id, to_id)`** — how two symbols connect (`edge_types=["CALLS"]` for a
     pure call chain).
   - **`impact_of(id, direction=...)`** — change blast radius across "uses" edges.
   - **`trace_entrypoint(id)`** — the full call-closure of a handler, function or
     `APIEndpoint`.
4. If a query comes back empty, **`auryn_status`** tells you whether the graph has data;
   **`index_repository(path=".")`** builds it once.

## Rules

- Prefer a graph query over grepping; cite the `file_path:line` and code the answer gives.
- Open a file only for lines the answer doesn't show.
- The graph is honest about confidence: call/inheritance edges carry `resolution`
  (resolved | inferred | external). Trust `resolved` over `inferred`, and say so when it
  matters. Check `truncated` on traversal results before calling them complete.
- `AURYN_MCP_TOOLS=all` adds the admin/escape-hatch tools (`list_graphs`, `use_graph`,
  `get_schema`, `run_cypher`, `impact_of_diff`, `ingest_repository`).
