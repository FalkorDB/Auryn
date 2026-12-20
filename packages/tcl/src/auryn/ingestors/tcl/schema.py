"""Graph schema (node/edge labels) the Tcl ingestor writes. git_sync passes NODE_SCHEMAS to
setup_schema()/read_fingerprints() so the delta-sync pipeline (core/graph_sync.py) can index and
diff this project's Tcl subgraph.

Flat, like Bash: a `File` owns the `Function`s (procs) it defines (HAS_FUNCTION); a proc, and a
file's own top-level code, CALLS the procs and external commands it invokes; a file IMPORTS the
files it `source`s. No Package/Class/Parameter tier: core Tcl has none (a `namespace` qualifies a
proc's name instead).

The shared cross-ingestor contract is honoured where it maps: callables are `Function`, the call
edge is `CALLS` (carrying a `resolution` provenance), `File`/`HAS_FILE` match the other ingestors,
and `IMPORTS` is the edge the other ingestors use for includes. `linkage_key` is indexed on
`Function` for ADR 0004 cross-repo reconciliation."""

from __future__ import annotations

from auryn.core.graph_model import EdgeSchema, NodeSchema

NODE_SCHEMAS = [
    NodeSchema(label="Project", indexed_properties=("name",)),
    NodeSchema(label="File", indexed_properties=("path",)),
    NodeSchema(label="Function", indexed_properties=("name", "linkage_key")),  # linkage_key: ADR 0004 cross-repo
]

EDGE_SCHEMAS = [
    EdgeSchema(rel_type="HAS_FILE"),      # Project -> File
    EdgeSchema(rel_type="HAS_FUNCTION"),  # File -> Function
    EdgeSchema(rel_type="CALLS"),    # Function|File -> Function (a project proc or an external command); {resolution}
    EdgeSchema(rel_type="IMPORTS"),  # File -> File (`source`); {resolution}
]
