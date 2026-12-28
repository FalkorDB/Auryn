"""Turn parsed documents into the documentation-tier graph (ADR 0009): Document -> Section by heading
level (HAS_SECTION), and LINKS_TO from a document or section to the in-repo document (or section, when
the link's fragment names one of its headings) a relative link points at.

Does NOT emit the Project node (git_sync owns it, like the other ingestors) nor any edge into code
(a `LINKS_TO` into code is the `docs` stitch's -- the producer never reaches outside its own files). The code spans,
links and code-block imports each node names are stored on it as written (`code_spans`, `links`,
`imports`): the stitch reads the links to code files, and an incremental sync the links between
documents."""

from __future__ import annotations

import posixpath
from collections.abc import Iterator

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.docs import ids
from auryn.ingestors.docs.links import is_external, resolve_path, split_target
from auryn.ingestors.docs.model import ParsedDoc


def build_graph(files: list[tuple[str, ParsedDoc]], proj_id: str,
                keys: dict[str, set[str]] | None = None) -> Iterator[GraphNode | GraphEdge]:
    """Nodes and edges of `files`. `keys` (path -> section keys) is every document a link may point at;
    by default `files` themselves -- an incremental sync that rebuilds only some documents passes all."""
    if keys is None:
        keys = {path: {s.key for s in parsed.sections} for path, parsed in files}
    for rel_path, parsed in files:
        fid = ids.file_id(proj_id, rel_path)
        yield GraphNode("Document", {"id": fid}, {
            "path": rel_path,
            "name": posixpath.basename(rel_path),
            "qualified_name": rel_path,
            "title": parsed.title,
            "doc": parsed.preamble,
            "doc_line": parsed.preamble_line,
            "code_spans": list(parsed.preamble_code_spans),
            "links": list(parsed.preamble_links),
            "imports": list(parsed.preamble_imports),
        })
        yield GraphEdge("HAS_DOCUMENT", "Project", {"id": proj_id}, "Document", {"id": fid})
        yield from _links(("Document", fid), rel_path, parsed.preamble_links, keys, proj_id)

        parents: list[tuple[int, str]] = []  # (level, section id) of the open headings above
        for s in parsed.sections:
            sid = ids.section_id(fid, s.key)
            yield GraphNode("Section", {"id": sid}, {
                "name": s.title,
                "qualified_name": f"{rel_path}#{s.key}",
                "level": s.level,
                "anchor": s.anchor,
                "path": rel_path,
                "line_start": s.line_start,
                "line_end": s.line_end,
                "doc": s.text,
                "code_spans": list(s.code_spans),
                "links": list(s.links),
                "imports": list(s.imports),
            })
            while parents and parents[-1][0] >= s.level:
                parents.pop()
            if parents:
                yield GraphEdge("HAS_SECTION", "Section", {"id": parents[-1][1]}, "Section", {"id": sid})
            else:
                yield GraphEdge("HAS_SECTION", "Document", {"id": fid}, "Section", {"id": sid})
            parents.append((s.level, sid))
            yield from _links(("Section", sid), rel_path, s.links, keys, proj_id)


def _links(src: tuple[str, str], from_path: str, targets: tuple[str, ...],
           keys: dict[str, set[str]], proj_id: str) -> Iterator[GraphEdge]:
    """LINKS_TO for each target that is another document of this project (or a heading in one).
    A link to anything else -- a code file, a URL -- is not this producer's to resolve."""
    seen: set[str] = set()
    for target in targets:
        if is_external(target):
            continue
        path, fragment = split_target(target)
        resolved = resolve_path(from_path, path)
        if resolved is None or resolved not in keys:
            continue
        tid = ids.file_id(proj_id, resolved)
        label = "Document"
        if fragment and fragment.lower() in keys[resolved]:
            tid, label = ids.section_id(tid, fragment.lower()), "Section"
        if tid == src[1] or tid in seen:
            continue
        seen.add(tid)
        yield GraphEdge("LINKS_TO", src[0], {"id": src[1]}, label, {"id": tid}, {"via": "link", "resolution": "declared"})
