"""Graph schema the Markdown producer writes (ADR 0009). A `Document` owns its top-level `Section`s and
each section its sub-sections (HAS_SECTION, by heading level); a document or section LINKS_TO the in-repo
document or section a relative link points at.

`Project` matches the other ingestors; a document is a `Document` (not a code `File`), owned by it via
`HAS_DOCUMENT`. The code seam (`LINKS_TO` from a document or section to the code it names, with
`provenance: docs-stitch`) is synthesized by the `docs` enrichment (stitch.py), not the producer -- it
needs the finished code graph. Every `LINKS_TO` says how its target was written (`via`)."""

from __future__ import annotations

from auryn.core.graph_model import EdgeSchema, NodeSchema
from auryn.core.incremental_scoped import RESOLUTION_REFS

# What the stitch reads when only some documents need it (stitch.py):
# - on a document or section, `RESOLUTION_REFS` (core's resync handle for a resolution that rests on
#   names): the names its code mentions look up and the files the code they could mean lives in.
#   Indexed: "which documents name `Ledger`" is a lookup, not a read of every document.
# - on the docs `Project`, STITCH_PATHS: the paths every sync since the stitch last ran changed, as a
#   JSON list ("[]" once the stitch has run). None when they aren't known -- a first or a full read -- and
#   the stitch then reads every document.
# - on the docs `Project`, STITCH_CODE: the code Projects the stitch last read, with the parser that made each,
#   and the commit of each finished deep pass, as a JSON list. One it hasn't read is code no path tells of: a
#   language plugin added later, a parser upgrade at the same commit, or a deep pass.
# - on a document or section, STITCH_LINKS: how many links into code and placeholders the stitch gave it.
#   Fewer in the graph means a sync replaced a linked symbol, in a file that may not have changed.
# - on a document or section, STITCH_LIBRARY: the names it writes that are a library's, not the project's.
#   When the library goes, so does the reason not to mark them `not_found`.
STITCH_PATHS = "_stitch_paths"
STITCH_CODE = "_stitch_code"
STITCH_LINKS = "_stitch_links"
STITCH_LIBRARY = "_stitch_library"

NODE_SCHEMAS = [
    NodeSchema(label="Project", indexed_properties=("name",)),
    NodeSchema(label="Document", indexed_properties=("path", RESOLUTION_REFS)),
    NodeSchema(label="Section", indexed_properties=("name", "path", RESOLUTION_REFS)),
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
