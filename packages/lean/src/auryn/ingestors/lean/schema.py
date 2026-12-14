"""Graph schema the Lean ingestor writes.

A Lean project is Lake packages of modules (one module per `.lean` file) holding declarations. Each
declaration is one node, labelled by what it is: `Theorem` (theorem, lemma, axiom -- a stated proposition),
`Function` (def, abbrev, instance, opaque), and the types `Struct` (structure), `Class` (class) and `Inductive`
(inductive). A declaration's use of another is `CALLS` when the target is a Theorem or Function (a proof
applying a lemma, a definition calling a function) and `DEPENDS_ON` when it is a type; both carry the
`resolution` (`name` from the fast scanner, `resolved` from Lean itself) and the call-site `lines`.

Declarations sit both in the Module (file) that declares them and in their logical `Namespace` -- every prefix
of the full name (`Tree.insert` is in `Tree`), chained from the Project by HAS_NAMESPACE / HAS_SUBNAMESPACE."""

from __future__ import annotations

from auryn.core.graph_model import EdgeSchema, NodeSchema

NODE_SCHEMAS = [
    NodeSchema(label="Project", indexed_properties=("name",)),
    NodeSchema(label="File", indexed_properties=("path",)),
    NodeSchema(label="Module", indexed_properties=("name",)),
    NodeSchema(label="Namespace", indexed_properties=("name", "qualified_name")),
    NodeSchema(label="Theorem", indexed_properties=("name", "qualified_name")),
    NodeSchema(label="Function", indexed_properties=("name", "qualified_name")),
    NodeSchema(label="Struct", indexed_properties=("name", "qualified_name")),
    NodeSchema(label="Class", indexed_properties=("name", "qualified_name")),
    NodeSchema(label="Inductive", indexed_properties=("name", "qualified_name")),
]

EDGE_SCHEMAS = [
    EdgeSchema(rel_type="HAS_FILE"),     # Project -> File
    EdgeSchema(rel_type="HAS_MODULE"),   # Project -> Module
    EdgeSchema(rel_type="DEFINED_IN"),   # Module -> File
    EdgeSchema(rel_type="DEFINES"),      # File -> its Module, its declarations, and the Namespaces they sit in
    EdgeSchema(rel_type="HAS_NAMESPACE"),  # Project -> Namespace (a first segment)
    EdgeSchema(rel_type="HAS_SUBNAMESPACE"),  # Namespace -> Namespace
    EdgeSchema(rel_type="HAS_THEOREM"),  # Module | Namespace -> Theorem
    EdgeSchema(rel_type="HAS_FUNCTION"),  # Module | Namespace -> Function
    EdgeSchema(rel_type="HAS_TYPE"),     # Module | Namespace -> Struct | Class | Inductive
    EdgeSchema(rel_type="IMPORTS"),      # Module -> Module (`import`, project modules only)
    EdgeSchema(rel_type="CALLS"),        # declaration -> Theorem | Function; {resolution, lines}
    EdgeSchema(rel_type="DEPENDS_ON"),   # declaration -> Struct | Class | Inductive; {resolution, lines}
]
