---
name: auryn
description: >-
  Answer structural questions about the current codebase with Auryn's code graph: find a symbol,
  trace its callers or callees, follow a call path, or assess change impact. Use the Auryn MCP
  tools instead of searching files to reconstruct code relationships.
---

# Auryn

Use the Auryn MCP tools bundled with this plugin to answer structural questions about the current
repository. In Antigravity, each tool's name carries the prefix `auryn_auryn_` (for example
`auryn_auryn_locate`); the steps below use the names without it.

## Workflow

1. Use `locate` with `format="json"` to find a symbol by name, or `search_code` to find code by
   meaning. These return graph IDs and file locations (plain `locate` output has no IDs).
2. Use `related` to find direct or transitive callers and callees. Direction `in` finds nodes
   pointing to the selected node; `out` finds nodes it points to. Use edge type `CALLS` when you
   want call relationships only.
3. Use `path_between` with `edge_types=["CALLS"]` to check whether one symbol calls its way to
   another and inspect the call path (without it, the path may follow non-call edges). If
   `found` is false, report the searched direction and hop limit; if `stopped_at_limit` is true,
   say the search stopped before it could finish.
4. Use `get_entities` to retrieve source and details for graph IDs returned by other tools.
5. If the graph is empty, check `auryn_status` and use `index_repository(path=".")` to build it.
   Use `get_schema` before writing a custom Cypher query with `run_cypher`.

Prefer graph relationships over grep for code structure. Cite the returned file paths and line
numbers. Call and inheritance relationships include a resolution; distinguish inferred results
from resolved ones, and check for truncated traversal results before describing them as complete.
