"""Read-only Cypher queries against a FalkorDB Graph, plus Node -> dict serialization.

Nothing here hardcodes a label or relationship type -- these queries work
unmodified regardless of which ingestor(s) wrote the graph. Every query goes
through Graph.ro_query(), never .query(), so nothing built on this module is
structurally capable of mutating a graph no matter what a caller passes in.

Shared by the viewer (src/auryn/viewer/app.py) and the MCP server
(src/auryn/mcp/server.py) -- one query layer, not two independently
maintained copies of "how to serialize a node" or "what counts as read-only."
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from types import SimpleNamespace
from typing import Any

from falkordb import FalkorDB, Graph
from falkordb.edge import Edge
from falkordb.node import Node
from redis.exceptions import ResponseError

try:  # Path may be absent in older client versions; degrade gracefully
    from falkordb.path import Path
except Exception:  # pragma: no cover - defensive
    Path = None

from auryn.core.graph_client import (
    _LIST_WARN,
    SHARED_EMBEDDING_LABEL,
    SHARED_NODE_LABEL,
    CapWatch,
    first_semantic_label,
    read_cap,
    ro_rows_chunked,
    semantic_label,
)

DEFAULT_ROOT_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 50
DEFAULT_ALL_LIMIT = 1000
DEFAULT_TRAVERSAL_LIMIT = 200
MAX_GET_ENTITIES_IDS = 500  # cap on get_entities() input: without `fields` each record carries full source
DEFAULT_MAX_DEPTH = 3
MAX_ALLOWED_DEPTH = 10
# FalkorDB's own default (GRAPH.CONFIG TIMEOUT, 1000ms) is tuned for small
# interactive queries and is too tight for the full-graph scans below on a
# large real codebase -- confirmed empirically: root_nodes/overview/search_nodes
# all timed out against a real ~188k-node/423k-edge ingested graph under the
# server default. These are still legitimate, bounded (LIMIT-capped) browsing
# operations, not runaway queries, so they get a more generous explicit budget
# rather than silently inheriting a timeout tuned for a different workload.
DEFAULT_QUERY_TIMEOUT_MS = 15000
# CALLS/DEPENDS_ON/READS/WRITES/REFERENCES are the edges every ingestor already
# treats as "this uses that" -- EXTENDS/IMPLEMENTS/HAS_* are structural, not
# usage, and are intentionally left out of the default so impact_of doesn't
# report "everything in the same namespace" as impacted by default. INVOKES is the
# derived cross-service call the HTTP stitch writes (caller -> handler, across the
# request/response seam) so blast radius and reachability span repos and languages
# in one traversal instead of dying at the first HTTP boundary. The GraphQL seam writes it too
# (`via: "graphql"`), and the message-bus stitch writes it across a topic (publisher -> subscriber,
# `via: "message-bus"`, or `via: "celery"` from a task's sender to the task): the next step of the same
# flow, so the reachability walks follow it. A publisher does not wait on or depend on its subscribers,
# though, so a dependency walk leaves the ASYNC_VIA hops out (see impact.impact_of_diff).
DEFAULT_IMPACT_EDGE_TYPES = ("CALLS", "INVOKES", "DEPENDS_ON", "READS", "WRITES", "REFERENCES")
DEFAULT_CLOSURE_CALL_EDGE_TYPES = ("CALLS", "INVOKES")
ASYNC_VIA = ("message-bus", "celery")  # INVOKES `via` values that are not a dependency (fire-and-forget)
# (a Celery `.apply()` runs the task in-process: its `via: "celery-eager"` is a dependency, so not here)
DEFAULT_CLOSURE_DATA_EDGE_TYPES = ("READS", "WRITES")

_SAFE_REL_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_internal_key(key) -> bool:
    """A property key never surfaced to a caller:
    * underscore-prefixed bookkeeping (e.g. `_fingerprint`, the content hash git_sync uses to
      detect changes -- see graph_sync.fingerprint());
    * the `embedding` vector (a ~768-float array the embeddings worker writes for semantic
      search -- see core/embeddings; used only by the KNN index, never returned as an attribute
      and not advertised as a queryable key in the schema).

    Single source of truth for both `_visible_properties` (strips it off returned entities) and
    `graph_schema` (omits it from the advertised property-key list)."""
    key = str(key)
    return key.startswith("_") or key == "embedding"


def _visible_properties(props: dict) -> dict:
    """The properties of a node/edge with internal keys removed (see `_is_internal_key`).

    Every node/edge returned to a caller routes through here (serialize_node,
    serialize_node_lean, raw run_cypher, and edge serialization), so this is the single point
    that guarantees the embedding vector never rides along on a returned entity. Semantic search
    itself selects only the columns it needs (GraphWriter.knn_search return_properties), so it
    never fetches the vector in the first place."""
    return {k: v for k, v in props.items() if not _is_internal_key(k)}


def serialize_node(node: Node) -> dict:
    label = first_semantic_label(node.labels)  # strip system labels (Entity/Embeddable) -- caller sees File/Function/...
    props = _visible_properties(node.properties)
    return {
        "id": props.get("id"),
        "label": label,
        "name": props.get("name") or props.get("id"),
        "properties": props,
    }


def _lean_props(props: dict) -> dict:
    """Identifying/locating properties only -- drops the `source` text and any bulky value
    (long strings, big lists). Keeps a traversal result compact so a list of dozens of nodes
    doesn't flood the agent's context; the agent can get_context(id) for the full node."""
    out = {}
    for k, v in props.items():
        if k.startswith("_") or k == "source":
            continue
        if isinstance(v, str) and len(v) > 200:
            continue
        if isinstance(v, (list, dict)) and len(str(v)) > 200:
            continue
        out[k] = v
    return out


def serialize_node_lean(node: Node) -> dict:
    """serialize_node, but with only compact identifying/locating properties -- for the
    list-returning traversal tools (search/who_calls/callees/impact/closure/path) where the
    full property bag * N nodes would dominate the response's token cost."""
    label = first_semantic_label(node.labels)  # strip system labels -- caller sees the dedicated label
    props = _visible_properties(node.properties)
    return {
        "id": props.get("id"),
        "label": label,
        "name": props.get("name") or props.get("id"),
        "properties": _lean_props(props),
    }


# Keys dropped from a traversal-LIST node's property bag (who_calls/callees/impact/trace/path):
# `id`/`name` are already top-level (pure duplication across dozens of nodes); `linkage_key` and
# `qualified_name` are internal / redundant with the id; the modifier booleans, return-type details
# and (usually empty) decorators/doc are dead weight the agent rarely needs in a *list*. A denylist
# (not an allowlist) so an ingestor's location key -- file/path/line_* under any name -- always
# survives. get_context(id) still returns the full node when the detail is actually wanted.
_MIN_NODE_DROP_KEYS = frozenset({
    "id", "name", "linkage_key", "qualified_name", "decorators", "unresolved_calls", "doc",
    "return_type", "return_type_source", "is_async", "is_generator", "is_static", "is_abstract",
    "is_virtual", "is_override", "accessibility", "kind",
})


def serialize_node_min(node: Node) -> dict:
    """serialize_node_lean, trimmed further for the traversal-LIST tools: keeps the top-level
    id/name/label plus only the locating/disambiguating props (signature, file/path, line_*),
    dropping the id/name duplication and the internal/low-value keys (_MIN_NODE_DROP_KEYS). On a
    who_calls/impact result of dozens of nodes this is the dominant token saving; the full bag is
    one get_context(id) away."""
    label = first_semantic_label(node.labels)  # strip system labels -- caller sees the dedicated label
    props = _visible_properties(node.properties)
    kept = {
        k: v for k, v in _lean_props(props).items()
        if k not in _MIN_NODE_DROP_KEYS and v not in ("", [], {}, None)
    }
    return {
        "id": props.get("id"),
        "label": label,
        "name": props.get("name") or props.get("id"),
        "properties": kept,
    }


# Properties a symbol's COMPACT answer (locate results, the get_context center) never needs: the
# list-tool drop set minus `qualified_name` (worth showing once per symbol), plus the bulky/internal
# linkage tables.
_COMPACT_DROP_KEYS = (_MIN_NODE_DROP_KEYS - {"qualified_name"}) | {"reexports", "linkage_aliases"}
_SIGNATURE_CHARS = 400


def serialize_node_compact(node: Node) -> dict:
    """One symbol for an agent: id/label/name, its location (file_path, line_start/line_end) and
    `signature` ALWAYS kept (a long annotated signature is trimmed to _SIGNATURE_CHARS, never
    dropped -- the lean 200-char rule would otherwise drop it exactly where it matters), plus the
    other small identifying props. No source, no doc, no internal/linkage keys."""
    label = first_semantic_label(node.labels)
    props = _visible_properties(node.properties)
    kept = {
        k: v for k, v in _lean_props(props).items()
        if k not in _COMPACT_DROP_KEYS and v not in ("", [], {}, None)
    }
    sig = props.get("signature")
    if isinstance(sig, str) and sig:
        kept["signature"] = sig if len(sig) <= _SIGNATURE_CHARS else sig[:_SIGNATURE_CHARS] + "..."
    return {
        "id": props.get("id"),
        "label": label,
        "name": props.get("name") or props.get("id"),
        "properties": kept,
    }


def serialize_edge(from_id: str, to_id: str, rel_type: str, rel_props) -> dict:
    """One edge in the canonical shape every edge-returning tool uses: explicit **direction**
    (`from` -> `to`), the relation `type`, and -- lifted to the top level so a caller never has to
    dig through properties -- the `resolution` provenance (resolved / inferred / external, ADR 0004)
    that rides in the edge props. Direction is structural, so the reader never has to guess which
    way a relationship points; a formatter can render it as `from --type[resolution]--> to`. The
    full (internal-key-stripped) properties stay under `properties` for anything else."""
    props = _visible_properties(dict(rel_props))
    edge = {"from": from_id, "to": to_id, "type": rel_type, "properties": props}
    if "resolution" in props:
        edge["resolution"] = props["resolution"]
    return edge


def serialize_edge_lean(from_id: str, to_id: str, rel_type: str, rel_props) -> dict:
    """serialize_edge trimmed to the fields that carry meaning for a call-chain list --
    direction (`from` -> `to`), the relation `type`, the `resolution`/`via` provenance when
    present, and the `topics` a message-bus hop crosses. Drops the full property bag
    (`argument_types`, `type_arguments`, ...) that a who_calls/callees result would otherwise
    multiply across dozens of edges. The viewer's
    edge-returning paths (neighbors / all_nodes_and_edges / shortest_path) keep the full
    serialize_edge; only the traversal-list tools use this."""
    props = _visible_properties(dict(rel_props))
    edge = {"from": from_id, "to": to_id, "type": rel_type}
    if "resolution" in props:
        edge["resolution"] = props["resolution"]
    if "via" in props:
        edge["via"] = props["via"]
    if "topics" in props:
        edge["topics"] = props["topics"]
    if props.get("lines"):
        edge["lines"] = sorted(props["lines"])  # cross-repo heals may union lines out of order
    if props.get("site_code"):
        edge["_site_code"] = props["site_code"]  # consumed by _add_call_evidence, never returned
    return edge


# -- evidence helpers (agent-evidence design §1-§3) -----------------------------------------------
# Every answer an agent gets should carry the evidence it would otherwise grep for: the file, the
# line, and the code on that line. The code is cut from the node's stored `source` (no filesystem
# read): line N of a node is `source.splitlines()[N - line_start]`.

_MAX_SITES = 3  # call sites shown with code per edge (all line numbers stay in `lines`)
# Containment edges walked up to the defining Module/Package (old-graph file fallback), including
# nested classes and functions; bounded so a pathological nesting chain can't run away.
# The Python ingestor binds classes with HAS_TYPE / HAS_NESTED_TYPE (not HAS_CLASS); both spellings
# are listed so a class/method in a pre-PR graph still walks up to its defining Module/Package.
_CONTAINS = ("HAS_FUNCTION|HAS_METHOD|HAS_TYPE|HAS_NESTED_TYPE|HAS_CLASS|HAS_NESTED_CLASS"
             "|HAS_NESTED_FUNCTION")
_CONTAINS_DEPTH = 8


def _source_line(source, line_start, line) -> str | None:
    """The stripped code on absolute `line` of a node whose `source` starts at `line_start`, or
    None when that line is outside the stored source (decorators, a stale line, no source)."""
    if not isinstance(source, str) or not isinstance(line_start, int) or not isinstance(line, int):
        return None
    idx = line - line_start
    if idx < 0:
        return None
    rows = source.splitlines()
    return rows[idx].strip() if idx < len(rows) else None


def _sites(source, line_start, lines) -> list[dict]:
    """Up to _MAX_SITES `{line, code}` call sites; lines whose code isn't in `source` are skipped."""
    out = []
    for ln in lines or []:
        code = _source_line(source, line_start, ln)
        if code is not None:
            out.append({"line": ln, "code": code})
            if len(out) == _MAX_SITES:
                break
    return out


