"""Graph schema the Markdown producer writes (ADR 0009). A `Document` owns its top-level `Section`s and
each section its sub-sections (HAS_SECTION, by heading level); a document or section LINKS_TO the in-repo
document or section a relative link points at.

`Project` matches the other ingestors; a document is a `Document` (not a code `File`), owned by it via
`HAS_DOCUMENT`. The code seam (`LINKS_TO` from a document or section to the code it names, with
`provenance: docs-stitch`) is synthesized by the `docs` enrichment (stitch.py), not the producer -- it
needs the finished code graph. Every `LINKS_TO` says how its target was written (`via`)."""

from __future__ import annotations

from auryn.core.graph_model import EdgeSchema, NodeSchema

NODE_SCHEMAS = [
    NodeSchema(label="Project", indexed_properties=("name",)),
    NodeSchema(label="Document", indexed_properties=("path",)),
    NodeSchema(label="Section", indexed_properties=("name", "path")),
]

# Every label this producer writes lives under its `docs://<project>` prefix and is diffed on resync.
OWNED_LABELS = ["Project", "Document", "Section"]

EDGE_SCHEMAS = [
    EdgeSchema(rel_type="HAS_DOCUMENT"),  # Project -> Document
    EdgeSchema(rel_type="HAS_SECTION"),   # Document -> Section, Section -> Section (nesting)
    EdgeSchema(rel_type="LINKS_TO"),      # Document|Section -> Document|Section (a relative .md link)
]

# The docs stitch reads back the LINKS_TO edges it wrote by their `provenance`. This index makes that read
# a seek instead of a scan of every node. Both the producer and the stitch lay it down.
STITCH_EDGE_SCHEMAS = [EdgeSchema(rel_type="LINKS_TO", indexed_properties=("provenance",))]
