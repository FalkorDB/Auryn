"""Graph schema the Markdown producer writes (ADR 0009). A `Document` owns its top-level `Section`s and
each section its sub-sections (HAS_SECTION, by heading level); a document or section LINKS_TO the in-repo
document or section a relative link points at.

`Project` matches the other ingestors; a document is a `Document` (not a code `File`), owned by it via
`HAS_DOCUMENT`. The code seam (`MENTIONS`, a document or section -> the code it names) is synthesized by
the `docs` enrichment (stitch.py), not the producer -- it needs the finished code graph -- so it is not
in `EDGE_SCHEMAS`; `MENTIONS_SCHEMAS` only indexes it."""

from __future__ import annotations

from auryn.core.graph_model import EdgeSchema, NodeSchema

NODE_SCHEMAS = [
    NodeSchema(label="Project", indexed_properties=("name",)),
    NodeSchema(label="Document", indexed_properties=("path",)),
    NodeSchema(label="Section", indexed_properties=("name", "path")),
]

# Every label this producer writes lives under its `markdown://<project>` prefix and is diffed on resync.
OWNED_LABELS = ["Project", "Document", "Section"]

# The full-text (keyword) index over section headings and text that `search_code` finds docs through.
DOC_SEARCH_LABEL = "Section"
DOC_SEARCH_PROPERTIES = ("name", "doc")

EDGE_SCHEMAS = [
    EdgeSchema(rel_type="HAS_DOCUMENT"),  # Project -> Document
    EdgeSchema(rel_type="HAS_SECTION"),   # Document -> Section, Section -> Section (nesting)
    EdgeSchema(rel_type="LINKS_TO"),      # Document|Section -> Document|Section (a relative .md link)
]

# The docs stitch reads back the MENTIONS edges it wrote by their `provenance`. This index makes that read
# a seek instead of a scan of every node. Both the producer and the stitch lay it down: a repo may have
# doc comments and no documents.
MENTIONS_SCHEMAS = [EdgeSchema(rel_type="MENTIONS", indexed_properties=("provenance",))]