def _file_paths(graph: Graph, node_ids: list[str]) -> dict[str, str]:
    """`file_path` per node id, normalised across ingestors: the node's own `file_path` (Python and
    most others) or `file` (Roslyn C#); else the `path` of the File that DEFINES it (Go); else the
    nearest containing Module/Package with a `file_path` (a Python node ingested before definitions
    carried one -- the old-graph fallback, nested classes/functions included)."""
    if not node_ids:
        return {}
    rows = graph.ro_query(
        "MATCH (n:Entity) WHERE n.id IN $ids "
        "OPTIONAL MATCH (f:File)-[:DEFINES]->(n) "
        # min(), not head(collect()): deterministic when several Files DEFINE the same node.
        "RETURN n.id, coalesce(n.file_path, n.file), min(f.path)",
        {"ids": list(node_ids)},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    out = {}
    for nid, own, defined_in in rows:
        path = own or defined_in
        if path:
            out[str(nid)] = str(path)
    rest = [str(r[0]) for r in rows if str(r[0]) not in out]
    if rest:
        # The containment fallback is a separate, NON-optional MATCH on purpose: under OPTIONAL MATCH
        # (or a pattern comprehension) FalkorDB plans the variable-length traversal from an All Node
        # Scan of `m` instead of from the bound `n` -- seconds per call on a 100k-node graph
        # (4.2 s for 242 ids on FalkorDB's own repo, vs 2 ms for this form).
        for nid, inherited in graph.ro_query(
            "MATCH (n:Entity) WHERE n.id IN $ids "
            f"MATCH (n)<-[:{_CONTAINS}*1..{_CONTAINS_DEPTH}]-(m) WHERE m.file_path IS NOT NULL "
            "RETURN n.id, head(collect(m.file_path))",
            {"ids": rest},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set:
            if inherited:
                out[str(nid)] = str(inherited)
    return out


def _attach_file_paths(graph: Graph, nodes: list[dict]) -> list[dict]:
    """Fill `properties.file_path` on serialized nodes that lack it (old-graph fallback)."""
    missing = [n["id"] for n in nodes if n.get("id") and "file_path" not in n.get("properties", {})]
    found = _file_paths(graph, missing)
    for n in nodes:
        if n.get("id") in found:
            n.setdefault("properties", {})["file_path"] = found[n["id"]]
    return nodes


def _add_call_evidence(graph: Graph, edges: list[dict]) -> list[dict]:
    """Add the caller's `file` and code `sites` to CALLS edges (serialize_edge_lean shape)."""
    callers_ = sorted({e["from"] for e in edges if e.get("type") == "CALLS"})
    if not callers_:
        return edges
    rows = graph.ro_query(
        "MATCH (n:Entity) WHERE n.id IN $ids RETURN n.id, n.source, n.line_start",
        {"ids": callers_},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    src = {str(nid): (source, line_start) for nid, source, line_start in rows}
    files = _file_paths(graph, callers_)
    for e in edges:
        if e.get("type") != "CALLS":
            continue
        if e["from"] in files:
            e["file"] = files[e["from"]]
        source, line_start = src.get(e["from"], (None, None))
        sites = _sites(source, line_start, e.get("lines"))
        stored = e.pop("_site_code", None)
        if not sites and stored:  # a Module/Package caller: the sites were stored on the edge
            # Keep only snippets whose line is still on the edge, THEN cap: an alias removal can leave
            # a merged edge's `site_code` describing lines its `lines` no longer has, which would
            # otherwise surface unrelated evidence (and crowd out the valid sites) (Copilot #886-review).
            current = {x for x in (e.get("lines") or []) if isinstance(x, int)}
            for item in stored:
                ln, _, code = str(item).partition(":")
                if ln.isdigit() and (not current or int(ln) in current):
                    sites.append({"line": int(ln), "code": code})
            sites = sites[:_MAX_SITES]
        if sites:
            e["sites"] = sites
    return edges


def _label_counts(graph: Graph) -> list[tuple[str, int]]:
    rows = graph.ro_query(
        f"MATCH (n) RETURN {semantic_label('n')} AS label, count(n) AS count",
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return [(row[0], row[1]) for row in rows]


def overview(graph: Graph) -> dict:
    node_counts = _label_counts(graph)
    edge_rows = graph.ro_query(
        "MATCH ()-[r]->() RETURN type(r) AS rel_type, count(r) AS count",
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return {
        "nodes": [{"label": label, "count": count} for label, count in node_counts],
        "edges": [{"type": row[0], "count": row[1]} for row in edge_rows],
    }


def root_nodes(graph: Graph, limit: int = DEFAULT_ROOT_LIMIT) -> list[dict]:
    """Nodes with no incoming edge -- the natural entry points into the graph
    (Solution/Project/Database, typically). FalkorDB's Cypher dialect supports
    neither an inline pattern predicate (`WHERE NOT ()-->(n)`) nor an EXISTS
    subquery/function for this (both confirmed empirically to error) -- a
    per-node OPTIONAL MATCH + count() is the only expressible form, and run
    against the whole graph at once that's an O(nodes + edges) join that's fast
    on a small graph but can exceed FalkorDB's default query timeout on a large
    one (confirmed: this alone timed out against a real ~188k-node/423k-edge
    ingested codebase).

    Real root nodes are near-universally instances of a handful of small,
    low-cardinality "container" labels, so this scopes the same check to one
    label at a time via the cheap per-label counts _label_counts() already
    gets for overview(), smallest label first, stopping as soon as `limit` is
    filled -- typically resolving in milliseconds against the small labels
    without the huge ones (Method/Parameter/...) ever being touched. Falls
    through to checking every remaining label, largest last, only if `limit`
    isn't already filled, so correctness never depends on the size heuristic
    being right, only its speed in the common case."""
    labels_smallest_first = [
        label
        for label, _count in sorted(_label_counts(graph), key=lambda item: item[1])
        if label and _SAFE_REL_TYPE.match(label)
    ]

    roots: list[dict] = []
    for label in labels_smallest_first:
        remaining = limit - len(roots)
        if remaining <= 0:
            break
        rows = graph.ro_query(
            f"""
            MATCH (n:{label})
            OPTIONAL MATCH (m)-[r]->(n)
            WITH n, count(r) AS incoming
            WHERE incoming = 0
            RETURN n
            LIMIT $limit
            """,
            {"limit": remaining},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        roots.extend(serialize_node(row[0]) for row in rows)

    return roots


def node_kinds(graph: Graph) -> list[str]:
    """Every node kind (dedicated label) the graph holds nodes of, sorted -- the system labels left
    out. Read from the engine's own label counts (see _meta_stats), so no scan. Without them, each
    `db.labels()` label is kept only if one node carries it (a label-scan LIMIT 1): `db.labels()`
    alone would also list a label that only an index was ever created on."""
    stats = _meta_stats(graph)
    if stats is not None:
        labels = [label for label, count in stats["label_counts"].items() if count]
    else:
        try:
            listed = [label for (label,) in graph.ro_query(
                "CALL db.labels() YIELD label RETURN label", timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set]
        except Exception as exc:
            if "empty key" in str(exc):  # a never-written graph (fresh install) holds no kinds
                return []
            raise
        labels = [label for label in listed if graph.ro_query(
            f"MATCH (n:`{label}`) RETURN 1 LIMIT 1", timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set]
    return sorted(label for label in labels if label not in (SHARED_NODE_LABEL, SHARED_EMBEDDING_LABEL))


def resolve_kind(graph: Graph, kind: str) -> str | None:
    """The graph's own label for `kind`, matched case-insensitively ("function" -> "Function"), or
    None when the graph has no node kind by that name. The system labels are not kinds."""
    kinds = node_kinds(graph)
    if kind in kinds:
        return kind
    return next((label for label in kinds if label.lower() == kind.strip().lower()), None)


def search_nodes(
    graph: Graph, label: str | None, q: str | None, limit: int = DEFAULT_SEARCH_LIMIT
) -> list[dict]:
    """Nodes whose `name` contains `q` (case-insensitive), best match first: an exact name, then a
    name starting with `q`, then the rest. Within each, a real definition comes before a cross-repo
    placeholder, then shorter names first, then by name and id, so `limit` never drops an exact
    match for a longer one. `label` narrows to one node kind (see resolve_kind); a kind the graph
    doesn't have finds nothing. With no `q`, nodes come back in storage order."""
    if label is not None:
        label = resolve_kind(graph, label)
        if label is None:
            return []
    if q is None:
        query = "MATCH (n) WHERE ($label IS NULL OR $label IN labels(n)) RETURN n LIMIT $limit"
    else:
        query = """
        MATCH (n)
        WHERE ($label IS NULL OR $label IN labels(n))
          AND n.name IS NOT NULL AND toLower(n.name) CONTAINS toLower($q)
        WITH n, toLower(n.name) AS name, toLower($q) AS q
        RETURN n
        ORDER BY
          CASE WHEN name = q THEN 0 WHEN name STARTS WITH q THEN 1 ELSE 2 END,
          CASE WHEN n.resolved = false OR n.id STARTS WITH 'extern://' THEN 1 ELSE 0 END,
          size(name), n.name, n.id
        LIMIT $limit
        """
    rows = graph.ro_query(
        query, {"label": label, "q": q, "limit": limit}, timeout=DEFAULT_QUERY_TIMEOUT_MS
    ).result_set
    return _attach_file_paths(graph, [serialize_node_lean(row[0]) for row in rows])


LOCATE_MAX_READS = 5  # name-match pages a locate that hides tests reads at most
# Said when every match those reads saw was a test: an empty answer that is NOT an exhaustive miss.
LOCATE_CAPPED_HINT = "search stopped at its read cap, every match read was a test: narrow name/kind= or include_tests=true"


def locate_candidates(limit: int) -> int:
    """How many name matches one `locate` read takes: over-fetched, so test symbols the answer hides
    rarely use up `limit`. The text and JSON answers share it, so both read the same matches."""
    return max(limit * 5, 100)


def read_past_tests(
    read: Callable[[tuple | None, int], list[tuple[Any, tuple]]],
    classify: Callable[[list[Any]], list[tuple[Any, bool]]],
    limit: int, size: int, *, include_tests: bool, first_ordered: bool = True,
) -> tuple[list[Any], int, bool]:
    """The page loop both `locate` answers share. `read(cursor, size)` returns (node, key) rows in
    ascending key order, after `cursor` (None: the first read, exactly the answer's usual query);
    `classify(nodes)` turns them into (item, is_test) pairs. Returns the kept items and how many
    tests were hidden, and whether the read cap stopped a search that kept nothing (`capped`: the
    empty answer is not exhaustive -- LOCATE_CAPPED_HINT). One read is the usual case. Another follows only when tests are hidden, the
    read came back full, and it kept NOTHING -- a flood of test matches ahead of the real symbol
    would otherwise answer empty. A partial answer stands (its "N in tests hidden" note says why),
    and at most LOCATE_MAX_READS reads are made in all, so the cost stays bounded."""
    kept: list[Any] = []
    hidden, cursor = 0, None
    for _ in range(LOCATE_MAX_READS):
        rows = read(cursor, size)
        for item, test in classify([node for node, _key in rows]):
            if test and not include_tests:
                hidden += 1
            else:
                kept.append(item)
        if include_tests or kept or len(rows) < size:
            return kept, hidden, False
        if cursor is None and not first_ordered:
            # an unordered first read's highest key bounds nothing: restart in key order (`()`),
            # recounting the tests from there
            cursor, hidden = (), 0
        else:
            cursor = max(key for _node, key in rows)
    return kept, hidden, True


def locate_matches(
    graph: Graph, q: str, label: str | None,
    classify: Callable[[list[Any]], list[tuple[Any, bool]]], limit: int, *, include_tests: bool,
) -> tuple[list[Any], int, bool]:
    """read_past_tests over name_search, as both `locate` answers read their matches. `q` is matched
    as typed first. When that keeps nothing to show and saw every match (none, or only tests the
    answer hides), a second try leaves `_` and `-` out of both sides (loose_name) and its answer
    stands: `search_and_geocode_tool` finds `SearchAndGeocodeTool`, and `search_and_geocode` finds
    a class `SearchAndGeocode` past a hidden test `test_search_and_geocode`. A name with a match to
    show is answered as typed, so the second read is paid only by an answer that would be empty -- or
    that holds only documents and sections: a heading `search_and_geocode` never hides the class."""

    def read(loose: bool) -> Callable[[tuple | None, int], list[tuple[Node, tuple]]]:
        # A docs placeholder (`CodeRef`) is not code: listed only when asked for by its label.
        return lambda after, size: name_search(
            graph, q, label, size, after, loose=loose, placeholders=label == "CodeRef")

    def answer(loose: bool) -> tuple[tuple[list[Any], int, bool], bool]:
        """The kept items, and whether one is what was asked for: code, or a document asked for by its label."""
        kept, hidden, capped = read_past_tests(
            read(loose), lambda nodes: [((item, n), test) for n, (item, test) in zip(nodes, classify(nodes))],
            limit, locate_candidates(limit), include_tests=include_tests)
        wanted = any(label in DOC_LABELS or not set(DOC_LABELS) & set(n.labels) for _item, n in kept)
        return ([item for item, _n in kept], hidden, capped), wanted

    found, wanted = answer(False)
    # A `q` of only `_` and `-` would match every name; an owned `q` whose last part is only `_` and
    # `-` (`Store.__`) would match every member of its owner.
    bare = owned_name(q)
    if wanted or found[2] or not loose_name(q) or (bare is not None and not loose_name(bare)):
        return found
    again, wanted = answer(True)
    return again if wanted or not found[0] else found


def locate_nodes(
    graph: Graph, label: str | None, q: str | None, limit: int = DEFAULT_SEARCH_LIMIT,
    *, include_tests: bool = True,
) -> tuple[list[dict], bool]:
    """search_nodes for the agent-facing `locate` tool: the text answer's matches in its order
    (locate_matches candidates sorted by locate_rank; no `q`: storage order), each in the compact shape
    (serialize_node_compact) with `file_path` filled from the defining module when the node lacks
    it. search_nodes itself keeps its lean shape for the web viewer. `include_tests=False` drops
    test symbols (is_test, on each node's full path and name -- before the reply trims them) before
    the limit applies, reading past them as the text answer does (read_past_tests). A docs placeholder
    (`CodeRef`, a name a document writes that links to no one symbol) is not code: it shows only when
    asked for by its label. Returns the nodes and whether the read cap stopped the search with nothing
    kept."""

    def read(cursor: tuple | None, size: int) -> list[tuple[Node, tuple]]:
        # No name: the first read is unordered, so its LIMIT stops the scan early. An unordered LIMIT is an
        # arbitrary subset, so reading on restarts in id order (cursor `()`) and pages from there.
        page = "AND id(n) > $after" if cursor else ""
        order = "" if cursor is None else "ORDER BY id(n)"
        rows = graph.ro_query(
            f"""
            MATCH (n)
            WHERE ($label IS NULL OR $label IN labels(n))
              AND ($label = 'CodeRef' OR NOT n:CodeRef)
              AND ($q IS NULL OR (n.name IS NOT NULL AND toLower(n.name) CONTAINS toLower($q)))
              {page}
            RETURN n
            {order}
            LIMIT $limit
            """,
            {"label": label, "q": q, "limit": size, "after": cursor[0] if cursor else None},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        return [(row[0], (row[0].id,)) for row in rows]

    def classify(nodes: list[Node]) -> list[tuple[tuple[Node, str | None], bool]]:
        if include_tests and q is None:  # nothing hidden, nothing ranked: skip the file lookups
            return [((n, None), False) for n in nodes]
        props = [n.properties for n in nodes]
        files = node_files(graph, props)
        return [((n, f), not include_tests and is_test(f, p.get("qualified_name"), p.get("test_role")))
                for n, p, f in zip(nodes, props, files)]

    try:
        if q is None:
            size = limit if include_tests else locate_candidates(limit)
            kept, _hidden, capped = read_past_tests(
                read, classify, limit, size, include_tests=include_tests, first_ordered=False)
        else:
            # The text answer's candidates (locate_matches), ordered by its locate_rank, so both
            # answers keep the same `limit` matches.
            kept, _hidden, capped = locate_matches(
                graph, q, label, classify, limit, include_tests=include_tests)
            kept.sort(key=lambda nf: locate_rank(
                q, _visible_properties(nf[0].properties), first_semantic_label(nf[0].labels), nf[1]))
        nodes = [n for n, _file in kept]
    except Exception as exc:
        # A never-written graph key (fresh install) -- RO_QUERY rejects it ("empty key"); locate-first
        # must come back empty, not error, so the agent reaches auryn_status. ANY OTHER failure (a
        # connection drop, a query timeout against a real graph) must propagate -- swallowing it would
        # tell the agent the symbol is absent and hide the real reason (Copilot #886-review).
        if "empty key" in str(exc):
            return [], False
        raise
    return _attach_file_paths(graph, [serialize_node_compact(n) for n in nodes[:limit]]), capped


class _TimedReader:
    """A raw Graph whose `ro_query(cypher, params)` carries DEFAULT_QUERY_TIMEOUT_MS -- the shape
    graph_client.ro_rows_chunked calls, so chunked reads keep this module's raised read timeout."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph

    def ro_query(self, cypher: str, params: dict | None = None):
        return self._graph.ro_query(cypher, params, timeout=DEFAULT_QUERY_TIMEOUT_MS)


def all_nodes_and_edges(graph: Graph, limit: int = DEFAULT_ALL_LIMIT) -> dict:
    """Every node and edge in the graph, for "Expand All" -- capped at `limit`
    nodes so a huge graph can't hang the browser's layout; `truncated` tells the
    caller when that happened, rather than silently showing a partial graph as if
    it were the whole thing. Edges are only included if both endpoints made the
    cut -- vis-network errors on an edge pointing at a node it was never given.
    That filter runs inside the Cypher query (against the already-capped
    `node_ids`), not in Python after fetching every edge in the graph -- on a
    large graph, unconditionally pulling every edge (with full properties) over
    the wire just to discard most of them in Python was itself a real cost,
    independent of the query-timeout issue `root_nodes` above has."""
    node_rows = graph.ro_query(
        "MATCH (n) RETURN n LIMIT $limit", {"limit": limit + 1}, timeout=DEFAULT_QUERY_TIMEOUT_MS
    ).result_set
    truncated = len(node_rows) > limit
    nodes = [serialize_node(row[0]) for row in node_rows[:limit]]
    node_ids = [n["id"] for n in nodes]

    # Seek the page's nodes by id in bounded slices (a page-sized `a.id IN $ids` index seek costs ~keys x
    # rows on newer engines, #975), then keep only edges whose far end is on the page. For a page up to
    # one slice that test runs in Cypher (`b.id IN $page`), so off-page edges never cross the wire; a
    # larger page (`?limit=`) would make it a list scan per traversed edge, so it moves to a Python set.
    in_query = len(node_ids) <= _LIST_WARN
    edge_rows = ro_rows_chunked(
        _TimedReader(graph),
        "MATCH (a:Entity) WHERE a.id IN $ids "
        "MATCH (a)-[r]->(b:Entity) " + ("WHERE b.id IN $page " if in_query else "")
        + "RETURN type(r), properties(r), a.id, b.id",
        {"ids": node_ids, "page": node_ids if in_query else []},
        "ids",
    )
    page = set(node_ids)
    edges = [
        {"from": from_id, "to": to_id, "type": rel_type, "properties": _visible_properties(dict(props))}
        for rel_type, props, from_id, to_id in edge_rows
        if to_id in page
    ]
    return {"nodes": nodes, "edges": edges, "truncated": truncated}


def graph_nodes_page(graph: Graph, after: int, limit: int = DEFAULT_ALL_LIMIT) -> dict:
    """One page of every node in the graph, for loading all of it a page at a time: up to `limit`
    nodes whose internal id is past `after`, in id order. `next` is the `after` for the next page:
    the last id of any page that has nodes, so a server whose RESULTSET_SIZE is below `limit` (a short
    page) still pages on; an empty page ends with None. graph_edges_page pages the edges the same way."""
    rows = graph.ro_query(
        "MATCH (n) WHERE id(n) > $after RETURN n, id(n) ORDER BY id(n) LIMIT $limit",
        {"after": after, "limit": limit},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return {"nodes": [serialize_node(row[0]) for row in rows], "next": rows[-1][1] if rows else None}


def graph_edges_page(graph: Graph, after: int, limit: int = DEFAULT_ALL_LIMIT) -> dict:
    """One page of every edge in the graph: up to `limit` edges whose internal id is past `after`, in
    id order, each with its endpoints' ids. `next` as in graph_nodes_page: a short page (the server's
    RESULTSET_SIZE below `limit`) pages on, an empty one ends."""
    rows = graph.ro_query(
        "MATCH (a)-[r]->(b) WHERE id(r) > $after "
        "RETURN type(r), properties(r), a.id, b.id, id(r) ORDER BY id(r) LIMIT $limit",
        {"after": after, "limit": limit},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    edges = [
        {"from": from_id, "to": to_id, "type": rel_type, "properties": _visible_properties(dict(props))}
        for rel_type, props, from_id, to_id, _ in rows
    ]
    return {"edges": edges, "next": rows[-1][4] if rows else None}


def _collect_graph_objects(cell, nodes_by_internal: dict, raw_edges: list) -> None:
    """Recursively pull Node/Edge objects out of one result-set cell. A Cypher
    RETURN can hand back nodes, relationships, paths, lists of those, or plain
    scalars -- we keep the graph objects (keyed by FalkorDB's internal integer
    id) and ignore scalars, which have no place on the canvas."""
    if isinstance(cell, Node):
        nodes_by_internal[cell.id] = cell
    elif isinstance(cell, Edge):
        raw_edges.append(cell)
    elif Path is not None and isinstance(cell, Path):
        for n in cell.nodes():
            nodes_by_internal[n.id] = n
        for e in cell.edges():
            raw_edges.append(e)
    elif isinstance(cell, (list, tuple)):
        for inner in cell:
            _collect_graph_objects(inner, nodes_by_internal, raw_edges)
    elif isinstance(cell, dict):  # a map (`RETURN {items: collect(n)}`): its values, as _serialize_cell does
        for inner in cell.values():
            _collect_graph_objects(inner, nodes_by_internal, raw_edges)


def _serialize_cell(cell):
    """JSON-friendly view of one result-set cell so a query can return data that ISN'T a graph
    entity -- counts, aggregations, property projections (`RETURN e.route, count(*)`). Graph
    objects are compacted (Node -> lean node, Edge -> type + endpoints, Path -> nodes/edges);
    lists and maps recurse; scalars (str/int/float/bool/None) pass through unchanged."""
    if isinstance(cell, Node):
        return serialize_node_lean(cell)
    if isinstance(cell, Edge):
        return {"type": cell.relation, "src": cell.src_node, "dest": cell.dest_node,
                "properties": _visible_properties(dict(cell.properties))}
    if Path is not None and isinstance(cell, Path):
        return {"nodes": [serialize_node_lean(n) for n in cell.nodes()],
                "edges": [e.relation for e in cell.edges()]}
    if isinstance(cell, (list, tuple)):
        return [_serialize_cell(c) for c in cell]
    if isinstance(cell, dict):
        return {k: _serialize_cell(v) for k, v in cell.items()}
    return cell  # scalar


def _result_columns(result) -> list[str]:
    """Column names from a FalkorDB result header. Header entries are typically (type, name)
    pairs; be defensive about bare names and bytes."""
    columns = []
    for col in getattr(result, "header", None) or []:
        name = col[-1] if isinstance(col, (list, tuple)) else col
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        columns.append(str(name))
    return columns


def check_page(limit: int | None, offset: int | None) -> None:
    """Refuse a negative `limit`/`offset` -- it would hand back a negative next_offset that pages forever --
    and one that isn't an int: a JSON `false`/`true` is an int to isinstance, and would mean "all" / "skip one"."""
    for v in (limit, offset):
        if v is not None and (type(v) is not int or v < 0):
            raise ValueError("'limit' and 'offset' must be non-negative integers")


def page_bounds(limit: int | None, offset: int | None, total: int) -> tuple[int, int, int | None]:
    """One page of a `total`-long result: `limit` entries from `offset` (`limit` None or 0: all
    of them). Returns (start, end, next_offset), next_offset None on the last page."""
    check_page(limit, offset)
    start = offset or 0
    end = total if not limit else min(total, start + limit)
    return start, end, (end if end < total else None)


def run_read_query(graph: Graph, cypher: str, limit: int | None = DEFAULT_ALL_LIMIT, *, lean: bool = False,
                   offset: int = 0, lift_cap: bool = True) -> dict:
    """Run an arbitrary user-supplied Cypher query **read-only** (GRAPH.RO_QUERY,
    so any write clause is rejected by FalkorDB itself, not by us) and reshape the
    result two ways: the {nodes, edges} the viewer's canvas speaks, AND `columns`/`rows`
    -- the raw tabular result set -- so a query that returns scalars/aggregations rather
    than graph entities (`RETURN e.route, count(*)`) isn't silently dropped.

    Nodes and relationships are harvested from every cell of the result set for the graph
    view. Relationships carry only their endpoints' *internal* ids, so any endpoint the
    query didn't also return as a node is resolved in one follow-up lookup by internal id --
    that way `MATCH ()-[r]->() RETURN r` still draws real edges instead of dropping them.
    `rows` mirrors the result set row-for-row (each row keyed by column name when the header
    is available, else a positional list), with graph objects compacted and scalars passed
    through. `node_count`/`edge_count`/`row_count` count the whole result. A page is `limit` result
    rows from `offset` (None or 0: all of them): `rows`, the `edges` those rows hold (an edge on
    several rows is on every page holding one), and `nodes` -- the rows' nodes plus those edges'
    endpoints, so a page draws on its own. `next_offset` (counted in rows) is where
    the next page starts, None on the last; `truncated` says this page is not the whole result
    (a later page, or one with more after it). A negative `limit`/`offset` raises ValueError.
    The server's RESULTSET_SIZE cap is lifted first (read_cap); when it can't be and the result or an
    endpoint lookup reaches it, `server_capped` is set and `truncated` too -- what's past the cap is missing.
    The query runs again for each page, so a query paged across calls needs an ORDER BY to keep
    its rows in the same order. `lift_cap=False` leaves the server's cap as it is (read_cap)."""
    check_page(limit, offset)
    cap = read_cap(graph, lift=lift_cap)
    result = graph.ro_query(cypher, timeout=DEFAULT_QUERY_TIMEOUT_MS)
    server_capped = cap is not None and len(result.result_set) >= cap

    nodes_by_internal: dict = {}
    row_nodes: list[list] = []  # per result row: the internal ids of the nodes it holds
    row_edges: list[list] = []  # per result row: the relationships it holds (a page carries its rows' own)
    for row in result.result_set:
        here: dict = {}
        edges_here: list = []
        for cell in row:
            _collect_graph_objects(cell, here, edges_here)
        nodes_by_internal.update(here)
        row_nodes.append(list(here))
        row_edges.append(edges_here)
    raw_edges = [e for es in row_edges for e in es]

    # resolve edge endpoints that weren't themselves returned as nodes
    missing = {
        internal
        for e in raw_edges
        for internal in (e.src_node, e.dest_node)
        if internal not in nodes_by_internal
    }
    if missing:
        # UNWIND + `id(n) = i` plans as a NodeByIdSeek per id; `id(n) IN $ids` is an All Node Scan
        # testing every node against the whole list (#975). The list comes from every edge the query
        # returned, before the row cap, so `MATCH ()-[r]->() RETURN r` can make it repo-sized: chunked.
        # Each lookup is held to the server's cap too: a cut one would silently drop the edges it ends.
        def lookup(q, p=None):
            nonlocal server_capped
            res = graph.ro_query(q, p or {}, timeout=DEFAULT_QUERY_TIMEOUT_MS)
            if cap is not None and len(res.result_set) >= cap:
                server_capped = True
            return res

        rows = ro_rows_chunked(SimpleNamespace(ro_query=lookup),
                               "UNWIND $ids AS i MATCH (n) WHERE id(n) = i RETURN n",
                               {"ids": list(missing)}, "ids")
        for (node,) in rows:
            nodes_by_internal[node.id] = node

    id_by_internal = {
        internal: node.properties.get("id") for internal, node in nodes_by_internal.items()
    }

    def edge_key(e):
        from_id, to_id = id_by_internal.get(e.src_node), id_by_internal.get(e.dest_node)
        return None if from_id is None or to_id is None else (from_id, e.relation, to_id)

    # Pages are result rows: `next_offset` counts rows only, never nodes or endpoints.
    start, end, next_offset = page_bounds(limit, offset, len(result.result_set))

    # The page's edges are the ones its rows hold -- an edge several rows repeat is on every page holding
    # one of them, once per page -- and its nodes are its rows' nodes plus those edges' endpoints, so the
    # canvas can draw the page on its own and no page carries the whole result's edges.
    page_edges = []
    page_internals: dict = {}  # insertion-ordered set
    seen_edges = set()
    for i in range(start, end):
        page_internals.update(dict.fromkeys(row_nodes[i]))
        for e in row_edges[i]:
            key = edge_key(e)
            if key is None or key in seen_edges:
                continue
            seen_edges.add(key)
            page_internals.update(dict.fromkeys((e.src_node, e.dest_node)))
            page_edges.append({
                "from": key[0],
                "to": key[2],
                "type": e.relation,
                "properties": _visible_properties(dict(e.properties)),
            })

    # lean (MCP run_cypher) drops bulky props so e.g. `MATCH (c:GitCommit) RETURN c` can't flood the
    # agent's context with commit messages / changed_files blobs; the viewer (default) keeps full nodes.
    node_ser = serialize_node_lean if lean else serialize_node
    # a node the viewer can render must have an "id" property to key on
    page_nodes = [node_ser(nodes_by_internal[i]) for i in page_internals
                  if i in nodes_by_internal and id_by_internal.get(i) is not None]

    # Tabular view: the raw result set, so non-graph data (counts, aggregations, projected
    # properties) survives. Keyed by column name when the header lines up, else positional.
    columns = _result_columns(result)
    tabular_rows = []
    for row in result.result_set[start:end]:
        cells = [_serialize_cell(c) for c in row]
        if columns and len(columns) == len(cells):
            tabular_rows.append(dict(zip(columns, cells)))
        else:
            tabular_rows.append(cells)

    out = {
        "nodes": page_nodes,
        "edges": page_edges,
        "columns": columns,
        "rows": tabular_rows,
        "node_count": sum(1 for v in id_by_internal.values() if v is not None),
        "edge_count": len({k for k in map(edge_key, raw_edges) if k is not None}),
        "row_count": len(result.result_set),
        "offset": start,
        "next_offset": next_offset,
        # this page is not the whole result: a later page, one with more after it, or the server's cap
        "truncated": start > 0 or next_offset is not None or server_capped,
    }
    if server_capped:
        out["server_capped"] = True
        out["note"] = (f"the server's RESULTSET_SIZE cap ({cap}) cut this result, and this connection can't "
                       "lift it: rows past the cap are missing (set RESULTSET_SIZE -1 on the server)")
    return out


def node_detail(graph: Graph, node_id: str) -> dict | None:
    rows = graph.ro_query(
        "MATCH (n:Entity {id: $id}) RETURN n", {"id": node_id}, timeout=DEFAULT_QUERY_TIMEOUT_MS
    ).result_set
    if not rows:
        return None
    return serialize_node(rows[0][0])


def node_summary(graph: Graph, node_id: str) -> dict | None:
    """Like node_detail, but returns the LEAN node (no `source` text, no bulky props) -- for the
    `center`/endpoint echo of the traversal tools (who_calls/callees/impact_of/trace_entrypoint/
    find_path). The caller already supplied this node's id and does NOT need its full source
    echoed back on every call; that echo, repeated across a multi-call investigation, was the
    single largest avoidable cost in those responses. get_context(id) still returns the full
    node with source when it's actually wanted."""
    rows = graph.ro_query(
        "MATCH (n:Entity {id: $id}) RETURN n", {"id": node_id}, timeout=DEFAULT_QUERY_TIMEOUT_MS
    ).result_set
    if not rows:
        return None
    return _attach_file_paths(graph, [serialize_node_lean(rows[0][0])])[0]


def git_tracked_projects(graph: Graph) -> list[dict]:
    """Every Project node in this graph that git_sync.sync() created (i.e. has a
    repo_uri) -- a graph can hold several (different git-tracked codebases, plus
    whatever the SQL/PL/SQL ingestors wrote), so this always returns a list, never
    assumes there's exactly one."""
    rows = graph.ro_query("MATCH (p:Project) WHERE p.repo_uri IS NOT NULL RETURN p").result_set
    return [serialize_node(row[0]) for row in rows]


def repositories(graph: Graph) -> list[dict]:
    """Compact summary of the git-tracked repositories a graph REPRESENTS -- one entry per
    Project. A graph can hold a single repo or several indexed together (so cross-repo calls
    resolve into one graph), so this is always a list. Just enough per repo to recognize and
    route it: `name`, its `repo_uri`, the ingest `depth` ("fast"|"deep"), and the
    `base_commit` it's currently synced to. Cheaper than git_tracked_projects (which returns
    the full Project nodes) -- meant for the cross-graph landscape in graphs_overview()."""
    rows = graph.ro_query(
        "MATCH (p:Project) WHERE p.repo_uri IS NOT NULL "
        "RETURN p.name, p.repo_uri, p.depth, p.base_commit ORDER BY p.name"
    ).result_set
    return [{"name": r[0], "repo_uri": r[1], "depth": r[2], "base_commit": r[3]} for r in rows]


def neighbors(graph: Graph, node_id: str, limit: int = DEFAULT_ROOT_LIMIT, *,
              lean: bool = False, per_type_cap: int | None = None, offset: int | None = None) -> dict | None:
    """One node plus its immediate (1-hop) neighbors, each direction bounded
    independently at `limit`. Unbounded until now -- a node with a huge fan-out
    (e.g. a Project with thousands of HAS_FILE edges into a large ingested
    codebase) would otherwise return every single one of them: both slow
    (confirmed: 2s+ for ~195k edges against a real-shaped large graph, itself
    at risk of the same query-timeout problem root_nodes had) and overwhelming
    for the viewer to render in one go. `truncated` says so if either
    direction hit it, same convention as all_nodes_and_edges above. `offset` pages through them all:
    each direction in a stable order (by edge), skipping `offset` edges, so a caller that asks again
    with `offset + limit` while `truncated` gets every neighbor without one huge answer."""
    center = node_detail(graph, node_id)
    if center is None:
        return None

    # The viewer (default) wants full nodes capped per direction. The MCP get_context opts into
    # `lean` (drop bulky props -- commit messages, PR/issue bodies, changed_files) and `per_type_cap`
    # (bound EACH edge type so a hot node's thousands of CHANGED/HAS_COMMIT edges from the new
    # provenance layer can't crowd out its structural neighbors), with the true fan-out in `edge_counts`.
    ser = serialize_node_lean if lean else serialize_node
    nodes_by_id: dict[str, dict] = {}
    edges: list[dict] = []
    truncated = False

    if per_type_cap is not None:
        edge_counts: dict[str, dict[str, int]] = {"out": {}, "in": {}}
        for direction in ("out", "in"):
            count_q = ("MATCH (n:Entity {id: $id})-[r]->(m) RETURN type(r), count(*)" if direction == "out"
                       else "MATCH (n:Entity {id: $id})<-[r]-(m) RETURN type(r), count(*)")
            for rel_type, cnt in graph.ro_query(count_q, {"id": node_id},
                                                timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set:
                edge_counts[direction][rel_type] = int(cnt)
            for rel_type in edge_counts[direction]:
                if not _SAFE_REL_TYPE.match(rel_type):  # rel_type comes from the DB; validate before interpolating
                    continue
                fetch_q = (f"MATCH (n:Entity {{id: $id}})-[r:{rel_type}]->(m) RETURN properties(r), m LIMIT $lim"
                           if direction == "out"
                           else f"MATCH (n:Entity {{id: $id}})<-[r:{rel_type}]-(m) RETURN properties(r), m LIMIT $lim")
                # Fetch one past the cap and derive `truncated` from THIS fetch, not the separate count
                # query above -- a concurrent write between the two would otherwise make the stale count
                # under-report truncation.
                rows = graph.ro_query(fetch_q, {"id": node_id, "lim": per_type_cap + 1},
                                      timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
                if len(rows) > per_type_cap:
                    truncated = True
                    rows = rows[:per_type_cap]
                for rel_props, neighbor in rows:
                    serialized = ser(neighbor)
                    nodes_by_id[serialized["id"]] = serialized
                    edges.append(serialize_edge(node_id, serialized["id"], rel_type, rel_props) if direction == "out"
                                 else serialize_edge(serialized["id"], node_id, rel_type, rel_props))
        return {"center": center, "nodes": list(nodes_by_id.values()), "edges": edges,
                "edge_counts": edge_counts, "truncated": truncated}

    page = "ORDER BY id(r) SKIP $offset " if offset is not None else ""  # paging needs a stable order
    outgoing = graph.ro_query(
        f"MATCH (n:Entity {{id: $id}})-[r]->(m) RETURN type(r), properties(r), m {page}LIMIT $limit",
        {"id": node_id, "limit": limit + 1, "offset": offset or 0},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    if len(outgoing) > limit:
        truncated = True
        outgoing = outgoing[:limit]
    for rel_type, rel_props, neighbor in outgoing:
        serialized = ser(neighbor)
        nodes_by_id[serialized["id"]] = serialized
        edges.append(serialize_edge(node_id, serialized["id"], rel_type, rel_props))

    incoming = graph.ro_query(
        f"MATCH (n:Entity {{id: $id}})<-[r]-(m) RETURN type(r), properties(r), m {page}LIMIT $limit",
        {"id": node_id, "limit": limit + 1, "offset": offset or 0},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    if len(incoming) > limit:
        truncated = True
        incoming = incoming[:limit]
    for rel_type, rel_props, neighbor in incoming:
        serialized = ser(neighbor)
        nodes_by_id[serialized["id"]] = serialized
        edges.append(serialize_edge(serialized["id"], node_id, rel_type, rel_props))

    return {"center": center, "nodes": list(nodes_by_id.values()), "edges": edges, "truncated": truncated}


def _validated_rel_type_pattern(rel_types: Sequence[str]) -> str:
    """Relationship types can't be parametrized in Cypher (bound params only
    cover values, never labels/types -- the same constraint graph_client.py's
    write side already documents), so they get interpolated directly into the
    query string. Every caller of this module is expected to be an MCP tool
    argument or similar externally-controlled input, so each type name is
    checked against a plain identifier pattern first -- this is what stands
    between an agent-supplied edge_types list and a Cypher injection."""
    for rel_type in rel_types:
        if not _SAFE_REL_TYPE.match(rel_type):
            raise ValueError(f"invalid relationship type: {rel_type!r}")
    return "|".join(rel_types)


def _link_types(graph: Graph) -> list[str]:
    # one row: a server with a RESULTSET_SIZE cuts a longer answer without a word
    rows = graph.ro_query("CALL db.relationshipTypes() YIELD relationshipType RETURN collect(relationshipType)",
                          timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
    return sorted(rows[0][0])


# Links that don't say one thing uses another: where code is written, what it is made of (every HAS_* link too) and
# which file or module imports which; and two records about it, the tests that ran it and the commits that changed it.
_NOT_USES = frozenset({"DEFINES", "DECLARES", "DEFINED_IN", "CONTAINS", "IMPORTS", "INCLUDES", "COVERS", "CHANGED"})


def use_links(graph: Graph) -> list[str]:
    """The link types of `graph` that say one thing uses another: all it has but HAS_* and `_NOT_USES`, so that a
    type a new ingestor writes is followed without a change here."""
    return [t for t in _link_types(graph)
            if _SAFE_REL_TYPE.match(t) and not t.startswith("HAS_") and t not in _NOT_USES]


def _absent_types_hint(graph: Graph, edge_types: Sequence[str]) -> str | None:
    """What to say when `graph` has no edge of some of the asked `edge_types` (a misspelled `CALL`,
    or `EXTENDS` in a C project), with the types it has: following none of them finds nothing, which
    reads as "no callers"."""
    have = _link_types(graph)
    absent = [t for t in edge_types if t not in have]
    return f"no {' or '.join(absent)} edges in this graph; it has: {', '.join(have) or 'none'}" if absent else None


def _check_limit(limit: int) -> None:
    if type(limit) is not int or limit < 1:
        raise ValueError(f"limit must be a positive integer, got {limit!r}")


def _check_walk(direction: str, max_depth: int, limit: int) -> None:
    if direction not in ("in", "out", "both"):
        raise ValueError(f"direction must be 'in', 'out', or 'both', got {direction!r}")
    if not 1 <= max_depth <= MAX_ALLOWED_DEPTH:
        raise ValueError(f"max_depth must be between 1 and {MAX_ALLOWED_DEPTH}, got {max_depth!r}")
    _check_limit(limit)


def impact_of(
    graph: Graph,
    node_id: str,
    direction: str = "downstream",
    max_depth: int = DEFAULT_MAX_DEPTH,
    edge_types: Sequence[str] | None = None,
    limit: int = DEFAULT_TRAVERSAL_LIMIT,
) -> dict | None:
    """Change-impact traversal: every node reachable from `node_id` within
    `max_depth` hops over `edge_types` (default: CALLS/DEPENDS_ON/READS/WRITES/
    REFERENCES -- the "this uses that" edges every ingestor writes). `direction`
    is "downstream" (what this node's changes could break, following edges
    outward), "upstream" (what could force this node to change, following edges
    inward), or "both" (each direction queried and reported separately, not
    merged, since a node reachable both ways is a genuinely different fact each
    way). Returns None if `node_id` doesn't exist. `limit` bounds each direction
    independently; `truncated` is set if either direction hit it, without ever
    silently dropping a direction's rows below its own limit."""
    center = node_summary(graph, node_id)
    if center is None:
        return None
    if direction not in ("downstream", "upstream", "both"):
        raise ValueError(f"direction must be 'downstream', 'upstream', or 'both', got {direction!r}")
    if not 1 <= max_depth <= MAX_ALLOWED_DEPTH:
        raise ValueError(f"max_depth must be between 1 and {MAX_ALLOWED_DEPTH}, got {max_depth!r}")

    type_pattern = _validated_rel_type_pattern(edge_types or DEFAULT_IMPACT_EDGE_TYPES)

    directions_to_run: list[tuple[str, str]] = []
    if direction in ("downstream", "both"):
        directions_to_run.append(("downstream", f"(n {{id: $id}})-[:{type_pattern}*1..{max_depth}]->(m)"))
    if direction in ("upstream", "both"):
        directions_to_run.append(("upstream", f"(n {{id: $id}})<-[:{type_pattern}*1..{max_depth}]-(m)"))

    impacted: list[dict] = []
    truncated = False
    for dir_label, pattern in directions_to_run:
        rows = graph.ro_query(
            f"MATCH {pattern} RETURN DISTINCT m LIMIT $limit",
            {"id": node_id, "limit": limit + 1},
        ).result_set
        if len(rows) > limit:
            truncated = True
            rows = rows[:limit]
        for (node,) in rows:
            impacted.append({"node": serialize_node_min(node), "direction": dir_label})

    return {
        "center": center,
        "direction": direction,
        "max_depth": max_depth,
        "edge_types": list(edge_types or DEFAULT_IMPACT_EDGE_TYPES),
        "impacted": impacted,
        "truncated": truncated,
    }


def related(
    graph: Graph,
    node_id: str,
    direction: str = "in",
    edge_types: Sequence[str] | None = None,
    max_depth: int = 1,
    limit: int = DEFAULT_TRAVERSAL_LIMIT,
) -> dict | None:
    """Single-source neighbourhood traversal -- the one general "what connects to this
    node" operation the structural list-tools (who_calls/callees/impact/subtypes/
    supertypes) are all special cases of. Every node connected to `node_id` within
    `max_depth` hops over `edge_types` (blank/None = ANY edge type). `direction`: "in"
    (nodes pointing AT node_id -- callers over CALLS,
    subtypes over EXTENDS/IMPLEMENTS, upstream/what-breaks-if-it-changes), "out" (nodes
    node_id points at -- callees, supertypes, downstream), or "both". Minimal node
    records (serialize_node_min); hydrate ids with get_entities. None if node_id is
    unknown; `truncated` set if either direction hit `limit`.

    Callers (`direction="in"`, `edge_types=["CALLS"]`) also cross interface / base-class
    dispatch: a call written against `IFileService.readFile` runs `FileService.readFile`,
    so its caller counts (marked `via_dispatch`). See `_callers_across_dispatch`."""
    center = node_summary(graph, node_id)
    if center is None:
        return None
    _check_walk(direction, max_depth, limit)

    tp = (":" + _validated_rel_type_pattern(edge_types)) if edge_types else ""
    specs: list[tuple[str, str]] = []
    if direction in ("in", "both"):
        specs.append(("in", f"(n:Entity {{id: $id}})<-[{tp}*1..{max_depth}]-(m)"))
    if direction in ("out", "both"):
        specs.append(("out", f"(n:Entity {{id: $id}})-[{tp}*1..{max_depth}]->(m)"))

    seen: dict[str, dict] = {}
    truncated = False
    for dir_label, pattern in specs:
        # `RETURN DISTINCT m LIMIT` -- NOT a path enumeration: FalkorDB can stop once `limit`
        # distinct neighbours are found, so an edge-agnostic or high-max_depth traversal on a
        # hot node can't explode before the limit applies (the earlier `p=...min(length(p))`
        # form did). `:Entity {id}` is an index seek; the query timeout is a further backstop.
        rows = graph.ro_query(
            f"MATCH {pattern} RETURN DISTINCT m LIMIT $limit",
            {"id": node_id, "limit": limit + 1},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        if len(rows) > limit:
            truncated = True
            rows = rows[:limit]
        for (node,) in rows:
            rec = serialize_node_min(node)
            rec["direction"] = dir_label
            prev = seen.setdefault(rec["id"], rec)
            if prev is not rec and prev["direction"] != dir_label:
                prev["direction"] = "both"  # a node reached both inward and outward

    related_nodes = _attach_file_paths(graph, sorted(seen.values(), key=lambda r: (r.get("name") or "")))
    result = {
        "center": center,
        "direction": direction,
        "edge_types": list(edge_types) if edge_types else "any",
        "max_depth": max_depth,
        "related": related_nodes,
        "total": len(related_nodes),
        "truncated": truncated,
    }
    if edge_types and (hint := _absent_types_hint(graph, edge_types)):
        result["hint"] = hint
    if direction == "in" and edge_types and {str(t).upper() for t in edge_types} == {"CALLS"} and not truncated:
        return _callers_across_dispatch(graph, result, node_id, max_depth, limit)
    return result


_DISPATCH_CHUNK = 2000
# The method(s) a call may have been written against when it runs `n`: the interface or base-class
# method of the same name on a type n's owner IMPLEMENTS/EXTENDS (TS/Java/C#/Rust type-level edges),
# plus a method-level IMPLEMENTS edge where the deep pass writes one (Go). A call through an
# interface-typed receiver resolves to that method, not to `n`, so its callers are callers of `n` too.
# A constructor is never dispatched: a caller of the base constructor (every subclass's `super()`) does
# not reach a subclass constructor. Constructors are matched by their kind -- `CONSTRUCTOR` (Java, C#,
# C++, Kotlin, TS/JS, PHP) or `INITIALIZER` (Swift) -- on both ends, since a base may hold an ordinary
# method named like the subclass (`Base.Derived()` vs the `Derived` constructor). Names are a fallback
# only where an ingestor writes no constructor kind: Python's `__init__`/`__new__` (dunder names no other
# language gives an ordinary method), and Ruby's `initialize` (Ruby ids only -- a TS or Swift method named `initialize`/`init` is ordinary).
# Ancestors are collected (DISTINCT) before their methods are scanned -- matching the whole ancestor
# path and methods in one pattern is ~200x slower on a large class graph.
_CTOR_KINDS = ["CONSTRUCTOR", "INITIALIZER"]
_NOT_DISPATCHED = ["__init__", "__new__"]
_RUBY_CTOR = "initialize"
_RUBY_SCHEME = "ruby://"
# Owner labels whose methods have no body to `super()`-call (see `_callers_across_dispatch`).
_INTERFACE_LABELS = ["Interface", "Trait", "Protocol"]
_IS_CTOR = ("(coalesce({v}.kind, '') IN $ctor_kinds OR {v}.name IN $ctors "
            "OR ({v}.name = $ruby_ctor AND {v}.id STARTS WITH $ruby))")
_CTOR_PARAMS = {"ctor_kinds": _CTOR_KINDS, "ctors": _NOT_DISPATCHED, "ruby_ctor": _RUBY_CTOR, "ruby": _RUBY_SCHEME}
_DISPATCH_SOURCES = (
    "MATCH (n:Entity) WHERE n.id IN $ids AND NOT " + _IS_CTOR.format(v="n") + " "
    "MATCH (o)-[:HAS_METHOD]->(n) WITH DISTINCT o, n "
    "MATCH (o)-[:IMPLEMENTS|EXTENDS*1..4]->(t) WITH DISTINCT t, n "
    "MATCH (t)-[:HAS_METHOD]->(s) WHERE s.name = n.name AND s <> n AND NOT " + _IS_CTOR.format(v="s") + " "
    "RETURN DISTINCT n.id, t.id, s.id, s.name, any(l IN labels(t) WHERE l IN $ifaces), "
    "size([(s)-[:HAS_PARAMETER]->(x) | x]), size([(n)-[:HAS_PARAMETER]->(x) | x])"
)
# Languages where an override must repeat the base method's parameter list: there a same-named method
# with another parameter count is an overload, never an override, even when the base has only one.
# (Elsewhere -- TS/JS/Python/Ruby -- an override may add optional parameters. C++ is left out: an
# override may leave a parameter unnamed, which the fast pass need not count.)
_SAME_ARITY_OVERRIDE_SCHEMES = ("java://", "csharp://", "kotlin://")
# Go's deep pass writes the concrete -> interface method link itself: exact, no name matching.
_METHOD_IMPLEMENTS = "MATCH (n:Entity) WHERE n.id IN $ids MATCH (n)-[:IMPLEMENTS]->(s) RETURN DISTINCT n.id, s.id"
# One row per DISTINCT caller (with the targets it calls), capped in the database: a hot method's
# whole caller set is never shipped to Python when `limit` is small. A sibling override's `super.m()`
# is filtered out BEFORE the cap, so it never uses up a row: a caller is dropped when it is a Method
# and EVERY target it calls here is a base-class method ($bases) of its own name on a type its owner
# EXTENDS/IMPLEMENTS -- a real override calling up. A same-named method of an unrelated type
# (`Helper.dispose`, `Composite.dispose(child)` calling `child.dispose()`) is an ordinary caller.
_CALLERS_OF = (
    "MATCH (n:Entity) WHERE n.id IN $ids MATCH (m)-[:CALLS]->(n) "
    "WITH m, n, CASE WHEN n.id IN $bases AND n.name = m.name AND 'Method' IN labels(m) "
    "THEN size([(m)<-[:HAS_METHOD]-()-[:IMPLEMENTS|EXTENDS*1..4]->()-[:HAS_METHOD]->(n) | 1]) > 0 "
    "ELSE false END AS up "
    "WITH m, collect(DISTINCT n.id) AS called, collect(up) AS ups WHERE NOT all(u IN ups WHERE u) "
    "RETURN m, called LIMIT $cap"
)


def _dispatch_sources(graph: Graph, ids: list[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(interface sources, base-class sources) for the methods `ids`: the id of each method a call may have
    been written against -> which of `ids` that call may run. Same-name methods on an ancestor are the
    dispatch candidates; when that ancestor OVERLOADS the name (several methods), only those with the same
    parameter count as the reached method are kept -- a call to `read(string)` must not count for the
    override of `read(int)` -- and in Java/C#/Kotlin, whose overrides keep the base's parameter list, a lone
    base method of another count is not kept either."""
    ifaces: dict[str, set[str]] = {}
    bases: dict[str, set[str]] = {}
    by_pair: dict[tuple[str, str], list[tuple]] = {}
    for i in range(0, len(ids), _DISPATCH_CHUNK):
        rows = graph.ro_query(_DISPATCH_SOURCES, {"ids": ids[i:i + _DISPATCH_CHUNK], "ifaces": _INTERFACE_LABELS,
                                                  **_CTOR_PARAMS},
                              timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
        for nid, tid, sid, _sname, is_iface, s_arity, n_arity in rows:
            by_pair.setdefault((nid, tid), []).append((sid, is_iface, s_arity, n_arity))
        for nid, sid in graph.ro_query(_METHOD_IMPLEMENTS, {"ids": ids[i:i + _DISPATCH_CHUNK]},
                                     timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set:
            ifaces.setdefault(sid, set()).add(nid)
    for (nid, _tid), cands in by_pair.items():
        # an overload set on that ancestor, or a language whose overrides keep the parameter list:
        # keep the same-arity ones only
        if len(cands) > 1 or nid.startswith(_SAME_ARITY_OVERRIDE_SCHEMES):
            cands = [c for c in cands if c[2] == c[3]]
        for sid, is_iface, _sa, _na in cands:
            (ifaces if is_iface else bases).setdefault(sid, set()).add(nid)
    return ifaces, bases


def _callers_across_dispatch(graph: Graph, direct: dict, node_id: str, max_depth: int, limit: int) -> dict:
    """`related(direction="in", edge_types=["CALLS"])`: the plain caller walk (`direct`, already
    computed and NOT truncated), plus the callers reached across interface / base-class dispatch, up to
    `limit` in all. Each level of the walk below also takes the callers of the interface/base methods a
    reached method may have been called through (`_dispatch_sources`); that hop does not use up a level.
    A caller NOT in the plain walk carries `via_dispatch: true` -- so a caller with any direct path is
    never flagged, and one reached only through a dispatch-only caller is. Direct callers come first,
    so `limit` never drops one in favour of a dispatch-only caller.

    A same-name METHOD of a subtype calling a base-CLASS method is taken for a `super.m()` call from a
    sibling override, which can't reach this override, and is left out in the query (`_CALLERS_OF`), so it
    never uses up the cap; an interface method has no body to call that way."""
    seen: dict[str, dict] = {r["id"]: r for r in direct["related"]}
    added: dict[str, dict] = {}
    expanded = {node_id}
    frontier = [node_id]
    truncated = False
    for _ in range(max_depth):
        if not frontier or truncated:
            break
        ifaces, bases = _dispatch_sources(graph, frontier)
        targets = sorted({*frontier, *ifaces, *bases})
        nxt: list[str] = []
        cap = limit + len(seen) + len(added) + 1
        for i in range(0, len(targets), _DISPATCH_CHUNK):
            rows = graph.ro_query(_CALLERS_OF, {"ids": targets[i:i + _DISPATCH_CHUNK], "cap": cap,
                                                "bases": sorted(bases)},
                                  timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
            if len(rows) >= cap:
                truncated = True
            for node, called in rows:
                rec = serialize_node_min(node)
                rid = rec["id"]
                if rid not in expanded:
                    expanded.add(rid)
                    nxt.append(rid)
                if rid in seen or rid in added:
                    continue
                if len(seen) + len(added) >= limit:
                    truncated = True
                    break
                rec["direction"] = "in"
                rec["via_dispatch"] = True
                added[rid] = rec
            if truncated:
                break
        frontier = nxt

    if not added:
        return {**direct, "truncated": direct["truncated"] or truncated}
    related_nodes = sorted([*seen.values(), *_attach_file_paths(graph, list(added.values()))],
                           key=lambda r: (r.get("name") or ""))
    return {**direct, "related": related_nodes, "total": len(related_nodes), "truncated": truncated}


# What a class, file or module holds: every type, nested module and callable below it. A sub-package or a
# sub-namespace is not inside its parent: it answers for itself. Only HAS_* links are followed more than one
# step. `DEFINES` can't be: a Go, Java, Rust, C++ or Lean File also DEFINES the Package, Module or Namespace it
# is a part of, and that node HAS the functions of all the other files.
_HOLDS = f"{_CONTAINS}|HAS_PROCEDURE|HAS_THEOREM|HAS_MODULE|HAS_SUBMODULE"
_HELD = (f"MATCH (c:Entity {{id: $id}})-[:{_HOLDS}*1..]->(m:Entity) "
         "RETURN DISTINCT m.id, m.name, labels(m)")
# Links to what a node is made of but doesn't answer for: a Go or Java build module's packages (most of a repository),
# a Cargo package's crates, a C# solution's projects, and the packages and namespaces below one.
_MADE_OF = {"HAS_PACKAGE": "packages", "HAS_SUBPACKAGE": "packages", "HAS_TARGET": "crates", "HAS_PROJECT": "projects",
            "HAS_NAMESPACE": "namespaces", "HAS_SUBNAMESPACE": "namespaces"}
_PARTS = f"MATCH (c:Entity {{id: $id}})-[r:{'|'.join(_MADE_OF)}]->() RETURN DISTINCT type(r)"
# What a File is linked to itself, one query per kind of link.
_FILE_HOLDS = (
    "MATCH (f:Entity {id: $id})-[:DEFINES]->(x:Entity) "
    "WHERE NOT any(l IN labels(x) WHERE l IN ['Package', 'Module', 'Crate', 'Namespace']) "
    "RETURN DISTINCT x.id, x.name, labels(x)",
    # C and C++: a header answers for the functions and methods it declares, wherever their bodies are. Not for
    # a type it only names (`class Store;`).
    "MATCH (f:Entity {id: $id})-[:DECLARES]->(x:Entity) WHERE any(l IN labels(x) WHERE l IN ['Function', 'Method']) "
    "RETURN DISTINCT x.id, x.name, labels(x)",
    # The only link to its file a Kotlin, C#, PHP, Swift or Ruby type has. A C++ type has one to every header
    # with a forward declaration of it (`class Store;`) too: those only DECLARE it.
    "MATCH (f:Entity {id: $id})<-[:DEFINED_IN]-(x:Entity) WHERE NOT (f)-[:DECLARES]->(x) "
    "RETURN DISTINCT x.id, x.name, labels(x)",
    # Julia: a file defines methods, and a call is an edge to the function they are methods of
    "MATCH (f:Entity {id: $id})<-[:DEFINED_IN]-(:Method)<-[:HAS_METHOD]-(x:Function) "
    "RETURN DISTINCT x.id, x.name, labels(x)",
)
# What a file's types hold, without what another file defines: a Go method, a C++ method defined out of line,
# a method of a reopened Ruby class or a Swift extension (those carry their own `file_path`, C# `file`). It starts at
# the types no other of $ids holds: from each link of a chain of nested types, the rest would be walked again.
_HELD_BY_TYPES = (f"MATCH (t:Entity) WHERE t.id IN $ids OPTIONAL MATCH (up:Entity)-[:{_HOLDS}]->(t) WHERE up.id IN $ids "
                  f"WITH t, count(up) AS holders WHERE holders = 0 MATCH (t)-[:{_HOLDS}*1..]->(m:Entity) "
                  "WHERE NOT ()-[:DEFINES|DECLARES]->(m) AND NOT (m)-[:DEFINED_IN]->() "
                  "AND (coalesce(m.file_path, m.file) IS NULL OR coalesce(m.file_path, m.file) = $path) "
                  "RETURN DISTINCT m.id, m.name, labels(m)")
# The most members one answer is made of. A crate or a root namespace can hold most of a repository, and walking
# from all of it is slow. A cut list is not used at all: calls from the members it left out would look like calls
# from outside.
_MAX_MEMBERS = 5_000
# Languages where only a path ties some functions or methods to their File. The other readers link what they give a
# path to its File as well (C, Lean, a SCIP import) or store no path, so a search by path would find nothing more.
_TIED_BY_PATH = ("ruby://", "swift://", "csharp://")
# A top-level Kotlin function neither linked to its File nor carrying its path: nothing says which file it is in.
_KOTLIN_FILE_HINT = ("this file's top-level functions are not linked to it in the graph -- ask for one by name, "
                     "or for their package")
# One row per DISTINCT callee, with the callers among $ids: `_CALLERS_OF` the other way round.
_CALLEES_OF = ("MATCH (n:Entity) WHERE n.id IN $ids MATCH (n)-[:CALLS]->(m) "
               "WITH m, collect(DISTINCT n.id) AS callers RETURN m, callers LIMIT $cap")
# The same over the other links, with the types that join the two. `%s`: the types.
_USERS_OF = ("MATCH (n:Entity) WHERE n.id IN $ids MATCH (m)-[r:%s]->(n) "
             "WITH m, collect(DISTINCT n.id) AS used, collect(DISTINCT type(r)) AS links RETURN m, used, links LIMIT $cap")
_USED_BY = ("MATCH (n:Entity) WHERE n.id IN $ids MATCH (n)-[r:%s]->(m) "
            "WITH m, collect(DISTINCT n.id) AS users, collect(DISTINCT type(r)) AS links RETURN m, users, links LIMIT $cap")


def _is_callable(labels: Sequence[str]) -> bool:
    return not set(labels).isdisjoint(CALLABLE_LABELS)


def _callables_at(graph: Graph, read: Callable[..., list[tuple]], file_id: str, path: str) -> list[tuple]:
    """The functions and methods that carry `path` as their own file: the only thing that ties a Ruby or Swift
    function, or a method of a class reopened, extended or continued (C# `partial`) in this file, to the File
    `file_id`. Only those of the file's own project: two projects of a graph may each have a `lib/util.rb`."""
    project = file_id.split("/file/", 1)[0]
    # a longer project id that starts the same (`csharp://shop/api` and `csharp://shop/api.tests`)
    others = graph.ro_query("MATCH (p:Project) WHERE p.id STARTS WITH $project AND p.id <> $project RETURN p.id",
                            {"project": project}, timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
    ours, theirs = [f"{project}/", f"{project}."], [f"{pid}{sep}" for (pid,) in others for sep in "/."]
    rows: list[tuple] = []
    for label in ("Function", "Method"):  # by label: `file_path` has no index
        # by project in the query: `read` cuts a long reply, and another project's functions must not fill it
        rows += read(f"MATCH (m:{label}) WHERE (m.file_path = $path OR m.file = $path) "
                     "AND any(p IN $ours WHERE m.id STARTS WITH p) AND NOT any(p IN $theirs WHERE m.id STARTS WITH p) "
                     "RETURN m.id, m.name, labels(m)", path=path, ours=ours, theirs=theirs)
    return rows


def _kotlin_functions_unlinked(graph: Graph, file_id: str) -> bool:
    """Whether the Kotlin File `file_id` may hold top-level functions the graph doesn't show in it: none is linked
    to it, and its project has some that are linked to no file. Without those there is nothing to miss, as in a
    file with only classes."""
    def one(query: str, **params) -> bool:
        return bool(graph.ro_query(f"{query} RETURN x.id LIMIT 1", params, timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set)

    if one("MATCH (f:Entity {id: $id})<-[:DEFINED_IN]-(x:Function)", id=file_id):
        return False
    project = file_id.split("/file/", 1)[0]
    return one("MATCH (x:Function) WHERE (x.id STARTS WITH $below OR x.id STARTS WITH $top) "
               "AND NOT (x)-[:DEFINED_IN]->()", below=f"{project}/", top=f"{project}.")


def _members(graph: CapWatch, center: dict) -> tuple[dict[str, str], dict[str, str]] | None:
    """(callables, types) that `center` (a class, struct, interface, file, module, package...) holds, at any
    depth, as {id: name}, or None when there are more than `_MAX_MEMBERS` or the server cut the list
    (`graph.hit`). A type counts because it can be called itself: a Python call to a class without an `__init__`
    of its own is a CALLS edge to the class. A file holds what it defines, never what another file of its package
    does."""
    cut = False

    def read(query: str, **params) -> list[tuple]:
        nonlocal cut
        rows = [tuple(r) for r in graph.ro_query(f"{query} LIMIT $cap", {**params, "cap": _MAX_MEMBERS + 1},
                                                 timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set]
        cut = cut or len(rows) > _MAX_MEMBERS
        return rows

    rows = read(_HELD, id=center["id"])
    if center.get("label") == "File":
        for query in _FILE_HOLDS:
            rows += read(query, id=center["id"])
        path = graph.ro_query("MATCH (f:Entity {id: $id}) RETURN f.path", {"id": center["id"]},
                              timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set[0][0]
        if path and str(center["id"]).startswith(_TIED_BY_PATH):
            rows += _callables_at(graph, read, center["id"], path)
        types = sorted({mid for mid, _name, labels in rows if not _is_callable(labels)})
        for i in range(0, len(types), _DISPATCH_CHUNK):
            rows += read(_HELD_BY_TYPES, ids=types[i:i + _DISPATCH_CHUNK], path=path)
    callables: dict[str, str] = {}
    held_types: dict[str, str] = {}
    for mid, name, labels in rows:
        if mid != center["id"]:
            (callables if _is_callable(labels) else held_types)[str(mid)] = str(name or mid)
    if cut or graph.hit or len(callables) + len(held_types) > _MAX_MEMBERS:
        return None
    return callables, held_types


def _links_on_the_way(found: dict[str, dict], ends: Sequence[str], types: Sequence[str], direction: str) -> set[str]:
    """The link types on the way to a node that links of `types` (none: a call) join to `ends`, nodes of `found` or
    roots. Empty when calls alone lead to it."""
    before = [((found.get(e) or {}).get("links") or {}).get(direction) for e in ends]
    if not types and not all(before):
        return set()
    called = [["CALLS"] if e in found else [] for e in ends]  # a root is where the way starts
    return {*(types or ["CALLS"]), *(t for links, call in zip(before, called) for t in links or call)}


def _uses_of_all(graph: Graph | CapWatch, roots: dict[str, str], direction: str, max_depth: int, limit: int,
                 types: Sequence[str], dispatched: Collection[str] | None = None) -> tuple[dict[str, dict], bool]:
    """What uses (`direction` "in") or is used by ("out") all `roots` ({id: name}) together, over calls and the
    other links of `types`, one level at a time: two queries per level, or up to five when callers cross dispatch
    (two find the interface/base methods, one more their callers), not a walk per root, and none after `limit`
    nodes. Each takes `_DISPATCH_CHUNK` ids at once. Returns ({id: record}, whether `limit` stopped it). Links
    between roots are left out; a function alone may call itself.

    A record says how many links away it is (`hop`), and in `members[direction]` which roots it uses or is used by
    at that distance, when there are several. Callers and callees come before the others of their level. A node
    that calls alone don't lead to carries in `links[direction]` the link types on the way. With `dispatched`, the
    roots that are methods, callers also cross interface / base-class dispatch, as in `_callers_across_dispatch`;
    those come after the direct ones of their level and carry `via_dispatch: true`."""
    found: dict[str, dict] = {}
    reach: dict[str, set[str]] = {rid: {rid} for rid in roots}  # node -> the roots it leads to
    inside = roots if len(roots) > 1 else {}
    calls = _CALLERS_OF if direction == "in" else _CALLEES_OF
    others = "|".join(t for t in types if t != "CALLS")
    linked = (_USERS_OF if direction == "in" else _USED_BY) % others
    frontier = sorted(roots)
    for hop in range(1, max_depth + 1):
        sources: dict[str, set[str]] = {}
        bases: dict[str, set[str]] = {}
        if dispatched is not None:
            ifaces, bases = _dispatch_sources(graph, [n for n in frontier if hop > 1 or n in dispatched])
            for many in (ifaces, bases):
                for sid, runs in many.items():
                    sources.setdefault(sid, set()).update(runs)
        level: dict[str, dict] = {}
        steps = [(calls, frontier, False), (calls, sorted(sources.keys() - set(frontier)), True)]
        for query, ids, across in [*steps, (linked, frontier, False)] if others else steps:
            for i in range(0, len(ids), _DISPATCH_CHUNK):
                # At most the roots and the nodes already found come back again, so a full reply holds
                # more than `limit` nodes and the check below stops the walk. (One the server cut shorter is
                # noted by the CapWatch.)
                params = {"ids": ids[i:i + _DISPATCH_CHUNK], "cap": limit + len(found) + len(roots) + 1}
                if query is _CALLERS_OF:
                    params["bases"] = sorted(bases) if across else []
                for node, ends, *by in graph.ro_query(query, params, timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set:
                    nid = node.properties.get("id")
                    if nid is None or nid in inside or nid in found:
                        continue
                    if across:
                        ends = sorted(set().union(*(sources[e] for e in ends)))
                    indirect = across or (hop > 1 and all(found[e].get("via_dispatch") for e in ends))
                    links = _links_on_the_way(found, ends, by[0] if by else (), direction)
                    rec = level.get(nid)
                    if rec is None:
                        if len(found) + len(level) >= limit:
                            return _with_members(found | level, reach, roots, direction), True
                        rec = level[nid] = {**serialize_node_min(node), "direction": direction, "hop": hop}
                        if indirect:
                            rec["via_dispatch"] = True
                        if links:
                            rec["links"] = {direction: sorted(links)}
                    elif (across and not rec.get("via_dispatch")) or (by and "links" not in rec):
                        continue  # it calls a root directly: what it may also reach is not a call it makes
                    else:
                        if not indirect:
                            rec.pop("via_dispatch", None)
                        if not links:
                            rec.pop("links", None)
                        elif "links" in rec:
                            rec["links"] = {direction: sorted(links.union(rec["links"][direction]))}
                    reach.setdefault(nid, set()).update(*(reach[e] for e in ends))
        if not level:
            break
        found |= level
        frontier = sorted(level)
    return _with_members(found, reach, roots, direction), False


def _with_members(found: dict[str, dict], reach: dict[str, set[str]], roots: dict[str, str],
                  direction: str) -> dict[str, dict]:
    if len(roots) > 1:
        for nid, rec in found.items():
            rec["members"] = {direction: {"hop": rec["hop"], "names": sorted({roots[r] for r in reach[nid]})}}
    return found


def _answers_for(graph: Graph, reader: CapWatch, center: dict) -> tuple[dict[str, str], dict[str, str], str | None]:
    """(callables, types) as {id: name} that an answer for `center` covers: a function itself; for a class, struct,
    interface, file or module, everything it holds. And what to say when that leaves something out.

    Some answer for themselves only: a node that holds more than `_MAX_MEMBERS`, and one made of packages (a
    Project, a Go or Java build module). Those packages are not among what it holds here, so links from them would
    look like links from outside."""
    def only_itself(why: str, parts: str = "modules, files or classes") -> tuple[dict, dict, str]:
        return {}, {}, f"{why}, so only its own links are here -- ask for one of its {parts}"

    cid, label = str(center["id"]), center.get("label")
    if label in CALLABLE_LABELS:
        return {cid: str(center.get("name") or cid)}, {}, None
    if label == "Project":
        return only_itself("it is a whole project")
    below = {t for (t,) in graph.ro_query(_PARTS, {"id": cid}, timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set}
    members = ({}, {}) if "HAS_PACKAGE" in below else _members(reader, center)
    if members is None:
        return only_itself(f"{_server_cuts(reader)}; it may hold more functions and types than that" if reader.hit
                           else f"it holds more than {_MAX_MEMBERS:,} functions and types")
    if below and not any(members):
        made_of = " and ".join(sorted({_MADE_OF[t] for t in below}))
        return only_itself(f"it is made of {made_of}", f"{made_of}, files or classes")
    unlinked = label == "File" and cid.startswith("kotlin://") and _kotlin_functions_unlinked(graph, cid)
    return *members, _KOTLIN_FILE_HINT if unlinked else None


def _server_cuts(reader: CapWatch) -> str:
    return (f"the server cuts a reply at {reader.cap} rows, and this connection can't lift that (set RESULTSET_SIZE "
            "-1 on the server)")


def related_uses(graph: Graph, node_id: str, direction: str = "in", max_depth: int = 1,
                 limit: int = DEFAULT_TRAVERSAL_LIMIT) -> tuple[dict | None, dict[str, bool]]:
    """`related` when no edge type is named: what uses `node_id` ("in"), or what it uses ("out"), over every link of
    the graph but the structure ones (`use_links`), nearest first. A class, struct, interface, file or module
    answers for everything it holds (`_answers_for`); links between those are left out. `_uses_of_all` says what a
    record carries. For a node found in both directions `hop` is the nearer of the two, and `hops` gives each when
    they differ.

    Returns `related`'s answer (None if `node_id` is unknown), and {id: is it callable} of the node and what it
    holds. When the server cuts replies and this connection can't lift that, `truncated` and `server_capped` are
    set."""
    center = node_summary(graph, node_id)
    if center is None:
        return None, {}
    _check_walk(direction, max_depth, limit)
    types = use_links(graph)
    reader = CapWatch(graph, read_cap(graph))
    callables, held_types, hint = _answers_for(graph, reader, center)
    members_cut = reader.hit
    roots = {center["id"]: str(center.get("name") or center["id"]), **held_types, **callables}
    seen: dict[str, dict] = {}
    truncated = False
    for way in ("in", "out"):
        if direction not in (way, "both"):
            continue
        # `related` crosses dispatch for direction "in" alone; so does this
        found, stopped = _uses_of_all(reader, roots, way, max_depth, limit, types,
                                      callables if direction == "in" else None)
        truncated = truncated or stopped
        for nid, rec in found.items():
            prev = seen.setdefault(nid, rec)
            if prev is not rec:  # it uses one of them and is used by another
                prev["direction"] = "both"
                if prev["hop"] != rec["hop"]:
                    prev["hops"] = {"in": prev["hop"], "out": rec["hop"]}
                prev["hop"] = min(prev["hop"], rec["hop"])
                for key in ("members", "links"):
                    if key in rec:
                        prev.setdefault(key, {}).update(rec[key])
    nodes = _attach_file_paths(graph, sorted(seen.values(), key=lambda r: (r.get("name") or "")))
    answer = {"center": center, "direction": direction, "edge_types": types, "max_depth": max_depth, "related": nodes,
              "total": len(nodes), "truncated": truncated or reader.hit}
    if len(roots) > 1:
        answer["through_members"] = len(callables)
    if reader.hit:
        answer["server_capped"] = True
        if not members_cut:
            hint = "; ".join(filter(None, (hint, f"{_server_cuts(reader)}: some links may be missing here")))
    if hint:
        answer["hint"] = hint
    return answer, {rid: rid in callables for rid in roots}


def get_entities(graph: Graph, ids: Sequence[str], fields: Sequence[str] | None = None) -> dict:
    """The hydrate step: full records (or a chosen subset of attributes) for a LIST of
    node ids -- what you call after related/locate/search/path_between hand back ids and
    minimal records. `fields` picks property keys (id/label/name are always kept); omit
    for the whole node (including `source`). Duplicate ids are collapsed and input order is
    preserved; unknown ids are returned in `missing`. At most `MAX_GET_ENTITIES_IDS` ids are
    honoured (each record can carry full `source`); beyond that the tail is dropped and
    `truncated` is set."""
    seen_ids: set[str] = set()
    unique: list[str] = []
    for i in ids:  # dedupe, preserve order
        if i not in seen_ids:
            seen_ids.add(i)
            unique.append(i)
    truncated = len(unique) > MAX_GET_ENTITIES_IDS
    ids = unique[:MAX_GET_ENTITIES_IDS]
    if not ids:
        return {"entities": [], "missing": [], "truncated": truncated}
    # `:Entity` makes this an id-index seek over the ids, not a graph-wide scan.
    rows = graph.ro_query(
        "MATCH (n:Entity) WHERE n.id IN $ids RETURN n", {"ids": ids},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    want = set(fields) if fields is not None else None
    by_id: dict[str, dict] = {}
    for (node,) in rows:
        full = serialize_node(node)
        if want is not None:
            props = full.get("properties", {})
            full = {
                "id": full["id"], "label": full["label"], "name": full["name"],
                "properties": {k: v for k, v in props.items() if k in want},
            }
        by_id[full["id"]] = full
    if want is None or "file_path" in want:
        # Most ingestors (Rust, Go, Java, C++, C#) store no `file_path` on a symbol: the File that
        # DEFINES it is where it lives. Fill it in the way locate/get_context already do.
        _attach_file_paths(graph, list(by_id.values()))
    entities = [by_id[i] for i in ids if i in by_id]
    missing = [i for i in ids if i not in by_id]
    return {"entities": entities, "missing": missing, "truncated": truncated}


_VALIDATIONS_NOT_EXTRACTED_NOTE = (
    "Validation/branch-condition extraction doesn't exist in the current PL/SQL or C# "
    "ingestors -- this closure covers CALLS reachability, READS/WRITES table usage and "
    "the tables its ORM models map to only. See CONTRIBUTING.md / README.md for the current schema."
)


def _endpoint_handlers(graph: Graph, endpoint_id: str) -> list[Node]:
    """The handler(s) that EXPOSE an APIEndpoint -- an endpoint has no outgoing CALLS of its
    own, so its behavioral closure starts from whatever code exposes it (a C# controller
    Method, a Python route-decorated Function/Method)."""
    rows = graph.ro_query(
        "MATCH (h)-[:EXPOSES_ENDPOINT]->(e:Entity {id: $id}) RETURN h",
        {"id": endpoint_id},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return [row[0] for row in rows]


def _closure_across_seam(
    graph: Graph, root_ids: list[str], call_type_pattern: str, depth_range: str, limit: int
) -> tuple[list[dict], bool]:
    """The behavioral closure of `root_ids`, following CALLS AND transitively crossing the HTTP
    seam so an entry point's trace spans services rather than stopping at the first repo boundary.

    A call that leaves over HTTP is `caller -[:CALLS_API]-> (:APIEndpoint) <-[:EXPOSES_ENDPOINT]-
    handler`; the stitch resolves that endpoint to its handler(s) in whatever repo/language serves
    it, so we treat that triple as one "call" step and continue the CALLS closure from the handler.
    Purely additive: on a graph with no CALLS_API edges the seam pass finds nothing and the result
    is exactly the old single-query CALLS closure. Returns (nodes excluding the roots, truncated)."""
    reached: dict[str, dict] = {}
    root_set = set(root_ids)
    frontier = list(root_ids)
    frontier_seen = set(root_ids)
    truncated = False
    while frontier and len(reached) <= limit:
        rows = graph.ro_query(
            f"UNWIND $roots AS rid MATCH (n:Entity {{id: rid}})-[:{call_type_pattern}*{depth_range}]->(m) "
            "RETURN DISTINCT m LIMIT $limit",
            {"roots": frontier, "limit": limit + 1},
        ).result_set
        if len(rows) > limit:
            truncated = True
        for row in rows[:limit]:
            node = serialize_node_min(row[0])
            if node["id"] not in reached and node["id"] not in root_set:
                reached[node["id"]] = node
        # Cross the seam: any node so far that calls an endpoint reaches that endpoint's handler(s).
        seam_rows = graph.ro_query(
            "UNWIND $ids AS rid MATCH (n:Entity {id: rid})-[:CALLS_API]->(:APIEndpoint)"
            "<-[:EXPOSES_ENDPOINT]-(h) RETURN DISTINCT h",
            {"ids": list(frontier_seen | reached.keys())},
        ).result_set
        frontier = []
        for row in seam_rows:
            handler = serialize_node_min(row[0])
            if handler["id"] not in frontier_seen:
                frontier_seen.add(handler["id"])
                frontier.append(handler["id"])
                if handler["id"] not in reached and handler["id"] not in root_set:
                    reached[handler["id"]] = handler
    return list(reached.values()), truncated


def trace_entrypoint(
    graph: Graph,
    entry_id: str,
    max_depth: int | None = None,
    limit: int = DEFAULT_TRAVERSAL_LIMIT,
) -> dict | None:
    """The "rewrite closure" for a capability's entry point (a PL/SQL Procedure/
    Function or a C# Method/APIEndpoint): every function reachable via CALLS,
    plus every Table reached via READS/WRITES from the entry point or anything
    in its call closure -- crossing the real PL/SQL-to-SQL Table link where one
    exists. `max_depth` is None by default (unbounded -- "complete closure" is
    the whole point of this tool; a depth cap would silently reintroduce the
    missing-fan-out risk it exists to close), but `limit` still bounds total
    rows returned per section as a safety net against a runaway query, and
    `truncated` says so if it did.

    `tables_mapped` is every Table an ORM model in the closure maps to (the
    ORM stitch's Class -MAPS_TO-> Table): the closure reaches a model when it
    constructs it (a CALLS edge to the Class, or to its `__init__`) or calls
    one of its methods. MAPS_TO says which table a model stands for, not
    whether the code reads or writes it, so these tables get their own list
    rather than a guessed place in `tables_read`/`tables_written` -- a table
    that also has a READS/WRITES edge from the closure is in both.

    `validations` is always None today: no current ingestor extracts validation
    or branch-condition logic, so this cannot yet return that dimension --
    reported explicitly (with `validations_note` explaining why) rather than
    omitted, so a caller can tell "not applicable" apart from "not built yet."
    Returns None if `entry_id` doesn't exist."""
    entry = node_summary(graph, entry_id)
    if entry is None:
        return None
    if max_depth is not None and not 1 <= max_depth <= MAX_ALLOWED_DEPTH:
        raise ValueError(f"max_depth must be None or between 1 and {MAX_ALLOWED_DEPTH}, got {max_depth!r}")

    call_type_pattern = _validated_rel_type_pattern(DEFAULT_CLOSURE_CALL_EDGE_TYPES)
    depth_range = f"1..{max_depth}" if max_depth is not None else "1.."

    # An APIEndpoint is exposed BY a handler and has no outgoing CALLS itself; entering via
    # one, start the closure from its handler(s) so "the behavior of this endpoint" reaches
    # real code. Any other entry starts the closure from itself, as before.
    handler_nodes = _endpoint_handlers(graph, entry_id) if entry["label"] == "APIEndpoint" else []
    roots = [serialize_node_min(h) for h in handler_nodes] if handler_nodes else [entry]
    root_ids = [r["id"] for r in roots]

    # CALLS closure from the root(s), transitively crossing the HTTP seam so the trace is truly
    # end to end -- a checkout that hops React -> C# gateway -> Python platform reaches the
    # money-moving code, not just the first service's handler.
    closure, functions_truncated = _closure_across_seam(
        graph, root_ids, call_type_pattern, depth_range, limit
    )
    # When entering via an endpoint, the handler(s) themselves are part of the behavior.
    entered_handlers = [r for r in roots if r["id"] != entry_id] if handler_nodes else []
    functions = entered_handlers + closure
    closure_ids = root_ids + [f["id"] for f in closure]

    data_type_pattern = _validated_rel_type_pattern(DEFAULT_CLOSURE_DATA_EDGE_TYPES)
    table_rows = graph.ro_query(
        f"""
        UNWIND $ids AS fid
        MATCH (n:Entity {{id: fid}})-[rel:{data_type_pattern}]->(t)
        RETURN DISTINCT t, type(rel)
        LIMIT $limit
        """,
        {"ids": closure_ids, "limit": limit + 1},
    ).result_set
    tables_truncated = len(table_rows) > limit
    tables_read = []
    tables_written = []
    for table, rel_type in table_rows[:limit]:
        (tables_read if rel_type == "READS" else tables_written).append(serialize_node_min(table))

    # An ORM model in the closure -- the Class itself (a constructor call) or one of its methods
    # (`__init__` included) -- reaches the Table the ORM stitch mapped it to. Zero HAS_METHOD hops
    # is the Class node itself.
    mapped_rows = graph.ro_query(
        """
        UNWIND $ids AS fid
        MATCH (n:Entity {id: fid})<-[:HAS_METHOD*0..1]-(:Class)-[:MAPS_TO]->(t:Table)
        RETURN DISTINCT t
        LIMIT $limit
        """,
        {"ids": closure_ids, "limit": limit + 1},
    ).result_set
    mapped_truncated = len(mapped_rows) > limit
    tables_mapped = [serialize_node_min(row[0]) for row in mapped_rows[:limit]]

    return {
        "entry": entry,
        "functions": functions,
        "tables_read": tables_read,
        "tables_written": tables_written,
        "tables_mapped": tables_mapped,
        "validations": None,
        "validations_note": _VALIDATIONS_NOT_EXTRACTED_NOTE,
        "max_depth": max_depth,
        "truncated": functions_truncated or tables_truncated or mapped_truncated,
    }


_PREVIEW_LINES = 40
_MAX_RANGE_LINES = 200
_DOC_CHARS = 300
_CONTEXT_CALLS = 10
_CONTEXT_NEIGHBORS = 25
_PER_TYPE_NEIGHBORS = 10  # per edge type within a direction, so one hot type can't fill the budget
_RANGE_RE = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")


def _numbered(source: str, line_start: int, first: int, last: int) -> list[dict]:
    """`{line, code}` rows for absolute lines first..last (inclusive) that exist in `source`."""
    rows = source.splitlines()
    out = []
    for ln in range(max(first, line_start), last + 1):
        idx = ln - line_start
        if idx >= len(rows):
            break
        out.append({"line": ln, "code": rows[idx]})
    return out


def context_view(graph: Graph, node_id: str, lines: str | None = None) -> dict | None:
    """get_context's answer (agent-evidence design §2): a COMPACT package for one node instead of
    its full source -- location (file_path, line_start/line_end), signature, a short doc, a
    numbered `preview` of the first lines, its callers/callees WITH call sites, and lean 1-hop
    neighbours. `lines="a-b"` returns exactly those numbered source lines (absolute line
    numbers, capped at _MAX_RANGE_LINES) so an agent never needs to open the file for a range the
    graph holds. None if the node doesn't exist."""
    rng = None
    rng_requested_end = None  # the end the caller asked for, when the cap shortened it
    if lines is not None:
        m = _RANGE_RE.match(str(lines))
        if not m or int(m.group(1)) < 1 or int(m.group(2)) < int(m.group(1)):
            raise ValueError(f"lines must look like '120-160' (start-end, start <= end), got {lines!r}")
        first, requested_end = int(m.group(1)), int(m.group(2))
        rng = (first, min(requested_end, first + _MAX_RANGE_LINES - 1))
        if rng[1] < requested_end:
            rng_requested_end = requested_end

    rows = graph.ro_query(
        "MATCH (n:Entity {id: $id}) RETURN n", {"id": node_id}, timeout=DEFAULT_QUERY_TIMEOUT_MS
    ).result_set
    if not rows:
        return None
    node = rows[0][0]
    full = _visible_properties(node.properties)
    center = serialize_node_compact(node)
    doc = full.get("doc")
    if isinstance(doc, str) and doc.strip():
        center["properties"]["doc"] = doc.strip()[:_DOC_CHARS]
    _attach_file_paths(graph, [center])

    out: dict = {"center": center}
    source, line_start = full.get("source"), full.get("line_start")
    if isinstance(source, str) and source and isinstance(line_start, int):
        total = len(source.splitlines())
        out["source_lines_total"] = total
        if rng is not None:
            out["lines"] = _numbered(source, line_start, rng[0], rng[1])
            span_end = line_start + total - 1
            notes: list[str] = []
            # The two conditions are independent: a request can both reach outside the stored span
            # AND be capped at _MAX_RANGE_LINES. Report each on its own so a cap isn't hidden by the
            # span warning -- else the caller mistakes a partial answer for the whole thing (CodeRabbit).
            if rng[0] < line_start or rng[1] > span_end:
                notes.append(f"this node's source spans lines {line_start}-{span_end}; lines outside "
                             "it are not stored here -- locate/get_context the enclosing symbol")
            if rng_requested_end is not None and rng[1] < rng_requested_end:
                out["lines_truncated"] = True
                notes.append(f"ranges are capped at {_MAX_RANGE_LINES} lines: showing {rng[0]}-{rng[1]} "
                             f"of the requested {rng[0]}-{rng_requested_end}; ask for "
                             f"lines='{rng[1] + 1}-{rng_requested_end}' next")
            if notes:
                out["range_note"] = " | ".join(notes)
        else:
            out["preview"] = _numbered(source, line_start, line_start, line_start + _PREVIEW_LINES - 1)
            if total > _PREVIEW_LINES:
                out["preview_note"] = (f"first {_PREVIEW_LINES} of {total} lines; pass lines='a-b' "
                                       "for any other range")
    elif isinstance(source, str) and source:
        # Source without an absolute line origin (e.g. the fast C# ingestor): still show it, unnumbered.
        rows_ = source.splitlines()
        out["source_lines_total"] = len(rows_)
        out["preview"] = [{"code": r} for r in rows_[:_PREVIEW_LINES]]
        out["preview_note"] = "this node stores no line numbers; the preview is unnumbered"
        if rng is not None:
            out["lines"] = []
            out["range_note"] = "this node has no stored line numbers, so a line range can't be cut"
    elif rng is not None:
        out["lines"] = []
        out["range_note"] = "this node has no stored source with line numbers"

    calls_in = callers(graph, node_id, 1, _CONTEXT_CALLS) or {}
    calls_out = callees(graph, node_id, 1, _CONTEXT_CALLS) or {}
    out["callers"] = calls_in.get("edges", [])
    out["callees"] = calls_out.get("edges", [])

    # Non-call neighbours (parameters, the containing class/module, endpoints, tables...), one entry
    # per relationship and direction (a procedure that reads AND writes one table lists both).
    # CALLS/INVOKES are filtered in the query, before the limit, since callers/callees cover them.
    hood = _context_neighbors(graph, node_id, _CONTEXT_NEIGHBORS)
    out["neighbors"] = hood["neighbors"]
    out["truncated"] = bool(hood["truncated"]
                            or any(c.get("truncated") or c.get("edges_truncated") for c in (calls_in, calls_out)))
    return out


def _context_neighbors(graph: Graph, node_id: str, limit: int) -> dict:
    """Non-call 1-hop neighbours of `node_id` for get_context: `{neighbors, truncated}`, each entry
    `{id, label, name, rel, dir, properties}` -- one per relationship and direction, each direction
    bounded at `limit` AFTER CALLS/INVOKES are excluded. Within a direction each edge TYPE is capped
    at `_PER_TYPE_NEIGHBORS` first, so one hot relationship (a File's thousands of CHANGED commits)
    can't crowd every structural neighbour out of the window."""
    entries: list[dict] = []
    truncated = False
    for direction, pattern in (("out", "-[r]->"), ("in", "<-[r]-")):
        grouped = graph.ro_query(
            f"MATCH (n:Entity {{id: $id}}){pattern}(m) WHERE NOT type(r) IN ['CALLS', 'INVOKES'] "
            "WITH type(r) AS rel, collect(m) AS ms RETURN rel, ms[0..$cap], size(ms) ORDER BY rel",
            {"id": node_id, "cap": _PER_TYPE_NEIGHBORS},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        rows = []
        for rel_type, ms, total in grouped:
            if total > _PER_TYPE_NEIGHBORS:
                truncated = True
            rows.extend((rel_type, m) for m in ms)
        if len(rows) > limit:
            truncated = True
            rows = rows[:limit]
        for rel_type, m in rows:
            n = serialize_node(m)
            entries.append({
                "id": n["id"], "label": n["label"], "name": n["name"], "rel": rel_type, "dir": direction,
                "properties": {k: v for k, v in _lean_props(n["properties"]).items()
                               if k not in _COMPACT_DROP_KEYS and v not in ("", [], {}, None)},
            })
    return {"neighbors": entries, "truncated": truncated}


DEFAULT_CALL_DEPTH = 1


def _call_neighbors(graph: Graph, node_id: str, direction: str, max_depth: int, limit: int) -> dict | None:
    """Shared core for callers()/callees(): CALLS neighbours of `node_id` in one direction,
    up to `max_depth` hops (1 = direct)."""
    center = node_summary(graph, node_id)
    if center is None:
        return None
    if not 1 <= max_depth <= MAX_ALLOWED_DEPTH:
        raise ValueError(f"max_depth must be between 1 and {MAX_ALLOWED_DEPTH}, got {max_depth!r}")
    # callers = who reaches this (inward); callees = what this reaches (outward). CALLS is an
    # in-process call; INVOKES is the HTTP stitch's derived cross-service call (caller -> handler),
    # so "who calls X" spans the request/response seam across repos and languages, not just one repo.
    pattern = f"<-[:CALLS|INVOKES*1..{max_depth}]-" if direction == "callers" else f"-[:CALLS|INVOKES*1..{max_depth}]->"
    rows = graph.ro_query(
        f"MATCH (n:Entity {{id: $id}}){pattern}(m) RETURN DISTINCT m LIMIT $limit",
        {"id": node_id, "limit": limit + 1},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    truncated = len(rows) > limit
    # The connecting CALLS edges along the reachable paths, in the canonical directed shape (every
    # edge is caller -> callee via startNode/endNode, regardless of which way we traversed) so the
    # result shows the actual call chain, not just a flat set of reached nodes.
    edge_limit = limit * max_depth
    edge_rows = graph.ro_query(
        f"MATCH p=(n:Entity {{id: $id}}){pattern}(m) UNWIND relationships(p) AS r "
        "RETURN DISTINCT startNode(r).id, endNode(r).id, type(r), properties(r) LIMIT $elimit",
        {"id": node_id, "elimit": edge_limit + 1},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    edges = _add_call_evidence(graph, [serialize_edge_lean(f, t, ty, p) for f, t, ty, p in edge_rows[:edge_limit]])
    return {
        "center": center,
        "direction": direction,
        "max_depth": max_depth,
        "nodes": _attach_file_paths(graph, [serialize_node_min(row[0]) for row in rows[:limit]]),
        "edges": edges,
        "edges_truncated": len(edge_rows) > edge_limit,
        "truncated": truncated,
    }


def callers(graph: Graph, node_id: str, max_depth: int = DEFAULT_CALL_DEPTH, limit: int = DEFAULT_TRAVERSAL_LIMIT) -> dict | None:
    """Every function/method that CALLS `node_id` (inward), within `max_depth` hops (1 =
    direct callers). None if the node doesn't exist."""
    return _call_neighbors(graph, node_id, "callers", max_depth, limit)


def callees(graph: Graph, node_id: str, max_depth: int = DEFAULT_CALL_DEPTH, limit: int = DEFAULT_TRAVERSAL_LIMIT) -> dict | None:
    """Every function/method that `node_id` CALLS (outward), within `max_depth` hops (1 =
    direct callees). None if the node doesn't exist."""
    return _call_neighbors(graph, node_id, "callees", max_depth, limit)


DEFAULT_PATH_DEPTH = 6


# Frontier ids sent per one-hop expansion query in the undirected path search.
_PATH_EXPAND_BATCH = 500
_PATH_EXPAND_PAGE = 5000  # rows per expansion reply: well under FalkorDB's default RESULTSET_SIZE (10,000)
_PATH_SEARCH_ATTEMPTS = 3  # searches to try when a concurrent sync removes the found route
# Budget for one whole undirected search (every query and retry, not each one): undirected
# search crosses hubs (a Project's HAS_* edges, shared extern:// placeholders), so a search with
# no path within the depth can reach most of a big graph in 3-4 levels.
_PATH_SEARCH_BUDGET_S = DEFAULT_QUERY_TIMEOUT_MS / 1000
_PATH_MAX_VISITED = 200_000  # node ids held in memory across both sides of the search


class _PathSearchStopped(Exception):
    """The undirected search hit its time or visited-node budget before it could finish."""


def _search_query(graph: Graph, cypher: str, params: dict, deadline: float) -> list:
    """One query of the undirected search, given only the time left of the search's budget (a
    query started near the deadline gets no fresh full timeout). Running out of that time, before
    or during the query, stops the search instead of raising a database error."""
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    if remaining_ms <= 0:
        raise _PathSearchStopped
    try:
        return graph.ro_query(cypher, params, timeout=remaining_ms).result_set
    except ResponseError as exc:
        if "timed out" in str(exc).lower():
            raise _PathSearchStopped from exc
        raise


def _undirected_shortest_path(
    graph: Graph, from_id: str, to_id: str, max_depth: int, inner: str
) -> tuple[list[Node], list[dict]] | None:
    """Shortest undirected path from `from_id` to `to_id` within `max_depth` hops, as
    (ordered nodes, edges in their real stored direction), or None if there is none.

    Why not Cypher: FalkorDB has no undirected `shortestPath()`, and the obvious stand-in --
    `MATCH p = (a {id: $from})-[*d..d]-(b {id: $to}) RETURN p LIMIT 1` per depth d --
    segfaults FalkorDB 4.22 (#891). So this is a bidirectional BFS in Python: each step
    expands the smaller frontier by one hop with plain one-hop queries (`inner` keeps the
    edge-type filter), recording each newly reached node's parent. A full level is expanded
    before checking for a meet, so the first meet is a shortest path.

    Bounded, complete replies: the frontier is sent in batches of `_PATH_EXPAND_BATCH` ids, each
    query aggregates to ONE row per distinct neighbour (`RETURN m.id, min(n.id)`), and that reply
    is paged (`_PATH_EXPAND_PAGE` rows, ordered by id) below FalkorDB's result-set cap, which
    truncates silently -- so every level is expanded completely. Only ids travel during the
    search; one final query fetches the path's nodes and edges. If a concurrent sync removes an
    edge of the route between the search and that fetch, the search runs again (on the graph as
    it now is), so a route that stays in the graph is never reported missing.

    Bounded work: the whole search (every query, level and retry, the final fetch too) has one
    deadline, `_PATH_SEARCH_BUDGET_S`, each query gets only the time left of it, and the search
    holds at most `_PATH_MAX_VISITED` node ids. Past either limit, or when every retry lost its
    route to a concurrent sync, it raises `_PathSearchStopped`: the caller then says the search
    stopped rather than claim there is no path."""
    deadline = time.monotonic() + _PATH_SEARCH_BUDGET_S
    if from_id == to_id:
        return _self_loop(graph, from_id, inner, deadline)
    for _ in range(_PATH_SEARCH_ATTEMPTS):
        ids = _bfs_route(graph, from_id, to_id, max_depth, inner, deadline)
        if ids is None:
            return None
        found = _fetch_route(graph, ids, inner, deadline)
        if found is not None:
            return found
    raise _PathSearchStopped  # the graph kept changing under every attempt: not "no path"


def _self_loop(
    graph: Graph, node_id: str, inner: str, deadline: float
) -> tuple[list[Node], list[dict]] | None:
    """The one-hop path from a node to itself: a self-relationship that passes the type filter."""
    rows = _search_query(
        graph,
        f"MATCH (a:Entity {{id: $id}})-[r{inner}]->(a) "
        "RETURN a, startNode(r).id, endNode(r).id, type(r), properties(r) LIMIT 1",
        {"id": node_id},
        deadline,
    )
    if not rows:
        return None
    node, src, dst, rel_type, props = rows[0]
    return [node, node], [{"from": src, "to": dst, "type": rel_type,
                           "properties": _visible_properties(dict(props or {}))}]


def _check_budget(deadline: float, visited: int) -> None:
    if time.monotonic() >= deadline or visited > _PATH_MAX_VISITED:
        raise _PathSearchStopped


def _expand(graph: Graph, ids: list[str], inner: str, deadline: float) -> Iterator[tuple[str, str]]:
    """(neighbour id, the lowest frontier id it was reached from) for every distinct neighbour of
    `ids`, paged so no reply reaches FalkorDB's (silently truncating) result-set cap. Keyset paging
    (`mid > $after`, not SKIP): a neighbour added or removed by a concurrent sync between pages
    can't shift the offset and make a page skip a neighbour that is still there."""
    after = ""
    while True:
        rows = _search_query(
            graph,
            f"UNWIND $ids AS fid MATCH (n:Entity {{id: fid}})-[{inner}]-(m:Entity) WHERE m.id > $after "
            "WITH m.id AS mid, min(n.id) AS nid RETURN mid, nid ORDER BY mid LIMIT $page",
            {"ids": ids, "after": after, "page": _PATH_EXPAND_PAGE},
            deadline,
        )
        yield from rows
        if len(rows) < _PATH_EXPAND_PAGE:
            return
        after = rows[-1][0]


def _bfs_route(
    graph: Graph, from_id: str, to_id: str, max_depth: int, inner: str, deadline: float
) -> list[str] | None:
    """The ids along a shortest undirected route (from_id ... to_id), or None."""
    # node id -> (parent id, depth from that side's root)
    sides: list[dict[str, tuple[str | None, int]]] = [{from_id: (None, 0)}, {to_id: (None, 0)}]
    frontiers = [[from_id], [to_id]]
    depths = [0, 0]
    meet = None
    while meet is None and frontiers[0] and frontiers[1] and depths[0] + depths[1] < max_depth:
        side = 0 if len(frontiers[0]) <= len(frontiers[1]) else 1
        seen, other = sides[side], sides[1 - side]
        depths[side] += 1
        frontier = frontiers[side]
        next_frontier: list[str] = []
        best = None
        for i in range(0, len(frontier), _PATH_EXPAND_BATCH):
            for mid, nid in _expand(graph, frontier[i:i + _PATH_EXPAND_BATCH], inner, deadline):
                if mid is None or mid in seen:
                    continue
                seen[mid] = (nid, depths[side])
                _check_budget(deadline, len(sides[0]) + len(sides[1]))
                next_frontier.append(mid)
                if mid in other and (best is None or other[mid][1] < other[best][1]):
                    best = mid
        frontiers[side] = next_frontier
        meet = best
    if meet is None:
        return None

    # Stitch the two half-paths together at `meet`: from_id ... meet ... to_id.
    ids = [meet]
    cur = meet
    while (parent := sides[0][cur][0]) is not None:
        ids.insert(0, parent)
        cur = parent
    cur = meet
    while (parent := sides[1][cur][0]) is not None:
        ids.append(parent)
        cur = parent
    return ids


def _fetch_route(
    graph: Graph, ids: list[str], inner: str, deadline: float
) -> tuple[list[Node], list[dict]] | None:
    """The nodes and one edge per hop of a found route (any of the parallel edges between the
    pair that passes the type filter); None if a hop no longer exists."""
    rows = _search_query(
        graph,
        "UNWIND range(0, size($ids) - 2) AS i "
        f"MATCH (x:Entity {{id: $ids[i]}})-[r{inner}]-(y:Entity {{id: $ids[i + 1]}}) "
        "WITH i, x, y, collect(r)[0] AS r "
        "RETURN i, x, y, startNode(r).id, endNode(r).id, type(r), properties(r) ORDER BY i",
        {"ids": ids},
        deadline,
    )
    if len(rows) != len(ids) - 1:  # graph changed under us between the search and the fetch
        return None
    nodes = [row[1] for row in rows] + [rows[-1][2]]
    edges = [
        {"from": src, "to": dst, "type": rel_type, "properties": _visible_properties(dict(props or {}))}
        for _, _, _, src, dst, rel_type, props in rows
    ]
    return nodes, edges


def shortest_path(
    graph: Graph,
    from_id: str,
    to_id: str,
    max_depth: int = DEFAULT_PATH_DEPTH,
    directed: bool = True,
    edge_types: Sequence[str] | None = None,
) -> dict | None:
    """The shortest path between two nodes (<= `max_depth` hops) -- "how are these
    two entities connected?". The single path primitive behind the viewer's Path
    finder and the MCP `find_path` tool.

    `edge_types` scopes which relationships may be traversed: None (default) means
    *any* type; a list restricts it -- e.g. ``["CALLS"]`` gives a pure call chain.
    `directed` follows
    edge direction (from_id -> ... -> to_id); when False, edges are traversed
    either way, so a connection is found regardless of which way its arrows point.

    Returns both the ordered node list AND the connecting edges (each with its
    real src->dest direction and type) so the viewer can highlight the whole path
    with its relationship labels. `found` is False when no path exists within the
    depth bound; None if either endpoint doesn't exist. `stopped_at_limit` is True when an
    undirected search ran out of its overall time or visited-node budget first: then
    `found` False means "not found before the limit", not "no path".

    Deliberately avoids the `... RETURN p ORDER BY length(p) LIMIT 1` idiom:
    `ORDER BY length(p)` forces FalkorDB to materialise *every* path up to
    `max_depth` before it can pick the shortest, which blows up (and times out)
    on a dense hub. Two short-circuiting strategies instead:
      - directed: FalkorDB's native `shortestPath()` -- a BFS that stops at the
        first (shortest) path. It is only valid in a WITH/RETURN clause, not MATCH.
      - undirected: FalkorDB has no undirected `shortestPath()`, and an undirected
        variable-length MATCH between two bound endpoints crashes FalkorDB 4.22
        (#891), so run a bidirectional BFS here with one-hop queries -- see
        `_undirected_shortest_path`."""
    if not 1 <= max_depth <= MAX_ALLOWED_DEPTH:
        raise ValueError(f"max_depth must be between 1 and {MAX_ALLOWED_DEPTH}, got {max_depth!r}")
    start = node_summary(graph, from_id)
    end = node_summary(graph, to_id)
    if start is None or end is None:
        return None

    type_pattern = _validated_rel_type_pattern(edge_types) if edge_types else ""
    inner = f":{type_pattern}" if type_pattern else ""  # "" or ":CALLS|WRITES"
    echo_types = list(edge_types) if edge_types else None

    found: tuple[list[Node], list[dict]] | None = None
    stopped = False
    if directed:
        rows = graph.ro_query(
            f"MATCH (a:Entity {{id: $from}}), (b:Entity {{id: $to}}) "
            f"WITH shortestPath((a)-[{inner}*1..{max_depth}]->(b)) AS p RETURN p",
            {"from": from_id, "to": to_id},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        if rows and Path is not None and isinstance(rows[0][0], Path):
            path = rows[0][0]
            # A relationship carries only its endpoints' *internal* ids; map them back to
            # the real string ids via the path's own nodes.
            internal_to_real = {n.id: n.properties.get("id") for n in path.nodes()}
            found = path.nodes(), [
                {
                    "from": internal_to_real.get(e.src_node),
                    "to": internal_to_real.get(e.dest_node),
                    "type": e.relation,
                    "properties": _visible_properties(dict(e.properties)),
                }
                for e in path.edges()
            ]
    else:
        try:
            found = _undirected_shortest_path(graph, from_id, to_id, max_depth, inner)
        except _PathSearchStopped:
            stopped = True

    if found is None:
        result = {
            "from": start, "to": end, "directed": directed, "edge_types": echo_types,
            "found": False, "stopped_at_limit": stopped, "hops": 0, "nodes": [], "edges": [],
        }
        if edge_types and (hint := _absent_types_hint(graph, edge_types)):
            result["hint"] = hint
        return result

    nodes, edges = found
    # NB: serialize_node_LEAN (not _min) here -- shortest_path also backs the viewer's /path endpoint,
    # whose nodes replace cached data the inspector reads from node.properties; min would strip the
    # id/qualified_name/signature the viewer shows. Paths are short, so the token cost is negligible.
    path_nodes = _attach_file_paths(graph, [serialize_node_lean(n) for n in nodes])
    return {
        "from": start,
        "to": end,
        "directed": directed,
        "edge_types": echo_types,
        "found": True,
        "stopped_at_limit": False,
        "hops": len(path_nodes) - 1,
        "nodes": path_nodes,
        "edges": edges,
    }


def _meta_stats(graph: Graph) -> dict | None:
    """FalkorDB's native `CALL db.meta.stats()` -- label + edge-type counts (and totals)
    maintained by the engine, so no full scan. Returns None if the procedure is unsupported,
    so callers fall back to MATCH-based counts."""
    try:
        rows = graph.ro_query("CALL db.meta.stats()", timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:
        return None
    if not rows:
        return None
    cells = rows[0]

    def _as_dict(cell) -> dict:
        try:
            return dict(cell)
        except Exception:
            return {}

    return {
        "label_counts": _as_dict(cells[0]) if len(cells) > 0 else {},
        "edge_counts": _as_dict(cells[1]) if len(cells) > 1 else {},
        "num_edges": cells[2] if len(cells) > 2 else None,
        "num_nodes": cells[3] if len(cells) > 3 else None,
    }


def graph_schema(graph: Graph) -> dict:
    """The graph's meta-model, so an agent understands its STRUCTURE (not just counts):
    node labels, edge types, the actual `(FromLabel)-[TYPE]->(ToLabel)` patterns present
    (the schema graph), and the property keys each node label carries. This is what lets an
    agent write a correct `run_cypher` query, or know which traversal answers a question."""
    stats = _meta_stats(graph)
    if stats is not None:
        label_counts = [(label, count) for label, count in stats["label_counts"].items() if count]
        edge_rows = [(rel, count) for rel, count in sorted(stats["edge_counts"].items(), key=lambda kv: -kv[1]) if count]
    else:
        try:
            label_counts = _label_counts(graph)
        except Exception:
            return {"node_labels": [], "edge_types": [], "relationship_patterns": [], "properties_by_label": {}}
        edge_rows = graph.ro_query(
            "MATCH ()-[r]->() RETURN type(r), count(r) ORDER BY count(r) DESC",
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set

    # The schema graph: which labels are connected by which edge type, and how often. This
    # is the single most useful thing for reasoning about a code graph's shape.
    pattern_rows = graph.ro_query(
        f"MATCH (a)-[r]->(b) RETURN {semantic_label('a')}, type(r), {semantic_label('b')}, "
        "count(*) AS c ORDER BY c DESC LIMIT 200",
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set

    # Property keys per label -- sampled from one node each (drop internal `_`-prefixed keys).
    properties_by_label: dict[str, list[str]] = {}
    for label, _count in label_counts:
        if not label or not _SAFE_REL_TYPE.match(label):
            continue
        rows = graph.ro_query(
            f"MATCH (n:{label}) RETURN keys(n) LIMIT 1", timeout=DEFAULT_QUERY_TIMEOUT_MS
        ).result_set
        keys = rows[0][0] if rows and rows[0][0] else []
        properties_by_label[label] = sorted(k for k in keys if not _is_internal_key(k))

    return {
        "node_labels": [{"label": label, "count": count} for label, count in label_counts],
        "edge_types": [{"type": row[0], "count": row[1]} for row in edge_rows],
        "relationship_patterns": [
            {"from": frm, "type": rel, "to": to, "count": cnt} for frm, rel, to, cnt in pattern_rows
        ],
        "properties_by_label": properties_by_label,
    }


def graph_status(graph: Graph) -> dict:
    """Whether this graph holds anything yet, its label counts, and which git-tracked
    projects (repos) are in it -- what an agent checks before deciding to index vs query."""
    stats = _meta_stats(graph)
    if stats is not None:
        counts = [(label, count) for label, count in stats["label_counts"].items() if count]
        total = stats["num_nodes"] if stats["num_nodes"] is not None else sum(c for _l, c in counts)
    else:
        try:
            counts = _label_counts(graph)
        except Exception:  # a never-written graph key -- RO_QUERY rejects it ("empty key")
            return {"has_data": False, "node_count": 0, "labels": [], "projects": []}
        total = sum(count for _label, count in counts)
    return {
        "has_data": total > 0,
        "node_count": total,
        "labels": [{"label": label, "count": count} for label, count in counts],
        "projects": git_tracked_projects(graph) if total else [],
    }


def graphs_overview(client: FalkorDB, current: str | None = None) -> dict:
    """The landscape across the WHOLE FalkorDB instance: every code graph, the repositories it
    represents, and its size. This is what an agent reads before indexing another repository --
    to see which graphs already exist and what each one holds, so it can decide whether the new
    repo extends an existing graph or belongs in a dedicated one.

    `current` marks (and is echoed back for) the graph the caller is bound to. Node counts come
    from the engine's maintained stats (no full scan); a graph whose key was never written is
    skipped. Returns `{current, graphs: [{name, current, node_count, repositories}]}`."""
    graphs: list[dict] = []
    for name in sorted(client.list_graphs()):
        graph = client.select_graph(name)
        stats = _meta_stats(graph)
        if stats is not None:
            node_count = stats["num_nodes"]
            if node_count is None:
                node_count = sum(stats["label_counts"].values())
        else:
            try:
                node_count = sum(count for _label, count in _label_counts(graph))
            except Exception:  # a never-written graph key -- RO_QUERY rejects it ("empty key")
                continue
        graphs.append(
            {
                "name": name,
                "current": name == current,
                "node_count": node_count,
                "repositories": repositories(graph),
            }
        )
    return {"current": current, "graphs": graphs}


def detect_communities(graph: Graph, ids: Sequence[str] | None = None) -> dict:
    """Community detection over the WHOLE graph via FalkorDB's label-propagation
    procedure (`algo.labelPropagation`, read-only -- it YIELDs node -> communityId,
    it does NOT write). LPA here is deterministic, so re-runs give identical
    community ids (colours stay stable as the viewer expands). The algorithm
    always runs over the entire graph; `ids`, when given, scopes only the
    RETURNED map to the caller's on-canvas nodes, so a large graph doesn't ship
    250k assignments just to colour a few hundred visible ones. Returns
    {communities: {node_id: community_id}, community_count}."""
    if ids:
        rows = graph.ro_query(
            "CALL algo.labelPropagation(NULL) YIELD node, communityId "
            "WITH node, communityId WHERE node.id IN $ids "
            "RETURN node.id AS id, communityId",
            {"ids": list(ids)},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
    else:
        rows = graph.ro_query(
            "CALL algo.labelPropagation(NULL) YIELD node, communityId RETURN node.id AS id, communityId",
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
    communities = {row[0]: row[1] for row in rows if row[0] is not None}
    return {"communities": communities, "community_count": len(set(communities.values()))}




# -- compact-answer support (core/compact.py) ---------------------------------------------
#
# The traversal functions above return full node records for the JSON view. The helpers below
# return what a one-line-per-node answer needs instead: each reached node with the hop it was
# first reached at, the resolution of the edge that reached it, and the file it lives in.

# Labels a call-oriented question is about. A name that matches one of these AND a Parameter /
# Attribute / Module of the same name resolves to the callable.
CALLABLE_LABELS = ("Function", "Method", "Procedure", "Constructor", "Trigger", "Theorem")  # Theorem: Lean
# Labels never offered as a symbol match: a parameter called `label` is not what "who calls label"
# means, and a docs placeholder (`CodeRef`) is a name no code defines.
_UNRESOLVABLE_LABELS = ("Parameter", "CodeRef")
# The same exclusion as a Cypher predicate, so a name tier drops these labels BEFORE `LIMIT` rather
# than after -- else 50 Parameters named `config` can starve the row budget and hide a `config`
# Function beyond it (#889 review). `first_semantic_label(n.labels) == "Parameter"` iff `n:Parameter`.
_LABEL_EXCLUSION = " AND ".join(f"NOT n:{lbl}" for lbl in _UNRESOLVABLE_LABELS)
# The docs layer's nodes, named after a file or a heading (ingestors/docs/schema.py). A heading is often a
# symbol's own name ("### Ledger.post"), so every name lookup takes code first.
DOC_LABELS = ("Document", "Section")
_FILE_PROPS = ("file_path", "path", "file", "source_file")
_LINE_PROPS = ("line_start", "start_line", "line", "lineno")


def node_file(props: dict) -> str | None:
    for k in _FILE_PROPS:
        v = props.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def node_line(props: dict) -> int | None:
    for k in _LINE_PROPS:
        v = props.get(k)
        if isinstance(v, int):
            return v
    return None


def is_external(props: dict) -> bool:
    """An ADR-0004 placeholder for a symbol defined outside the graph (stdlib, third party, or a
    not-yet-ingested repo)."""
    node_id = props.get("id") or ""
    return node_id.startswith("extern://") or props.get("resolved") is False


_LOCATE_LABEL_RANK = {label: 0 for label in (*CALLABLE_LABELS, "Class", "Interface", "APIEndpoint", "Table")}


_NAME_SEPARATOR = re.compile(r"[.:#]")


def owned_name(q: str) -> str | None:
    """The bare name a `locate` query with an owner in front ends in (`commit` for `Store::commit`,
    `save` for `Store.save`), or None when `q` is a bare name."""
    owner, sep, bare = _NAME_SEPARATOR.sub("\n", q).rpartition("\n")
    return bare if sep and owner.strip("\n") and bare else None


def loose_name(name: str) -> str:
    """The form locate_matches' second try compares: lower case, with `_` and `-` left out, so
    `search_and_geocode_tool`, `search-and-geocode-tool` and `SearchAndGeocodeTool` all read
    `searchandgeocodetool`. `.`, `::` and `#` stay: they qualify a name."""
    return name.lower().replace("_", "").replace("-", "")


def _holds_as_typed(low: str, name: str, qualified: str) -> bool:
    """name_search's match as typed, on lower-cased values: the name holds `low`, or, for a `low` with
    an owner in front, the name holds its last part and the qualified name holds `low`. A qualified
    name that holds a bare `low` (the module `search_and_geocode` of a class `SearchAndGeocode`) is no
    match as typed."""
    bare = owned_name(low)
    return low in name or bool(bare and bare in name and low in qualified)


def name_match(q: str, props: dict) -> int:
    """How a `locate` match answers `q`, ignoring case: 0 its name (or the end of its qualified name,
    when `q` has an owner in front), 1 a name starting with `q`, 2 one holding it. A match that holds
    `q` only in loose_name form (locate_matches' second try) is compared in that form, so
    `SearchAndGeocodeTool` is the same name as `search_and_geocode_tool`."""
    name, low = str(props.get("name") or "").lower(), q.lower()
    qualified = str(props.get("qualified_name") or "").lower()
    bare = owned_name(low)  # read before loose_name, which can leave an owner of only `_` (`_.save`) empty
    if not _holds_as_typed(low, name, qualified):
        name, qualified, low = loose_name(name), loose_name(qualified), loose_name(low)
        bare = loose_name(bare) if bare else None
    if name == low or (bare and (qualified == low or qualified.endswith(("." + low, ":" + low)))):
        return 0
    return 1 if name.startswith(low) or (bare and name.startswith(bare)) else 2


def locate_rank(q: str, props: dict, label: str | None, path: str | None) -> tuple:
    """`locate`'s order, shared by its text and JSON answers: code before documents and sections, real
    definitions before external placeholders and Parameter/Attribute nodes, then an exact name, a prefix,
    a substring (name_match); then callables/types before modules before the rest; then by file and line."""
    return (label in DOC_LABELS, is_external(props), label in ("Parameter", "Attribute"),
            name_match(q, props),
            _LOCATE_LABEL_RANK.get(label, 1 if label in ("Module", "Package") else 2),
            path or "~", node_line(props) or 0)


_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|testing|e2e|spec|specs)(/|$)"
    r"|(^|/)test_[^/]*$|(^|/)[^/]*_tests?\.[A-Za-z0-9]+$"
    r"|\.(test|spec)\.[A-Za-z0-9]+$|(^|/)conftest\.py$"
    r"|(^|/)[A-Za-z0-9_]*Tests?\.(cs|java|kt|swift|scala)$"
)
_TEST_QNAME = re.compile(r"(^|[./:])(tests?|__tests__|conftest)([./:]|$)")


def is_test(path: str | None, qualified_name: str | None, test_role: str | None = None) -> bool:
    """A symbol in test code: by the `test_role` its ingestor read from the code (a test, or code compiled
    only for tests), else by its file path, else (no file known) by its qualified name."""
    if test_role:
        return True
    if path:
        return bool(_TEST_PATH.search(path.replace("\\", "/")))
    return bool(qualified_name and _TEST_QNAME.search(qualified_name))


def node_files(graph: Graph, props: Sequence[dict]) -> list[str | None]:
    """Each node's source file, in order: its own file property, else its nearest container's (one
    batched file_paths read for every node lacking one); None for an external placeholder or a node
    nothing places. What the compact answers show and what is_test classifies on."""
    files = [node_file(p) for p in props]
    missing = [str(p.get("id")) for p, f in zip(props, files) if f is None and not is_external(p)]
    if not missing:
        return files
    inherited = file_paths(graph, missing)
    return [f or inherited.get(str(p.get("id"))) for p, f in zip(props, files)]


def _containment_types(graph: Graph) -> str | None:
    """The `HAS_*`/`CONTAINS`/`DEFINES` edge types present, as a Cypher type pattern -- how a
    nested symbol (a Python method, a callable's Parameter) reaches the node that carries its file
    path (the Module)."""
    try:
        rows = graph.ro_query("CALL db.relationshipTypes()", timeout=DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:
        return None
    types = [
        r[0] for r in rows
        if isinstance(r[0], str) and _SAFE_REL_TYPE.match(r[0])
        and (r[0].startswith("HAS_") or r[0] in ("CONTAINS", "DEFINES", "DECLARES"))
        and r[0] != "HAS_ATTRIBUTE"
    ]
    return "|".join(types) or None


def file_paths(graph: Graph, ids: Sequence[str]) -> dict[str, str]:
    """The source file of each node id, for nodes that don't carry one themselves: the nearest
    container (up to 4 containment hops) with a file property."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    types = _containment_types(graph)
    if not types:
        return {}
    rows = graph.ro_query(
        f"UNWIND $ids AS nid MATCH p = (c)-[:{types}*1..4]->(n:Entity {{id: nid}}) "
        "WHERE c.file_path IS NOT NULL OR c.path IS NOT NULL "
        "RETURN nid, coalesce(c.file_path, c.path), length(p)",
        {"ids": ids},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    # The nearest container wins: a Java or Rust method is DEFINED by its own file one hop away, but
    # every other file of its package or module DEFINES that package too, a few hops further up.
    # Rows come back in no particular order; ties break on the path so the answer is stable.
    best: dict[str, tuple[int, str]] = {}
    for nid, path, hops in rows:
        if nid not in best or (hops, path) < best[nid]:
            best[nid] = (hops, path)
    return {nid: path for nid, (_, path) in best.items()}


SYMBOL_LOOKUP_LIMIT = 50  # rows find_symbol returns per name: a full reply may be truncated


def lookup_truncated(total: int) -> bool:
    """True when a symbol lookup returned its full row cap. A full reply is indistinguishable from
    a truncated one, so another same-named symbol may be past the cut: no single surviving row can
    be taken as the only candidate."""
    return total >= SYMBOL_LOOKUP_LIMIT


def _symbol_rows(graph: Graph, where: str, params: dict, limit: int = SYMBOL_LOOKUP_LIMIT,
                 label: str = "Entity", order: str = "") -> list[Node]:
    return [
        row[0]
        for row in graph.ro_query(
            f"MATCH (n:{label}) WHERE {where} RETURN n {order} LIMIT $limit",
            {**params, "limit": limit},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
    ]


def find_symbol(graph: Graph, ref: str, limit: int = SYMBOL_LOOKUP_LIMIT) -> list[Node]:
    """Nodes a caller-supplied reference names, best tier first: an exact `id`, else an exact
    `qualified_name`, else an exact `name`, else a qualified name ending in `.ref`/`:ref`/`::ref`
    (so "GraphRAG.completion" finds `graphrag_sdk.api.main.GraphRAG.completion`), else a
    case-insensitive name. Returns the first non-empty tier (callers rank within it). A document or a
    section answers only a name nothing else has in any tier ("### Ledger.post" never hides the method):
    by its qualified name (`docs/setup.md#install`), else its name, else its name in another case."""
    ref = (ref or "").strip().strip("`")
    if not ref:
        return []
    # The exact id first, as given: some ids end in "()" themselves (a Go function's is
    # `go://<project>/<pkg>/go.func.Handler()`), so the trailing "()" is only dropped after it.
    by_id = _symbol_rows(graph, "n.id = $ref", {"ref": ref}, 1)
    if by_id:
        return by_id
    if ref.endswith("()"):
        ref = ref[:-2]
        if not ref:
            return []
    tiers = [
        ("n.qualified_name = $ref", {"ref": ref}),
        ("n.name = $ref", {"ref": ref}),
        ("n.qualified_name ENDS WITH $dot OR n.qualified_name ENDS WITH $colon",
         {"dot": "." + ref, "colon": ":" + ref}),
        ("toLower(n.name) = toLower($ref)", {"ref": ref}),
    ]
    exclusion = " AND ".join([_LABEL_EXCLUSION, *(f"NOT n:{label}" for label in DOC_LABELS)])
    for where, params in tiers:
        rows = _symbol_rows(graph, f"({where}) AND {exclusion}", params, limit)
        if rows:
            return rows
    docs = [n for label in DOC_LABELS for n in _symbol_rows(
        graph, "n.qualified_name = $ref OR toLower(n.name) = toLower($ref)", {"ref": ref}, limit, label,
        order="ORDER BY CASE WHEN n.qualified_name = $ref THEN 0 WHEN n.name = $ref THEN 1 ELSE 2 END")]
    return ([n for n in docs if n.properties.get("qualified_name") == ref]
            or [n for n in docs if n.properties.get("name") == ref] or docs)[:limit]


def symbols_named(graph: Graph, refs: Sequence[tuple[str, str]]) -> dict[str, set[str]]:
    """For each (bare name, reference ending in it), the ids find_symbol's qualified-name and name tiers
    find for the reference, external placeholders left out as resolve_hits does -- unless the lookup
    would be cut at its row cap, which no narrowing makes unique (lookup_truncated). None for a reference
    that doesn't end in the name (a Go root package `main`, qualified `demo`): `qualified_name` has no
    index to find the others by. Nor a document or a section: find_symbol takes code of that name, in any
    case, before it."""
    names = sorted({name for name, _ref in refs if name})
    # `name` is indexed per kind, not on the shared label: a seek per kind instead of one full scan
    kinds = [k for k in node_kinds(graph) if k not in (*_UNRESOLVABLE_LABELS, *DOC_LABELS)] if names else []
    rows = graph.ro_query(
        " UNION ALL ".join(
            f"MATCH (n:`{kind}`) WHERE n.name IN $names "
            "RETURN n.name AS name, n.id AS id, coalesce(n.qualified_name, '') AS qualified, n.resolved AS resolved"
            for kind in kinds),
        {"names": names}, timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set if kinds else []
    named: dict[str, dict[str, str]] = {}
    external: set[str] = set()
    for name, node_id, qualified, resolved in rows:
        named.setdefault(name, {})[node_id] = qualified
        if is_external({"id": node_id, "resolved": resolved}):
            external.add(node_id)
    found: dict[str, set[str]] = {}
    for name, ref in refs:
        same = named.get(name, {})
        ids = ({i for i, q in same.items() if q == ref} or (set(same) if ref == name else set())
               or {i for i, q in same.items() if q.endswith(("." + ref, ":" + ref))})
        if not ref.endswith(name):
            ids = set()
        found[ref] = ids if lookup_truncated(len(ids)) else (ids - external) or ids
    return found


def walk_levels(
    graph: Graph,
    node_id: str,
    direction: str,
    max_depth: int,
    edge_types: Sequence[str] = DEFAULT_CLOSURE_CALL_EDGE_TYPES,
    limit: int = DEFAULT_TRAVERSAL_LIMIT,
) -> dict:
    """Breadth-first walk from `node_id` over `edge_types`, one hop per query, so each reached
    node comes back with the hop it was FIRST reached at and the edges that reached it.
    `direction` "upstream" follows edges inward (callers), "downstream" outward (callees).

    Returns {"hits": [{node, depth, resolutions, edge_types}], "edges": [{from, to, type, props}],
    "truncated"}; every edge is in its real direction (caller -> callee). `limit` caps the
    number of distinct nodes reached."""
    if direction not in ("upstream", "downstream"):
        raise ValueError(f"direction must be 'upstream' or 'downstream', got {direction!r}")
    if not 1 <= max_depth <= MAX_ALLOWED_DEPTH:
        raise ValueError(f"max_depth must be between 1 and {MAX_ALLOWED_DEPTH}, got {max_depth!r}")
    types = _validated_rel_type_pattern(edge_types)
    pattern = f"<-[r:{types}]-" if direction == "upstream" else f"-[r:{types}]->"
    seen = {node_id}
    hits: dict[str, dict] = {}
    edges: list[dict] = []
    edge_seen: set[tuple] = set()
    frontier = [node_id]
    truncated = False
    row_cap = max(limit * 20, 2000)
    for depth in range(1, max_depth + 1):
        if not frontier:
            break
        rows = graph.ro_query(
            f"UNWIND $ids AS fid MATCH (n:Entity {{id: fid}}){pattern}(m) "
            "RETURN n.id, m, type(r), properties(r) LIMIT $cap",
            {"ids": frontier, "cap": row_cap + 1},
            timeout=DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        if len(rows) > row_cap:
            truncated = True
            rows = rows[:row_cap]
        next_frontier: list[str] = []
        for nid, m, rel_type, rel_props in rows:
            mid = m.properties.get("id")
            if mid is None:
                continue
            props = _visible_properties(dict(rel_props or {}))
            frm, to = (mid, nid) if direction == "upstream" else (nid, mid)
            if (frm, to, rel_type) not in edge_seen:
                edge_seen.add((frm, to, rel_type))
                edges.append({"from": frm, "to": to, "type": rel_type, "properties": props})
            hit = hits.get(mid)
            if hit is not None:
                if hit["depth"] == depth:  # another edge reaching it at the same hop
                    hit["resolutions"].add(props.get("resolution"))
                    hit["edge_types"].add(rel_type)
                continue
            if mid in seen:
                continue
            if len(hits) >= limit:
                truncated = True
                continue
            seen.add(mid)
            hits[mid] = {"node": m, "depth": depth, "resolutions": {props.get("resolution")},
                         "edge_types": {rel_type}}
            next_frontier.append(mid)
        frontier = next_frontier
    return {"hits": list(hits.values()), "edges": edges, "truncated": truncated}


def exposed_endpoints(graph: Graph, ids: Sequence[str]) -> list[tuple[str, Node]]:
    """(handler id, APIEndpoint node) for every handler among `ids` that EXPOSES an endpoint."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return []
    rows = graph.ro_query(
        "UNWIND $ids AS hid MATCH (h:Entity {id: hid})-[:EXPOSES_ENDPOINT]->(e) RETURN hid, e",
        {"ids": ids},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return [(hid, e) for hid, e in rows]


def get_node(graph: Graph, node_id: str) -> Node | None:
    rows = graph.ro_query(
        "MATCH (n:Entity {id: $id}) RETURN n", {"id": node_id}, timeout=DEFAULT_QUERY_TIMEOUT_MS
    ).result_set
    return rows[0][0] if rows else None


# loose_name's `_` and `-` removal in Cypher, around an expression already lower-cased by toLower
_LOOSE_NAME = "replace(replace({}, '_', ''), '-', '')"


def name_search(
    graph: Graph, q: str, label: str | None = None, limit: int = 200, after: tuple | None = None,
    *, loose: bool = False, placeholders: bool = True,
) -> list[tuple[Node, tuple]]:
    """search_nodes' substring match for compact ranking: (node, key) rows, code before documents and
    sections (a page of headings must not use up the read), exact names first, then by id; `key` is
    (that rank, id), and `after` (a key) reads the next page.
    A `q` with an owner in front (`Store::commit`) also matches a qualified name holding it, on a node
    whose own name holds the last part -- so `pkg.util` doesn't list everything in that module.
    `loose` compares every name and `q` in loose_name form instead (locate_matches' second try).
    `placeholders=False` leaves out the docs layer's `CodeRef` placeholders (locate_matches)."""

    def low(expr: str) -> str:
        return _LOOSE_NAME.format(f"toLower({expr})") if loose else f"toLower({expr})"

    name, q_ = low("n.name"), low("$q")
    matches, exact = f"{name} CONTAINS {q_}", f"{name} = {q_}"
    if bare := owned_name(q):
        qualified = low("coalesce(n.qualified_name, '')")
        matches = f"({matches} OR ({name} CONTAINS {low('$bare')} AND {qualified} CONTAINS {q_}))"
        dot, colon = low("'.' + $q"), low("':' + $q")
        exact = f"({exact} OR {qualified} = {q_} OR {qualified} ENDS WITH {dot} OR {qualified} ENDS WITH {colon})"
    docs = " OR ".join(f"'{lbl}' IN labels(n)" for lbl in DOC_LABELS)
    rank = f"(CASE WHEN {docs} THEN 2 ELSE 0 END) + (CASE WHEN {exact} THEN 0 ELSE 1 END)"
    page = "" if after is None else f"AND ({rank} > $rank OR ({rank} = $rank AND id(n) > $after))"
    rows = graph.ro_query(
        f"""
        MATCH (n:Entity)
        WHERE ($label IS NULL OR $label IN labels(n))
          {"" if placeholders else "AND NOT n:CodeRef"}
          AND n.name IS NOT NULL AND {matches}
          {page}
        RETURN n, {rank} AS rank
        ORDER BY rank, id(n)
        LIMIT $limit
        """,
        {"label": label, "q": q, "bare": bare, "limit": limit,
         "rank": after[0] if after else None, "after": after[1] if after else None},
        timeout=DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return [(node, (rank, node.id)) for node, rank in rows]
