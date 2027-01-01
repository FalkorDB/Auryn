"""FalkorDB connection handling and idempotent graph writes.

Node/edge labels and relationship types are always interpolated straight into the
Cypher text below. That's safe *only* because they only ever come from our own
NodeSchema/EdgeSchema/GraphNode/GraphEdge definitions, never from raw external input --
Cypher has no way to parametrize a label or relationship type, so this is the
standard approach. All property *values* are passed as bound query parameters.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import threading
import time
from collections import defaultdict
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # annotations only (module has `from __future__ import annotations`) -- see connect_client
    from falkordb import FalkorDB, Graph
from redis.exceptions import RedisError, ResponseError

from auryn.core.graph_model import EdgeSchema, GraphEdge, GraphNode, NodeSchema
from auryn.core.graph_sync import (
    SYNC_MARKER,
    EdgeKey,
    GraphDelta,
    NodeKey,
    edge_key,
    fingerprint,
    node_key,
    unstamped,
)
from auryn.core.instrument import phase

logger = logging.getLogger(__name__)


@functools.cache
def _embedding_membership() -> tuple[frozenset[str], tuple[str, ...], frozenset[str], frozenset[str]]:
    # Imported lazily: the embeddings package imports this module.
    from auryn.core.embeddings.documents import (
        CALLABLE_LABELS,
        CONTAINER_LABELS,
        TYPE_LABELS,
        TYPE_MEMBER_RELATIONS,
    )

    return TYPE_LABELS, TYPE_MEMBER_RELATIONS, CONTAINER_LABELS, CALLABLE_LABELS | TYPE_LABELS


def _invalidate_member_vector(var: str) -> str:
    """SET items that send type or container `var` back to the embed worker after its member list
    changed: drop the vector (its document lists the members) and bump the member revision
    write_embeddings checks, so a vector computed from the old members can't land after this write.
    The marker label stays, so lexical search still sees the node while it is pending."""
    return f"{var}._embedding_member_rev = coalesce({var}._embedding_member_rev, 0) + 1, {var}.embedding = NULL"


def _member_edge_change(rel_type: str, from_label: str, to_label: str) -> str:
    """`SET` clause invalidating the owner endpoint (`a` and/or `b`) when the edge being written or
    deleted changes a type's or container's member list, so its vector goes stale in the same write
    as the membership; "" for any other edge."""
    type_labels, member_rels, container_labels, container_member_labels = _embedding_membership()
    items: list[str] = []
    if (rel_type in member_rels and from_label in type_labels) or (
        from_label in container_labels and to_label in container_member_labels
    ):
        items.append(_invalidate_member_vector("a"))
    if rel_type == "DEFINED_IN" and to_label in container_labels:
        items.append(_invalidate_member_vector("b"))
    return f"SET {', '.join(items)} " if items else ""


def detach_delete(var: str = "n") -> str:
    """`DETACH DELETE var`, first invalidating every type or container that lists `var` as a member.
    Deleting a node drops its membership edges without going through delete_edges, so a surviving
    owner (a Go struct whose method went away, a Rust type whose impl file was deleted, or a
    File/Module/Package whose child symbol was removed) would keep a vector that still lists the
    member. Every node delete that can remove a type or container member goes through this."""
    type_labels, member_rels, container_labels, container_member_labels = _embedding_membership()
    t_labels = ", ".join(f"'{label}'" for label in sorted(type_labels))
    c_labels = ", ".join(f"'{label}'" for label in sorted(container_labels))
    m_labels = ", ".join(f"'{label}'" for label in sorted(container_member_labels))
    # Owners are matched by label (one OPTIONAL MATCH per container label), never by walking every
    # incoming edge of `var` and filtering: a much-called function has thousands of CALLS in-edges,
    # and the label match lets FalkorDB filter on the label matrix instead of expanding them.
    query = (
        f"OPTIONAL MATCH (owner)-[:{'|'.join(member_rels)}]->({var}) "
        f"WHERE any(l IN labels(owner) WHERE l IN [{t_labels}]) "
        f"WITH {var}, collect(DISTINCT owner) AS owners "
        f"FOREACH (owner IN owners | SET {_invalidate_member_vector('owner')}) "
        f"WITH {var}, any(l IN labels({var}) WHERE l IN [{m_labels}]) AS member "
    )
    lists: list[str] = []
    for i, label in enumerate(sorted(container_labels)):
        carried = "".join(f"{name}, " for name in lists)
        query += (
            f"OPTIONAL MATCH (c{i}:{label})-->({var}) WHERE member "
            f"WITH {var}, member, {carried}collect(DISTINCT c{i}) AS l{i} "
        )
        lists.append(f"l{i}")
    return (
        query
        + f"OPTIONAL MATCH ({var})-[:DEFINED_IN]->(d) WHERE any(l IN labels(d) WHERE l IN [{c_labels}]) "
        # Aggregate first, concatenate in a separate WITH: mixing collect() with the non-grouped lists in
        # one expression is evaluated wrongly by older FalkorDB engines (falkordblite 0.13).
        + f"WITH {var}, {''.join(f'{name}, ' for name in lists)}collect(DISTINCT d) AS defined_in "
        # A container can own `var` through several lists (DEFINES and DEFINED_IN); dedupe so its
        # revision is bumped once. reduce, not UNWIND: an empty UNWIND would drop the row and the delete.
        + f"WITH {var}, reduce(acc = [], c IN {''.join(f'{name} + ' for name in lists)}defined_in | "
        + "CASE WHEN c IN acc THEN acc ELSE acc + c END) AS containers "
        + f"FOREACH (c IN containers | SET {_invalidate_member_vector('c')}) "
        + f"DETACH DELETE {var}"
    )


# ── value-level string interning ──────────────────────────────────────────────────────
# FalkorDB's intern() stores one shared copy of a repeated string value. Measured caveat: it
# only dedupes when the value is assigned ONCE via intern() and never stored plain first --
# `SET n += props` then re-interning ("override") allocates+frees a buffer per row and saves
# nothing (it even worsens RSS fragmentation). So interned props are EXCLUDED from the `+= props`
# map and set solely through `intern(row.iv.<k>)` below. Applied only to low-cardinality
# "enum-like" props that repeat across many entities; unique props (id, qualified_name, source,
# ...) are excluded, since interning them only adds pointer overhead. intern() is value-
# transparent -- an interned string reads/compares identically to a raw one -- so query results
# and the delta==full invariant are unchanged. Set AURYN_INTERN=0 to disable.
_INTERN_NODE_PROPS = frozenset({
    "kind", "type", "type_source", "return_type", "return_type_source",
    "accessibility", "visibility", "origin", "dialect", "defined_in",
    "provenance", "framework", "http_method",
})
# Edges also intern `_fingerprint`: a long hash, constant on property-less containment edges and
# low-cardinality on others, so it dedupes strongly. Node `_fingerprint`s are near-unique, so
# interning them would be pure overhead -- they stay plain.
_INTERN_EDGE_PROPS = frozenset({"resolution", "kind", "receiver_type", "_fingerprint"})


def _interning_enabled() -> bool:
    """String-value interning is on by default; AURYN_INTERN=0 disables it."""
    return os.getenv("AURYN_INTERN", "1") != "0"


def _intern_clause(var: str, rows: list[dict]) -> str:
    """SET-clause suffix that assigns each chunk's interned props via intern(row.iv.<k>). Emits
    only interned props present somewhere in the chunk; intern(null) is a no-op, so a row missing
    one is unaffected. Interned props are absent from `row.plain`, so they're never stored plain."""
    return "".join(
        f", {var}.`{k}` = intern(row.iv.`{k}`)"
        for k in sorted({k for r in rows for k in r["iv"]})
    )


_RESULTSET_SIZE = -1
"""Unlimited. FalkorDB's RESULTSET_SIZE config (default 10000) silently truncates any query
result past that many rows -- no error, no warning, whatever the query asks for. A real project
blows through any fixed number: dotnet/aspnetcore has ~271k DEPENDS_ON edges from Method alone,
and per-test coverage holds 1.34M COVERS edges for FalkorDB's own suite (a 1M cap here once
dropped coverage without a trace). A silently partial answer is worse than a slow or large one,
so there is no cap: a reader that wants to bound its memory reads in chunks of ids instead.
setup_schema() sets this once, idempotently, rather than paginating with SKIP/LIMIT: that needs
an ORDER BY to be deterministic (a plain SKIP/LIMIT silently drops rows), so every page re-sorts
the whole matching set. This is a server-wide config, not scoped to one graph."""



def lift_resultset_cap(graph) -> None:
    """Lift the server's RESULTSET_SIZE cap (see _RESULTSET_SIZE) for a reader that runs before, or
    without, setup_schema: the setting is the server's, and a restart puts the default back.
    `graph` is a FalkorDB Graph or a GraphWriter."""
    getattr(graph, "_graph", graph).execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", _RESULTSET_SIZE)


_DEFAULT_SERVER_RESULTSET_SIZE = 10_000
"""FalkorDB's own RESULTSET_SIZE default: what read_cap assumes when it can read neither way."""


def read_cap(graph, *, lift: bool = True) -> int | None:
    """The server's RESULTSET_SIZE cap that a read through `graph` runs under: None when there is none.
    Lifts it first (lift_resultset_cap) -- a server restart puts the 10,000 default back, and a reader
    that runs before any ingest would otherwise be cut short without a word. A user who can't lift it
    (a read-only ACL) gets the configured value instead, so the reader can tell a result that hit the
    cap (len(rows) >= the cap) from a whole one; if that can't be read either, the server default is
    assumed -- a false alarm on a 10,000-row answer beats a silent cut. `lift=False` only reads it: a
    reader serving anyone (a public viewer) must not change a server setting every client shares."""
    target = getattr(graph, "_graph", graph)
    if lift:
        try:
            lift_resultset_cap(target)
        except Exception:  # noqa: BLE001 -- read-only user, a stub graph, an old server: fall back to reading it
            logger.debug("couldn't lift RESULTSET_SIZE; reading the configured cap", exc_info=True)
        else:
            return None
    try:
        value = _config_int(target.execute_command("GRAPH.CONFIG", "GET", "RESULTSET_SIZE"))
    except Exception:  # noqa: BLE001
        value = None
    if value is None:
        return _DEFAULT_SERVER_RESULTSET_SIZE
    return value if value >= 0 else None


class CapWatch:
    """A reader that notes whether any read came back with as many rows as the server's RESULTSET_SIZE
    `cap` (None: no cap) -- i.e. may have been cut short by it."""

    def __init__(self, reader, cap: int | None) -> None:
        self._reader, self.cap, self.hit = reader, cap, False

    def ro_query(self, cypher: str, params: dict | None = None, **kwargs):
        result = self._reader.ro_query(cypher, params, **kwargs)
        if self.cap is not None and len(result.result_set) >= self.cap:
            self.hit = True
        return result


_SUBGRAPH_QUERY_TIMEOUT_MS = 30_000
"""FalkorDB's own query TIMEOUT config defaults to 1000ms. Confirmed via
GRAPH.EXPLAIN that an unlabeled `MATCH (n) WHERE n.id STARTS WITH ...` (or the
edge equivalent) never uses the range index setup_schema() creates on each
label's `id` -- it plans as "All Node Scan", full stop, regardless of the WHERE
clause, since FalkorDB's indexes are per-label and an unlabeled match can't
consult one. That's why _read_node_fingerprints/_read_edge_fingerprints below
query per-label (see _owned_ids) -- confirmed via GRAPH.EXPLAIN to plan as a
"Node By Label Scan" instead. This timeout is generous headroom for a single
large label's full, unordered read (no sort -- see _RESULTSET_SIZE) on a
substantially larger repo than what this was profiled against."""

_SUBGRAPH_READ_WORKERS = 16
"""read_fingerprints() issues one query per (label, node-or-edge) pair -- all
mutually independent reads against an unchanging graph (nothing writes in
between), so there's no correctness reason to serialize them. Profiling a real
incremental resync against dotnet/aspnetcore found this read was ~87% of total
sync time (42s of 48s) -- reading back the whole current graph to diff against
dominates a sync even when the actual delta is tiny. falkordb-py wraps a standard
redis.Redis client, which pools connections and is safe for concurrent use across
threads (confirmed empirically). Capped rather than one-worker-per-label since
FalkorDB is a single server process -- more threads than this stopped helping in
testing and just adds contention."""

_INDEX_BUILD_TIMEOUT_S = 300.0
"""How long await_indexes() waits for FalkorDB to finish building an index it just created.
The build runs in the background after CREATE INDEX returns, and a search against the index
meanwhile returns NOTHING. That gap is why a search right after an embed pass came back empty --
on a loaded CI runner even for three nodes. Measured with the tests' small fake vectors it builds
about 14k nodes a second on a laptop (~6 ms for 300 nodes, ~0.4 s for 6,000); real 384- or
768-dimension vectors build slower. Five minutes is headroom, not a guarantee: past it the pass
reports the index as still building."""

_INDEX_POLL_INTERVAL_S = 0.02
_INDEX_POLL_MAX_INTERVAL_S = 1.0
"""await_indexes() looks every 20 ms at first -- a small index is built within a look or two --
and doubles the pause up to a second, so a long build costs a few hundred `db.indexes()` calls
rather than thousands."""

_CATALOG_UNREADABLE = object()  # GraphWriter._read_catalog: the server couldn't list its indexes

_WRITE_BATCH_SIZE = 2000
"""One UNWIND-based write per this many entities rather than one query per entity --
confirmed empirically to be ~150x faster once the standard unique-constraint index
exists (5000 individual MERGE queries: ~2.9s; one batched UNWIND MERGE: ~0.02s).
Chunked (rather than one query for an arbitrarily large list) to keep any single
request/response small regardless of how big a sync's delta is."""

_MISSING_ENDPOINT_SAMPLE_SIZE = 5
"""At most this many skipped rows per batch get a named endpoint check (see merge_edges)."""
_MISSING_ENDPOINT_FIELD_LIMIT = 240
"""Longest id/path an endpoint-check warning prints before truncating it."""

_WRITE_QUERY_TIMEOUT_MS = 30_000
"""Per-query timeout every write aims for, overriding FalkorDB's server-wide default (the
`falkordb/falkordb` image ships `TIMEOUT 1000`, i.e. 1s). A single large write batch -- the deep
(semantic) pass of a big repo lands tens of thousands of inferred-type / resolved-call edges -- can
exceed 1s, and the write would then die mid-pass with `Query timed out`, leaving a silently shallow
graph (#857). The read path already overrides the same 1s default (see _SUBGRAPH_QUERY_TIMEOUT_MS);
this is its write-side counterpart.

The deprecated `TIMEOUT` config is a DEFAULT -- a per-query timeout above it is honoured upward, so
this simply wins. `TIMEOUT_MAX`, however, is a HARD ceiling: FalkorDB REJECTS (does not clamp) a
per-query timeout above a nonzero `TIMEOUT_MAX`, with an error that does NOT say "timed out", so it
would bypass the split-retry and fail every write. _effective_write_timeout_ms() therefore clamps to
`TIMEOUT_MAX` when one is set, and _write_rows() splits-and-retries a batch that then can't fit in
the allowed budget -- so writes survive BOTH a low default and a low hard max."""


def _config_int(resp) -> int | None:
    """Parse a `GRAPH.CONFIG GET <name>` reply -- `[name, value]` (tolerating bytes / a nested
    `[[name, value]]`) -- into the int value, or None if it can't be read."""
    if isinstance(resp, (list, tuple)):
        if len(resp) == 2 and not isinstance(resp[1], (list, tuple)):
            value = resp[1]
        elif resp and isinstance(resp[0], (list, tuple)) and len(resp[0]) == 2:
            value = resp[0][1]
        else:
            return None
    else:
        value = resp
    if isinstance(value, bytes):
        value = value.decode()
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _chunked(items: list, size: int) -> Iterator[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _replace_nul(value):
    """`value` with every U+0000 in a str replaced by U+FFFD, recursing into dict values (keys are
    left as they are) and list/tuple items; any other type (int, float, bool, None) is returned
    unchanged. Other control characters write fine, so they are left alone."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, dict):
        return {k: _replace_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_replace_nul(v) for v in value]
    return value


# Errors that come from the VALUES of one row rather than from the query or the server, so splitting the
# batch isolates them (see GraphWriter._write_rows): the client can't encode the row (a lone surrogate,
# which no graph string can hold), or the server can't parse the params header (NaN, +/-inf). Both fail
# before the query runs, so nothing of the batch was written -- and the rest of the batch used to be
# lost with the bad row, so one value could drop a whole language. Deliberately NOT here: errors raised
# while the query runs (e.g. "Property values can only be of primitive types" for a map value). That is
# an ingestor bug (properties are primitives/lists) to fail loudly on, and FalkorDB <= 4.18's rollback of
# such a query can leave the graph's attribute table inconsistent, so a retry could store a node without
# its id.
_ROW_LEVEL_RESPONSE_ERRORS = (
    "failed to parse query parameter",         # FalkorDB 4.x: NaN, +/-inf (and NUL, now replaced in _write)
    "failed to parse the value of parameter",  # FalkorDB 6.x: the same, reworded
    "invalid parameter expression",            # FalkorDB 6.x: NaN, +/-inf
)


def _is_row_level_error(exc: Exception) -> bool:
    if isinstance(exc, UnicodeEncodeError):
        return True
    return isinstance(exc, ResponseError) and any(m in str(exc).lower() for m in _ROW_LEVEL_RESPONSE_ERRORS)


def _row_label(row) -> str:
    """A short name for a skipped row in the warning: the node id, or `from -> to` for an edge."""
    if isinstance(row, str):  # clear_embeddings sends bare ids
        return repr(row)
    if isinstance(row, dict):
        if isinstance(row.get("key"), dict):
            row = row["key"]
        if isinstance(row.get("from_key"), dict) and isinstance(row.get("to_key"), dict):
            return f"{_key_label(row['from_key'])} -> {_key_label(row['to_key'])}"
        return _key_label(row)
    return f"<{type(row).__name__}>"


def _key_label(key: dict) -> str:
    """`id` when the key has one (every node in practice), else the whole key."""
    return repr(key["id"]) if "id" in key else repr(key)


def _bounded_detail(value: object) -> str | None:
    """Include only short string ids or paths in diagnostics, never other node or edge data."""
    if not isinstance(value, str):
        return None
    if len(value) > _MISSING_ENDPOINT_FIELD_LIMIT:
        return value[:_MISSING_ENDPOINT_FIELD_LIMIT - 1] + "…"
    return value


def _key_has_nul(*keys: dict) -> bool:
    """Whether any string value of these node keys holds a U+0000. Such a node or edge is skipped
    (with a warning) instead of written: _write would turn the NUL into U+FFFD, and the replaced key
    could then MERGE into, or DELETE, a different node whose id already holds that U+FFFD. Emitting
    nothing is better than touching the wrong node."""
    return any(isinstance(v, str) and "\x00" in v for key in keys for v in key.values())


def _skip_nul_keys(items: list, keys_of, what: str) -> list:
    """`items` without the ones whose keys (from `keys_of(item)`) hold a NUL, logging how many were
    dropped (see _key_has_nul)."""
    kept = [item for item in items if not _key_has_nul(*keys_of(item))]
    if len(kept) < len(items):
        logger.warning("skipped %d %s whose key holds a NUL character", len(items) - len(kept), what)
    return kept


# A small stopword set for the lexical (full-text) ranker -- dropped so a natural-language query
# ("how do I open a database connection") reduces to its content terms. RediSearch has its own
# stopword list too; this just keeps the OR-query focused.
_FT_STOPWORDS = frozenset(
    {"a", "an", "the", "to", "of", "for", "and", "or", "in", "on", "how", "do", "i", "we",
     "is", "it", "this", "that", "with", "my", "me", "you", "your", "where", "what", "which"}
)


# The longest query a name is searched inside for, in words: 91-99% of the names in four repositories
# have at most this many. Stopwords count: a longer query is a sentence, which names that share words only push down.
_NAME_QUERY_WORDS = 4
# How many names that hold a word are read and ranked: those the engine scores highest, then the shortest.
_NAME_CANDIDATES = 1000
_NAME_PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _words_in_name(name: str, words: list[str]) -> list[str]:
    """Those of `words` (lowercase) that `name` holds from the start of a part: `open` is in
    `open_url` and `KeepOpenFile`, not in `Popen` or `REOPEN`."""
    low, starts = name.lower(), [m.start() for m in _NAME_PART.finditer(name)]
    return [w for w in words if any(low.startswith(w, i) for i in starts)]


def _fulltext_tokens(query: str) -> list[str]:
    """Content tokens for a full-text query: identifier/word runs, lowercased, stopwords and
    single chars dropped. Sanitizing to `[A-Za-z0-9_]` also makes the tokens safe to OR-join
    into a RediSearch query without escaping its operator characters."""
    toks = re.findall(r"[A-Za-z0-9_]+", query.lower())
    return [t for t in toks if len(t) >= 2 and t not in _FT_STOPWORDS]


def _owned_ids(id_prefix: str) -> dict[str, str]:
    """Query params selecting exactly the ids `id_prefix` owns: the id itself (`$own`) or one
    that continues it at a boundary -- `/` (`$sub`: `<proj>/file/...`, `<proj>/module/...`) or `.`
    (`$dot`: a top-level `<proj>.class.x` / `<proj>.func.f()`, every PL/SQL id). The fingerprint
    reads use this rather than the indexed range `[prefix, prefix + chr(0xFFFF))` because whatever
    they return and the target doesn't re-emit gets DELETED, and the range is not a project
    boundary: it also covers a sibling project (`python://api` ... `python://api2/...`), and
    FalkorDB 4.x -- the engine falkordblite embeds -- returns wrong rows for an indexed string
    range when ids differ in letter case. Either way a resync of one project deleted another's
    nodes. `STARTS WITH` is exact on every engine; it costs the index (a per-label scan + filter,
    ~1.4x on a 500k-node label shared by 20 projects). A name that itself ends in `/` or `.` is
    no special case: `cpp://api.` owns `cpp://api./...` and `cpp://api..class.x`, never
    `cpp://api.2`. Both rules also match another project whose NAME continues this one's at a
    boundary (`Acme.Core` / `Acme.Core.Tests`, `csharp://Sol` / `csharp://Sol/Core`); the reads
    drop what that one owns -- see GraphWriter._nested_projects."""
    return {"own": id_prefix, "sub": id_prefix + "/", "dot": id_prefix + "."}


def _owned_by(node_id: str, project_ids: tuple[str, ...]) -> bool:
    """Whether `node_id` is one of `project_ids` or continues it at a `/` or `.` boundary."""
    return any(node_id == p or node_id.startswith((p + "/", p + ".")) for p in project_ids)


def _node_fingerprint_query(label: str) -> str:
    """read_fingerprints()'s whole node read for `label`, one plain query -- pulled
    out as its own function (rather than inlined in _read_node_fingerprints) so a
    test can GRAPH.EXPLAIN this exact query shape and assert it actually plans as
    a per-label scan. Fetches only `id` and the stored `_fingerprint` (see
    graph_sync.fingerprint()) rather than full properties(n) -- confirmed
    empirically ~4x faster at realistic scale (properties(n) can include a
    multi-KB `source` text field; a fingerprint is a fixed-size hash regardless).
    No ORDER BY/SKIP/LIMIT: see _RESULTSET_SIZE for why paginating this would be
    worse, not better."""
    return (
        f"MATCH (n:{label}) WHERE n.id = $own OR n.id STARTS WITH $sub OR n.id STARTS WITH $dot "
        "RETURN n.id, n._fingerprint"
    )


# ── system-wide labels (never surfaced to a caller) ────────────────────────────────────
# Every node carries, besides its dedicated (semantic) label -- File/Function/Class/... -- one or
# more *system* labels that exist purely so a single index can span every node kind:
#   * SHARED_NODE_LABEL   -- an id range index, so a by-id lookup that can't name the label (the MCP
#                            neighbors/callers/callees/path/get_node tools) is an index seek, not an
#                            all-node scan (a label-less `MATCH (n {id:$id})` uses no index).
#   * SHARED_EMBEDDING_LABEL -- the shared vector/full-text index (semantic search), added only to
#                            embedded nodes.
# FalkorDB returns ALL of a node's labels regardless of which the query named, so anything handed
# back to a caller must strip these: a consumer sees `File`, never `File`+`Entity`. `semantic_label`
# (Cypher) and `first_semantic_label` (Python) are the single choke points that do the stripping.
SHARED_NODE_LABEL = "Entity"
SHARED_EMBEDDING_LABEL = "Embeddable"
_SHARED_LABELS = (SHARED_NODE_LABEL, SHARED_EMBEDDING_LABEL)


# Edge types SHARED between a language ingestor's resolve and a post-ingestion seam hook: the ingestor
# authors (and re-emits every resync) only the edges of that type whose target id falls under one of the
# listed namespaces; the type's other edges belong to a hook. `CALLS_API` into an `extern://http/`
# endpoint is an HTTP call the language resolver emits (ADR 0006), while a `CALLS_API` into a
# `graphql://` operation is minted by the GraphQL hook, which rebuilds it by provenance. Every diff that
# claims ingestor-owned edges -- the full recompute's (`_edge_fingerprint_query`) and both scoped
# read-backs (incremental_scoped) -- must apply this same rule, or a delta would delete hook edges the
# ingestor never re-emits (and a skipped hook could not restore them).
INGESTOR_OWNED_TARGETS: dict[str, tuple[str, ...]] = {"CALLS_API": ("extern://http/",)}

# Edge types between a project's own nodes that no language ingestor authors: test impact's COVERS
# (test -> code it ran) is written by `coverage collect` and kept across a resync by the coverage
# snapshot. A diff that claimed them would delete every one on each full recompute (C#: 729k edges,
# 4 of a 4.5-minute sync) for the snapshot to write them back.
LAYER_OWNED_EDGES: tuple[str, ...] = ("COVERS",)


def ingestor_owns_edge(rel: str, to_id) -> bool:
    """Is an edge of type `rel` into `to_id` authored by the language ingestor (vs. a seam hook or a
    layer such as test impact)? True for every type outside INGESTOR_OWNED_TARGETS and
    LAYER_OWNED_EDGES; for a shared type, only into its owned namespaces."""
    if rel in LAYER_OWNED_EDGES:
        return False
    prefixes = INGESTOR_OWNED_TARGETS.get(rel)
    return prefixes is None or str(to_id).startswith(prefixes)


def semantic_label(var: str) -> str:
    """Cypher expression for a node's dedicated label: the first label that is not a system label.
    Use everywhere a query would otherwise `RETURN labels(n)[0]` -- with the system labels present,
    `labels(n)[0]` is order-dependent and may hand the caller `Entity`."""
    conds = " AND ".join(f"l <> '{lbl}'" for lbl in _SHARED_LABELS)
    return f"[l IN labels({var}) WHERE {conds}][0]"


def first_semantic_label(labels) -> str | None:
    """Python-side counterpart of `semantic_label` for a falkordb Node's `.labels` list."""
    for lbl in labels or ():
        if lbl not in _SHARED_LABELS:
            return lbl
    return None


def _edge_fingerprint_query(from_label: str) -> str:
    """read_fingerprints()'s whole edge read for `from_label` -- see
    _node_fingerprint_query's docstring for why this is its own function and why
    only `_fingerprint` (not full properties(r)) is fetched. The target label is stripped of the
    system labels (semantic_label) so the edge fingerprint key matches the semantic to_label the
    target items carry -- otherwise every edge would look changed.

    The target filter admits three id spaces: this project's own prefix (its internal edges), the
    `extern://<lang>/` call placeholders (ADR 0004 -- libc/BCL/framework/cross-repo), and the
    `image://` deployment-tier hub (ADR 0007). A placeholder/hub node lives OUTSIDE every project
    prefix, yet a `CALLS -> extern://` or `BASED_ON -> image://` edge is AUTHORED by this project (its
    source is in-prefix) and fully re-emitted each recompute, so it must be diffed here -- otherwise a
    caller that drops an unresolved call (or a Dockerfile that changes its `FROM`) leaves a stale edge
    the full-recompute diff never removes. Both the `extern://` and `image://` target NODES are shared
    and GC'd elsewhere (the linkage reconciler / the deploy stitch), not by this per-project diff.

    Three kinds of edge are deliberately still EXCLUDED: (1) a reconciled cross-repo edge (source here, target a
    DIFFERENT real project), owned by the linkage reconciler not this per-project diff; (2) every edge into
    an `extern://http/` endpoint (ADR 0006) EXCEPT `CALLS_API` (INGESTOR_OWNED_TARGETS). That namespace is a SEAM: a caller's
    `CALLS_API` is authored by its ingestor's resolve like any call placeholder, so it is diffed here (a
    deleted HTTP call drops its edge), but the other edges into it are owned elsewhere -- the
    http-endpoints hook's EXPOSES_ENDPOINT (rebuilt by its own clear/GC), the k8s stitch's SERVES/ROUTES,
    and a C# declared route's EXPOSES_ENDPOINT (see csharp git_sync._prune_stale_endpoint_edges). Diffing
    the hook-owned ones here would churn edges the target never emits (and drop them entirely if the hook
    is disabled); (3) LAYER_OWNED_EDGES, such as test impact's COVERS, between the project's own nodes. The call-placeholder namespaces (c/csharp/python/go/rust/...) are each fully re-emitted
    by their ingestor's resolve, so are safe to diff."""
    return (
        f"MATCH (a:{from_label}) WHERE a.id = $own OR a.id STARTS WITH $sub OR a.id STARTS WITH $dot "
        "MATCH (a)-[r]->(b) WHERE (b.id = $own OR b.id STARTS WITH $sub OR b.id STARTS WITH $dot "
        "   OR (b.id STARTS WITH 'extern://' AND NOT b.id STARTS WITH 'extern://http/') "
        + "".join(f"   OR (b.id STARTS WITH '{p}' AND type(r) = '{rel}') "
                  for rel, prefixes in INGESTOR_OWNED_TARGETS.items() for p in prefixes)
        + "   OR b.id STARTS WITH 'image://') "
        + "".join(f"AND type(r) <> '{rel}' " for rel in LAYER_OWNED_EDGES)
        + f"RETURN type(r), {semantic_label('b')}, a.id, b.id, r._fingerprint"
    )


@dataclass(frozen=True)
class FalkorDBConfig:
    host: str = "localhost"
    port: int = 6379
    username: str | None = None
    password: str | None = None
    ssl: bool = False
    graph_name: str = "auryn"
    # Embedded, serverless mode: run FalkorDB in-process (a bundled Redis + the FalkorDB
    # module, via the optional `falkordblite` package) instead of connecting to a running
    # server -- nothing to start, no Docker. `db_path` is the file the graph persists to
    # (reusing a path reuses the graph); when embedded, the host/port/auth fields above
    # are ignored. Because one embedded instance is owned by a single process, embedded
    # mode is for a single owning process (e.g. `auryn quickstart`), not for separate
    # `view`+`mcp` processes sharing one file.
    embedded: bool = False
    db_path: str | None = None


def connect_client(config: FalkorDBConfig) -> FalkorDB:
    """A FalkorDB client for `config`: normally a network client to a running server;
    when `config.embedded` is set, an in-process serverless client instead (see
    _connect_embedded). The two are duck-compatible -- same select_graph/query/ro_query/
    execute_command surface -- so everything downstream (GraphWriter, the viewer, the MCP
    server) is unchanged regardless of which one this returns."""
    from falkordb import FalkorDB  # deferred: importing falkordb->redis costs ~55ms of CLI startup

    if config.embedded:
        return _connect_embedded(config.db_path)
    return FalkorDB(
        host=config.host,
        port=config.port,
        username=config.username,
        password=config.password,
        ssl=config.ssl,
    )


def _connect_embedded(db_path: str | None) -> FalkorDB:
    """An embedded, serverless FalkorDB: `falkordblite` bundles a Redis + the FalkorDB
    module and manages them in-process, so there's no separate server or Docker to run.
    The graph persists to `db_path` (a plain file) -- reusing the same path across runs
    reuses the graph; None uses a throwaway location. falkordblite is an OPTIONAL
    dependency, auto-installed on demand (opt-out; AURYN_AUTO_INSTALL=0 to disable),
    exactly like the live-DB drivers -- a server-only deploy never pays for it. Its client
    class mirrors falkordb-py's, so the returned object is duck-compatible with the network
    client above (verified against the full GraphWriter/viewer surface)."""
    return open_embedded(db_path)


# falkordb-lite, the local backend's database: the module its client is in, and the package that
# provides it. Named here because two places ask for it: open_embedded on first use, and `install`,
# which fetches it up front (cli._install_local_database).
EMBEDDED_MODULE = "redislite.falkordb_client"
EMBEDDED_PACKAGE = "falkordblite>=1.0.0"

# How long redislite may wait for its redis-server to answer once started. Loading the store is
# what takes the time, and it grows with the graphs in it (a 400 MB store loads in ~18s).
_EMBEDDED_START_TIMEOUT_S = 600


def _backup_embedded_store(db_path: str) -> str | None:
    """Back up a Redis-format store before the Valkey backend converts it.

    The backend converts the store only when it saves, so until then a restart (a retry after a
    failed start, or a new client on the same store) finds the store still Redis-format and its
    backup already there. A backup with the store's exact bytes is that backup and is kept; any
    other backup is not overwritten."""
    import filecmp
    import shutil
    import tempfile

    if not db_path or not os.path.exists(db_path):
        return None
    with open(db_path, "rb") as store:
        if store.read(5) != b"REDIS":
            return None
    backup = f"{db_path}.pre-falkordblite-1.0.0.backup"
    if os.path.exists(backup):
        # filecmp caches by (size, mtime): a store rewritten within the clock's tick reads as unchanged
        filecmp.clear_cache()
        if filecmp.cmp(db_path, backup, shallow=False):
            return backup
        raise FileExistsError(
            f"Cannot back up {db_path}: {backup} already exists. Move the existing backup aside "
            "before starting the Valkey backend."
        )
    fd, temporary = tempfile.mkstemp(prefix=".auryn-store-backup-", dir=os.path.dirname(os.path.abspath(backup)))
    os.close(fd)
    try:
        shutil.copy2(db_path, temporary)
        os.link(temporary, backup)
    finally:
        os.unlink(temporary)
    logging.warning("Backed up Redis-format embedded store before Valkey conversion: %s", backup)
    return backup


def _embedded_version_is_supported() -> bool:
    import importlib.metadata

    from auryn.core import plugins

    floor = plugins._version_floor(EMBEDDED_PACKAGE)
    if floor is None:
        raise ValueError(f"Invalid embedded package requirement: {EMBEDDED_PACKAGE}")
    name, minimum = floor
    try:
        return plugins._satisfies(importlib.metadata.version(name), minimum)
    except importlib.metadata.PackageNotFoundError:
        return False


def open_embedded(db_path: str | None, serverconfig: dict | None = None) -> FalkorDB:
    """Start falkordb-lite on `db_path` and return its client, waiting out a long store load.

    redislite pings the new server until it answers, retrying only while redis replies LOADING.
    While FalkorDB decodes one large graph the server does not answer at all, so a ping with a
    socket timeout fails (redis-py 8 made that timeout 5s by default) and redislite gives up.
    The embedded server is local and ours, so its client waits without a socket timeout; queries
    still carry their own per-query timeout.

    The server dies with this process, however it ends (SIGKILL included): a watchdog started
    beside it stops it once this process is gone (see embedded_watchdog, #1206)."""
    from auryn.core import embedded_watchdog
    from auryn.core.plugins import ensure_importable

    import sys

    if any(name == "redislite" or name.startswith("redislite.") for name in sys.modules):
        if not _embedded_version_is_supported():
            raise ImportError(f"The loaded embedded backend is older than {EMBEDDED_PACKAGE}; "
                              "upgrade it and restart Auryn.")
    module = ensure_importable(EMBEDDED_MODULE, EMBEDDED_PACKAGE)
    if not _embedded_version_is_supported():
        raise ImportError(f"Auryn requires {EMBEDDED_PACKAGE}; install or upgrade it and restart Auryn.")
    if db_path is not None:
        _backup_embedded_store(db_path)
    # redislite reads the start timeout from a class attribute only; it is never lowered here.
    module.Redis.start_timeout = max(module.Redis.start_timeout, _EMBEDDED_START_TIMEOUT_S)
    throwaway_dir = ""
    if db_path is None:  # a throwaway store, in a dir made here so the watchdog knows it before the start
        import tempfile

        throwaway_dir = tempfile.mkdtemp(prefix="auryn-embedded-")
        db_path = os.path.join(throwaway_dir, "graph.db")
    watchdog = embedded_watchdog.watch(db_path, throwaway_dir)  # before the start: covers a long load too
    try:
        client = module.FalkorDB(db_path, serverconfig=serverconfig or {}, socket_timeout=None)
    except BaseException:
        embedded_watchdog.release(watchdog)  # a server that started but never answered is stopped
        raise
    embedded_watchdog.arm(watchdog, client.connection)
    return client


def connect(config: FalkorDBConfig) -> Graph:
    return connect_client(config).select_graph(config.graph_name)


_LIST_CHUNK = 2_000
"""Most list items one read sends as a single `... IN $list` parameter (see ro_rows_chunked). On
newer FalkorDB engines -- `edge`, and the build falkordblite bundles, i.e. Auryn's default local
backend -- `MATCH (n:L) WHERE n.k IN $list` plans as an index scan PLUS a Filter that re-tests every
returned row against the whole list, so its cost grows with keys x rows: 40k keys over 65k indexed
nodes took ~2.5s there against ~45ms on 4.22.x, and an 80k-key linkage lookup took 5s and timed out
an ingest (#975). Below ~2k keys the term is negligible on every engine measured (slowest chunk
<= ~60ms on a 130k-node label), so a bounded chunk keeps each query short whatever the engine."""

_LIST_WARN = _LIST_CHUNK
"""A single read sending a list longer than this is flagged (see _warn_unchunked). Its own name, not
_LIST_CHUNK, so a test can shrink the chunk (to drive every chunked read through several slices against
a real graph) without the guard firing on every constant label list."""

_LIST_READ_WORKERS = 8
"""Chunks of one ro_rows_chunked call run concurrently over this many pooled connections -- shared
process-wide (one executor, see _list_read_pool), so concurrent language passes can't multiply it
past the server's query threads, which MCP readers share. Measured on 80k keys: 1 worker 363ms, 4
115ms, 8 81ms, 16 81ms (the server's 11 threads saturate)."""

_LIST_POOL: ThreadPoolExecutor | None = None
_LIST_POOL_LOCK = threading.Lock()
_WARNED_UNCHUNKED: set[str] = set()


def _list_read_pool() -> ThreadPoolExecutor:
    global _LIST_POOL
    with _LIST_POOL_LOCK:
        if _LIST_POOL is None:
            _LIST_POOL = ThreadPoolExecutor(max_workers=_LIST_READ_WORKERS, thread_name_prefix="auryn-list-read")
        return _LIST_POOL


def _warn_unchunked(cypher: str, params: dict) -> None:
    """Log (once per query text) a read sending a list past _LIST_WARN in one go: the guard that keeps
    a new repo-sized `IN $list` from regressing #975 -- it should go through ro_rows_chunked."""
    for name, value in params.items():
        if isinstance(value, (list, tuple)) and len(value) > _LIST_WARN and cypher not in _WARNED_UNCHUNKED:
            _WARNED_UNCHUNKED.add(cypher)
            logger.warning(
                "read sent a %d-item list as $%s in one query; route it through ro_rows_chunked (#975): %s",
                len(value), name, " ".join(cypher.split())[:160],
            )
            return


def _dedupe(values) -> list:
    """`values` without repeats, first-seen order kept (an `x IN $list` filter doesn't care about repeats,
    and every repeat costs another key in the keys x rows scan). Unhashable items are kept as given."""
    values = list(values or ())
    try:
        return list(dict.fromkeys(values))
    except TypeError:
        return values


def ro_rows_chunked(reader, cypher: str, params: dict, chunk: str) -> list:
    """The rows of a read-only `cypher` whose list parameter `params[chunk]` may be repo-sized: the list
    is deduped, split into _LIST_CHUNK slices, the slices run concurrently (_LIST_READ_WORKERS, shared
    pool), and their rows are concatenated in slice order. A list that fits in one slice is one ordinary
    query.

    `reader` is anything with `.ro_query(cypher, params)` -- a GraphWriter (which adds the read timeout)
    or a raw Graph. The query must be one whose result is the union of its per-slice results: a positive
    `x IN $list` filter. DISTINCT and aggregates only hold within a slice, so the caller dedupes or sums;
    a `NOT x IN $list` or a LIMIT/ORDER BY over the whole result can't be chunked at all. A query with a
    second large list must not slice both independently (that runs every combination of slices): see
    pair_slices, or split an OR into one chunked query per list."""
    return ro_rows_each(reader, cypher, list_slices(params, chunk))


def list_slices(params: dict, chunk: str) -> list[dict]:
    """The params of each query ro_rows_chunked runs: `params` with `params[chunk]` deduped and replaced
    by one _LIST_CHUNK slice (one dict, holding the whole list, when it fits). For a caller that needs
    each slice's rows apart (ro_rows_each with its own per-slice params)."""
    values = _dedupe(params.get(chunk))
    slices = [values[i:i + _LIST_CHUNK] for i in range(0, len(values), _LIST_CHUNK)] or [values]
    return [{**params, chunk: s} for s in slices]


def ro_rows_each(reader, cypher: str, param_sets: list[dict]) -> list:
    """The rows of `cypher` run once per params dict in `param_sets`, concurrently (the shared pool) when
    there is more than one, concatenated in order. The building block of ro_rows_chunked, for callers that
    slice their own params (pair_slices)."""
    if len(param_sets) == 1:
        return list(reader.ro_query(cypher, param_sets[0]).result_set)
    results = _list_read_pool().map(lambda p: reader.ro_query(cypher, p).result_set, param_sets)
    return [row for rows in results for row in rows]


def pair_slices(pairs, first: str, second: str, params: dict) -> list[dict]:
    """Params for a query that filters on two lists drawn from one set of `(a, b)` pairs (`x IN $first
    AND y IN $second`, the caller keeping only rows whose (x, y) is a pair): one dict per _LIST_CHUNK
    pairs, each carrying only that slice's a's and b's. Every pair lies in one slice, so the union of the
    slices' rows holds every pair's rows, and no list exceeds _LIST_CHUNK -- in len(pairs)/_LIST_CHUNK
    queries, where slicing both lists independently would run every combination of slices."""
    ordered = sorted(set(pairs))
    chunks = [ordered[i:i + _LIST_CHUNK] for i in range(0, len(ordered), _LIST_CHUNK)] or [[]]
    return [{**params, first: sorted({a for a, _ in c}), second: sorted({b for _, b in c})} for c in chunks]


def write_chunked(writer, cypher: str, params: dict, chunk: str) -> list:
    """Run a write whose list parameter `params[chunk]` may be repo-sized one _LIST_CHUNK slice at a time,
    serially -- the write-side twin of ro_rows_chunked (an `IN $list` SET/DELETE has the same keys x rows
    cost, and FalkorDB runs one write per graph at a time, so slices gain nothing from concurrency). The
    write must act on each list item independently (a plain `x IN $list` or `UNWIND $list`); an empty
    list writes nothing. Returns every slice's rows, concatenated (empty for a write that RETURNs none)."""
    values = list(params.get(chunk) or ())
    rows: list = []
    for i in range(0, len(values), _LIST_CHUNK):
        res = writer.query(cypher, {**params, chunk: values[i:i + _LIST_CHUNK]})
        rows.extend(getattr(res, "result_set", None) or ())
    return rows


class GraphWriter:
    """Wraps a FalkorDB Graph with idempotent (MERGE-based) node/edge writes."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph

    def sibling(self) -> "GraphWriter":
        """A second writer bound to the *same* graph via a fresh Graph object on the same
        (pool-backed, thread-safe) client. Used to run a background deep-ingest pass on its
        own Graph while the caller keeps using this one -- a FalkorDB Graph is a thin wrapper
        over the pooled client (its only mutable state is a cached schema map), so a fresh one
        never shares that state.

        Reconstructs the Graph directly (`type(g)(g.client, g._name)`) rather than via
        `g.client.select_graph(...)` so it's backend-agnostic: on the server client
        `g.client` is the FalkorDB wrapper (this is exactly what select_graph would build),
        but on the embedded falkordblite client `g.client` is the raw Redis, which has no
        select_graph. Both backends' Graph constructor is `(client, name)`, so passing each
        Graph's own `client` back reproduces a fresh handle on either."""
        return GraphWriter(type(self._graph)(self._graph.client, self._graph._name))

    def setup_schema(self, node_schemas: list[NodeSchema], edge_schemas: Sequence[EdgeSchema] = ()) -> None:
        """Ensure the indexes/constraints these node and edge schemas need exist, and that
        this FalkorDB instance's RESULTSET_SIZE is raised enough for
        read_fingerprints() to read back a large label/edge-group in one
        unpaginated query (see _RESULTSET_SIZE). Safe to call repeatedly --
        creation calls that fail because the index/constraint already exists are
        treated as success, and GRAPH.CONFIG SET is idempotent by nature.

        What already exists is read first (one catalog read, which also serves the :Entity check
        below) and only the missing pieces are created: every ingest calls this once per language,
        and re-issuing every create was ~25 rejected "already exists" commands per language per
        sync (#928).

        An edge range index serves a read that matches edges of one type by a property: with it, the
        read seeks the index; without it, the read scans every node to reach the edges."""
        self._graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", _RESULTSET_SIZE)
        catalog = self._read_catalog()
        rows = catalog if isinstance(catalog, list) else []
        ranges = {(label, prop) for kind, label, detail in rows if kind == "index"
                  for prop, kinds in (detail or {}).items() if "RANGE" in (kinds or ())}
        uniques = {(label, detail[0]) for kind, label, detail in rows
                   if kind == "unique" and detail and len(detail) == 1}
        for schema in node_schemas:
            for prop in schema.indexed_properties:
                if (schema.label, prop) not in ranges:
                    self._create_range_index(schema.label, prop)
            if (schema.label, schema.key_property) not in uniques:
                self._create_unique_constraint(schema.label, schema.key_property)
        edge_ranges = {(rel, prop) for kind, rel, detail in rows if kind == "edge index"
                       for prop, kinds in (detail or {}).items() if "RANGE" in (kinds or ())}
        for edge in edge_schemas:
            for prop in edge.indexed_properties:
                if (edge.rel_type, prop) not in edge_ranges:
                    self._create_edge_range_index(edge.rel_type, prop)
        if catalog is _CATALOG_UNREADABLE:
            self._ensure_shared_node_index()  # reads the index list itself, as it always has
        else:
            # The catalog as it was BEFORE this call's creates -- all the :Entity check needs (it
            # only asks whether the :Entity index existed), and a None (no graph key yet) keeps
            # its "nothing to relabel" meaning.
            self._ensure_shared_node_index(
                None if catalog is None else [(label, "NODE") for kind, label, _ in rows if kind == "index"])
        # Test-impact reads start from `MATCH (t:Entity) WHERE t.is_test = true` on every resync; the
        # index makes that a seek -- nothing read on a graph without coverage -- instead of a scan of
        # every node. Created only AFTER _ensure_shared_node_index: any :Entity index is its done-marker.
        # FalkorDB builds a new index in the background: wait for it, once, so the first test-impact
        # read after this ingest never meets an index still being populated.
        if (SHARED_NODE_LABEL, "is_test") not in ranges:
            self._create_range_index(SHARED_NODE_LABEL, "is_test")
            self.await_indexes(SHARED_NODE_LABEL)

    def _read_catalog(self):
        """The range indexes and unique constraints that exist, as (kind, label, detail) rows -- one
        query for all of them; an edge type's indexes are an "edge index" row with the type as its
        label. None when the graph key doesn't exist yet (nothing does); _CATALOG_UNREADABLE when the
        server can't answer (e.g. an older FalkorDB's catalog procedures): the caller then issues
        every create, as before -- they're idempotent."""
        try:
            return self._graph.ro_query(
                "CALL db.indexes() YIELD label, types, entitytype "
                "RETURN CASE entitytype WHEN 'NODE' THEN 'index' ELSE 'edge index' END AS kind, "
                "label, types AS detail "
                "UNION ALL "
                "CALL db.constraints() YIELD type, label, properties, entitytype, status "
                "WHERE type = 'UNIQUE' AND entitytype = 'NODE' AND status <> 'FAILED' "
                "RETURN 'unique' AS kind, label, properties AS detail").result_set
        except ResponseError as e:
            if "empty" in str(e).lower():
                return None
            logger.debug("Can't read the schema catalog (%s); issuing every create", e)
            return _CATALOG_UNREADABLE

    def _ensure_shared_node_index(self, index_rows=_CATALOG_UNREADABLE) -> None:
        """Create the range index on the system-wide :Entity(id) that makes a label-less by-id
        lookup an index seek (see SHARED_NODE_LABEL). New graphs get the label at write time; a
        graph written before this existed is back-filled ONCE -- the one-time full-node relabel runs
        exactly once per graph and never again (it is a no-op on an empty new graph).

        The index is created ONLY AFTER the back-fill succeeds, so index-existence is a RELIABLE
        done-marker: the relabel runs first, and the marker index is laid down only once it finishes.
        A timed-out/failed relabel therefore leaves no index, and the next ingest retries it -- never
        the "index exists but relabel never ran" trap, which matters because every read filters on the
        label (`MATCH (n:Entity {id: ...})` in graph_queries), so an un-relabelled node would be
        INVISIBLE, not merely slow (#857 review).

        `index_rows` -- (label, entitytype) pairs, or None for a graph key that doesn't exist yet --
        is the index list when the caller has just read it (setup_schema); otherwise it's read here."""
        if index_rows is not _CATALOG_UNREADABLE:
            rows = index_rows
        else:
            try:
                rows = self._graph.ro_query(
                    "CALL db.indexes() YIELD label, entitytype RETURN label, entitytype"
                ).result_set
            except ResponseError as e:
                if "empty" not in str(e).lower():
                    raise  # a real/transient error -> propagate; never mark done without relabeling
                rows = None  # genuinely empty graph key -> no pre-existing nodes to relabel
        if rows is not None and any(r[0] == SHARED_NODE_LABEL and r[1] == "NODE" for r in rows):
            return  # the index is present -> a prior run's back-fill already succeeded
        if rows is not None:
            # Graph key exists: relabel any pre-existing (pre-:Entity) nodes BEFORE the marker index.
            # A failure here raises (no index created) so the next ingest retries, rather than leaving
            # the graph silently missing those nodes from indexed reads.
            self._write(f"MATCH (n) WHERE n.id IS NOT NULL SET n:{SHARED_NODE_LABEL}")
        try:
            self._graph.create_node_range_index(SHARED_NODE_LABEL, "id")  # the durable done-marker
        except ResponseError:
            pass  # raced with a concurrent writer that created it first -> fine

    def _create_range_index(self, label: str, prop: str) -> None:
        try:
            self._graph.create_node_range_index(label, prop)
            logger.debug("Created range index on :%s(%s)", label, prop)
        except ResponseError:
            logger.debug("Range index on :%s(%s) already exists", label, prop)

    def _create_edge_range_index(self, rel_type: str, prop: str) -> None:
        try:
            self._graph.create_edge_range_index(rel_type, prop)
            logger.debug("Created range index on [:%s](%s)", rel_type, prop)
        except ResponseError:
            logger.debug("Range index on [:%s](%s) already exists", rel_type, prop)

    def _create_unique_constraint(self, label: str, key_property: str) -> None:
        try:
            # This also creates the backing range index on key_property if missing
            # (falkordb-py does this internally), so no separate call is needed here.
            self._graph.create_node_unique_constraint(label, key_property)
            logger.debug("Created unique constraint on :%s(%s)", label, key_property)
        except ResponseError:
            logger.debug("Unique constraint on :%s(%s) already exists", label, key_property)

    def create_vector_index(self, label: str, prop: str, dim: int, *, similarity: str = "cosine") -> None:
        """Ensure a FalkorDB vector index exists on :label(prop) for `dim`-dimensional vectors.
        Idempotent (an already-indexed attribute raises ResponseError, treated as success), like
        the range/constraint helpers. `cosine` distance is the default -- the queryNodes score is
        then a distance (0 == identical), so results sort ascending by score. The index is
        fixed-dimension: changing the embedding model means drop_vector_index + recompute (see
        core/embeddings/embedder.py)."""
        try:
            self._graph.create_node_vector_index(label, prop, dim=dim, similarity_function=similarity)
            logger.debug("Created vector index on :%s(%s) dim=%d %s", label, prop, dim, similarity)
        except ResponseError as e:
            if "already" not in str(e).lower():  # a real failure, not the idempotent "already indexed"
                raise  # don't swallow it -- a missing index must not be reported as ready (await_indexes)
            logger.debug("Vector index on :%s(%s) already exists", label, prop)

    def drop_vector_index(self, label: str, prop: str) -> None:
        """Drop the vector index on :label(prop) if present (idempotent). Used when switching
        embedding models, where the whole vector space -- index and every stored vector -- is
        rebuilt from scratch."""
        try:
            self._graph.drop_node_vector_index(label, prop)
            logger.debug("Dropped vector index on :%s(%s)", label, prop)
        except ResponseError:
            logger.debug("No vector index on :%s(%s) to drop", label, prop)

    def create_fulltext_index(self, label: str, *props: str) -> None:
        """Ensure a FalkorDB full-text (BM25) index exists on :label(props) -- the lexical half
        of hybrid retrieval. Idempotent (an already-indexed attribute raises ResponseError,
        treated as success). Higher query score == more relevant."""
        try:
            self._graph.create_node_fulltext_index(label, *props)
            logger.debug("Created full-text index on :%s(%s)", label, ", ".join(props))
        except ResponseError as e:
            if "already" not in str(e).lower():  # a real failure, not the idempotent "already indexed"
                raise  # don't swallow it -- a missing index must not be reported as ready (await_indexes)
            logger.debug("Full-text index on :%s already exists", label)

    def await_indexes(self, label: str, timeout: float = _INDEX_BUILD_TIMEOUT_S) -> bool:
        """Block until every node index on :label is built: True once they all are, False if
        `timeout` seconds ran out first -- or if the label has no index at all (nothing is
        building, so nothing will become ready), or its state can't be read. FalkorDB returns
        from CREATE INDEX at once and populates the index in the background; until `db.indexes()`
        reports it OPERATIONAL, a vector or full-text query against it comes back EMPTY -- not
        partial (see _INDEX_BUILD_TIMEOUT_S)."""
        deadline = time.monotonic() + timeout
        pause = _INDEX_POLL_INTERVAL_S
        while True:
            try:
                rows = self._graph.ro_query(
                    "CALL db.indexes() YIELD label, entitytype, status "
                    "WHERE label = $label AND entitytype = 'NODE' RETURN status", {"label": label}
                ).result_set
            except RedisError as e:  # a server whose db.indexes() reports no status, a dropped connection
                logger.warning("Can't read the state of the indexes on :%s (%s)", label, e)
                return False
            if not rows:
                return False
            if all(status == "OPERATIONAL" for (status,) in rows):
                return True
            if time.monotonic() >= deadline:
                logger.warning("Indexes on :%s still building after %.0fs", label, timeout)
                return False
            time.sleep(max(0.0, min(pause, deadline - time.monotonic())))  # never past the deadline
            pause = min(pause * 2, _INDEX_POLL_MAX_INTERVAL_S)

    def _effective_write_timeout_ms(self) -> int:
        """The per-query write timeout to actually submit: _WRITE_QUERY_TIMEOUT_MS, clamped to the
        server's `TIMEOUT_MAX` if one is configured (nonzero). A value above a nonzero `TIMEOUT_MAX`
        is REJECTED by FalkorDB, not clamped, so submitting 30s on such a server would fail every
        write; clamping keeps every write valid and leaves _write_rows() to split a batch that can't
        fit the allowed budget. Cached per writer -- the config doesn't change mid-ingest. Falls back
        to the full value if the config can't be read (older servers lack `TIMEOUT_MAX`, and lacking
        it they also don't reject an over-max value)."""
        cached = getattr(self, "_write_timeout_ms_cache", None)
        if cached is not None:
            return cached
        timeout = _WRITE_QUERY_TIMEOUT_MS
        try:
            limit = _config_int(self._graph.execute_command("GRAPH.CONFIG", "GET", "TIMEOUT_MAX"))
            if limit and limit > 0:
                timeout = min(timeout, limit)
        except Exception:  # noqa: BLE001 -- config unreadable -> keep the default; no TIMEOUT_MAX => no rejection
            pass
        self._write_timeout_ms_cache = timeout
        return timeout

    def _write(self, cypher: str, params: dict | None = None, *, replace_nul: bool = True):
        """Every write funnels through here so it carries a generous per-query timeout (see
        _WRITE_QUERY_TIMEOUT_MS / _effective_write_timeout_ms) rather than inheriting FalkorDB's 1s
        server default, which a large batch easily exceeds -- the failure mode in #857, where a deep
        pass died mid-write with `Query timed out` and left a silently shallow graph. String params
        have U+0000 replaced with U+FFFD first (see _replace_nul): FalkorDB's CYPHER params header
        cannot carry U+0000, so one character in one file used to drop a whole language's batch.
        The merge/delete helpers drop items whose key holds a NUL before they get here (see
        _key_has_nul), so the replacement never rewrites a key. `replace_nul=False` skips that walk
        for a caller whose params provably hold no NUL (write_embeddings: NUL ids already dropped, and
        the rest is float vectors, whose element-by-element walk is the dominant cost of the batch)."""
        params = params or {}
        if replace_nul:
            params = _replace_nul(params)
        return self._graph.query(cypher, params, timeout=self._effective_write_timeout_ms())

    def _write_rows(self, cypher: str, rows: list, param: str = "rows", *, replace_nul: bool = True) -> int:
        """The summed RETURN scalar of a batched write; see _write_rows_counted."""
        return self._write_rows_counted(cypher, rows, param, replace_nul=replace_nul)[0]

    def _write_rows_counted(
        self, cypher: str, rows: list, param: str = "rows", *, replace_nul: bool = True
    ) -> tuple[int, int]:
        """Run an `UNWIND $<param> AS ...` batched write (param defaults to `rows`) and return the
        scalar it RETURNs summed across rows (0 when the query returns nothing -- e.g. a MERGE/DELETE
        with no RETURN). If the batch still times out despite the generous per-query timeout (a
        server pinned to a low TIMEOUT_MAX, or a pathologically dense batch), split it in half and
        retry each half, down to a single row, so the pass completes instead of failing (#857). A
        lone row that still times out is a genuine server problem and is re-raised.

        A row-level error (see _is_row_level_error: a value the client can't encode or the server
        can't take) is split the same way, so one bad row no longer loses the rest of its batch -- and
        with it a whole language. The lone bad row is skipped with a warning naming it and the error.
        Any other error is re-raised as before. Nothing extra runs unless a batch has already failed.
        Returns (summed scalar, rows skipped) -- the count is per call, so a writer shared across
        threads can't misattribute it."""
        try:
            result = self._write(cypher, {param: rows}, replace_nul=replace_nul)
            return (result.result_set[0][0] if result.result_set else 0), 0
        except (ResponseError, UnicodeEncodeError) as exc:
            row_level = _is_row_level_error(exc)
            timed_out = isinstance(exc, ResponseError) and "timed out" in str(exc).lower()
            if not (row_level or timed_out):
                raise
            if len(rows) <= 1:
                if timed_out:
                    raise
                logger.warning(
                    "skipped a row the graph can't store (id %s): %s: %s",
                    _row_label(rows[0]), type(exc).__name__, str(exc)[:200],
                )
                return 0, 1
            mid = len(rows) // 2
            if timed_out:
                logger.warning(
                    "batched write of %d rows timed out; splitting into %d + %d and retrying (#857)",
                    len(rows), mid, len(rows) - mid,
                )
            else:
                logger.debug("batched write of %d rows hit a row-level error (%s); isolating it", len(rows), exc)
            left = self._write_rows_counted(cypher, rows[:mid], param, replace_nul=replace_nul)
            right = self._write_rows_counted(cypher, rows[mid:], param, replace_nul=replace_nul)
            return left[0] + right[0], left[1] + right[1]

    def query(self, cypher: str, params: dict | None = None):
        """Escape hatch for passes that need arbitrary Cypher (reads, or targeted
        deletes) beyond the structured merge/delta helpers -- e.g. a graph-enrichment
        ingestor resolving nodes and recomputing its own derived layer. Carries the same generous
        write timeout (a legitimately slow read or targeted delete shouldn't hit the 1s default
        either); a runaway query is still bounded by _WRITE_QUERY_TIMEOUT_MS."""
        return self._write(cypher, params)

    def ro_query(self, cypher: str, params: dict | None = None):
        """Read-only Cypher (rejected by FalkorDB if it contains a write clause). Carries the same
        per-query timeout as writes (_effective_write_timeout_ms) instead of the server's 1s default:
        an ingest/resync read over a large repo can legitimately need more, and a timed-out read used
        to fail the whole language pass (#975). A list parameter past _LIST_CHUNK is logged -- see
        _warn_unchunked: such a read belongs in ro_rows_chunked."""
        params = params or {}
        _warn_unchunked(cypher, params)
        return self._graph.ro_query(cypher, params, timeout=self._effective_write_timeout_ms())

    def node_exists(self, label: str, node_id: str) -> bool:
        """Used by ingestors that link into another ingestor's nodes (e.g. PL/SQL
        attaching to the SQL ingestor's Table/Database nodes) to check the target
        graph already has what they need before writing dangling edges to it."""
        result = self._graph.query(f"MATCH (n:{label} {{id: $id}}) RETURN count(n)", {"id": node_id})
        return result.result_set[0][0] > 0

    def set_if(self, label: str, node_id: str, prop: str, value, guard_prop: str, guard_value) -> bool:
        """Atomically SET `n.<prop> = value` on the node with this id ONLY if `n.<guard_prop> ==
        guard_value`, returning whether the guard matched. One GRAPH.QUERY is atomic (FalkorDB/redis is
        single-threaded), so this is a compare-and-set for a single property. The two-phase deep pass
        stamps depth="deep" through here guarded on commit_sha: a concurrent ingest that moved the commit
        while the (background/async) deep pass ran leaves depth at "fast" instead of a stale deep claim --
        closing the read-then-decide TOCTOU in the depth short-circuit. `prop`/`guard_prop` are
        format-interpolated, so this is for trusted internal property names only, never user input."""
        result = self._write(
            f"MATCH (n:{label} {{id: $id}}) WHERE n.{guard_prop} = $gv SET n.{prop} = $v RETURN count(n)",
            {"id": node_id, "gv": guard_value, "v": value},
        )
        return bool(result.result_set and result.result_set[0][0])

    def merge_node(self, node: GraphNode) -> None:
        if not _skip_nul_keys([node], lambda n: (n.key,), "node"):
            return
        key_clause = ", ".join(f"{k}: ${k}" for k in node.key)
        params = dict(node.key)

        extra = {k: v for k, v in node.properties.items() if k not in node.key}
        extra["_fingerprint"] = fingerprint(node.properties)
        # SET the system label (n:Entity) alongside the props -- MERGE on the semantic label + key so
        # it still matches a pre-existing node, then add the shared label idempotently (see
        # SHARED_NODE_LABEL). Never MERGE on the multi-label pattern, which wouldn't match a node that
        # lacks the shared label and would fork a duplicate.
        set_clause = f" SET n:{SHARED_NODE_LABEL}, " + ", ".join(f"n.{k} = ${k}" for k in extra)
        params.update(extra)

        query = f"MERGE (n:{node.label} {{{key_clause}}}){set_clause}"
        self._write(query, params)

    def merge_edge(self, edge: GraphEdge) -> None:
        if not _skip_nul_keys([edge], lambda e: (e.from_key, e.to_key), "edge"):
            return
        from_params = {f"from_{k}": v for k, v in edge.from_key.items()}
        to_params = {f"to_{k}": v for k, v in edge.to_key.items()}
        from_clause = ", ".join(f"{k}: $from_{k}" for k in edge.from_key)
        to_clause = ", ".join(f"{k}: $to_{k}" for k in edge.to_key)

        params: dict[str, object] = {**from_params, **to_params}
        extra = {**edge.properties, "_fingerprint": fingerprint(edge.properties)}
        set_clause = " SET " + ", ".join(f"r.{k} = ${k}" for k in extra)
        params.update(extra)

        invalidate = _member_edge_change(edge.rel_type, edge.from_label, edge.to_label)
        on_create = f" ON CREATE {invalidate.rstrip()}" if invalidate else ""
        query = (
            f"MATCH (a:{edge.from_label} {{{from_clause}}}), (b:{edge.to_label} {{{to_clause}}}) "
            f"MERGE (a)-[r:{edge.rel_type}]->(b){on_create}{set_clause} "
            "RETURN count(a)"
        )
        result = self._write(query, params)
        if result.result_set[0][0] == 0:
            # MATCH found neither/either endpoint -- MERGE silently no-ops in that case
            # rather than erroring, which would otherwise hide bugs like a wrong label
            # (e.g. HAS_COLUMN emitted with from_label="Table" for what's really a View).
            logger.warning(
                "merge_edge found no matching endpoints for %s: (%s %s)-[:%s]->(%s %s)",
                edge.rel_type,
                edge.from_label,
                edge.from_key,
                edge.rel_type,
                edge.to_label,
                edge.to_key,
            )

    def merge_nodes(self, nodes: list[GraphNode]) -> None:
        """Batched equivalent of merge_node -- groups by label (Cypher can't
        parametrize a label) and issues one UNWIND-based MERGE per chunk instead of
        one query per node."""
        by_label: dict[str, list[GraphNode]] = defaultdict(list)
        for node in _skip_nul_keys(nodes, lambda n: (n.key,), "nodes"):
            by_label[node.label].append(node)
        for label, group in by_label.items():
            self._merge_node_chunk(label, group)

    def _merge_node_chunk(self, label: str, nodes: list[GraphNode]) -> None:
        key_cols = list(nodes[0].key)
        key_clause = ", ".join(f"{k}: row.key.{k}" for k in key_cols)
        intern = _INTERN_NODE_PROPS if _interning_enabled() else frozenset()
        for chunk in _chunked(nodes, _WRITE_BATCH_SIZE):
            rows = []
            for n in chunk:
                props = {k: v for k, v in n.properties.items() if k not in n.key}
                props["_fingerprint"] = fingerprint(n.properties)
                # Interned props go under `iv` and are set once via intern() (never stored plain
                # -- that is what actually dedupes); everything else goes straight into `n += plain`.
                rows.append({
                    "key": dict(n.key),
                    "plain": {k: v for k, v in props.items() if k not in intern},
                    "iv": {k: v for k, v in props.items() if k in intern},
                })
            query = (
                f"UNWIND $rows AS row MERGE (n:{label} {{{key_clause}}}) "
                f"SET n:{SHARED_NODE_LABEL}, n += row.plain{_intern_clause('n', rows)}"
            )
            self._write_rows(query, rows)

    def merge_edges(self, edges: list[GraphEdge]) -> None:
        """Batched equivalent of merge_edge -- groups by (rel_type, from_label,
        to_label) and issues one UNWIND-based MERGE per chunk instead of one query
        per edge. Rows whose endpoints don't both exist are skipped by the MATCH.
        A count mismatch logs the aggregate and then checks a bounded sample of rows
        whose endpoints are missing after the write, naming them (see
        _report_missing_endpoints). Nothing extra runs when every row matched."""
        by_group: dict[tuple[str, str, str], list[GraphEdge]] = defaultdict(list)
        for edge in _skip_nul_keys(edges, lambda e: (e.from_key, e.to_key), "edges"):
            by_group[(edge.rel_type, edge.from_label, edge.to_label)].append(edge)
        for (rel_type, from_label, to_label), group in by_group.items():
            self._merge_edge_chunk(rel_type, from_label, to_label, group)

    def _merge_edge_chunk(self, rel_type: str, from_label: str, to_label: str, edges: list[GraphEdge]) -> None:
        from_cols = list(edges[0].from_key)
        to_cols = list(edges[0].to_key)
        from_clause = ", ".join(f"{k}: row.from_key.{k}" for k in from_cols)
        to_clause = ", ".join(f"{k}: row.to_key.{k}" for k in to_cols)
        intern = _INTERN_EDGE_PROPS if _interning_enabled() else frozenset()
        invalidate = _member_edge_change(rel_type, from_label, to_label)
        on_create = f" ON CREATE {invalidate.rstrip()}" if invalidate else ""
        for chunk in _chunked(edges, _WRITE_BATCH_SIZE):
            rows = []
            for e in chunk:
                props = {**e.properties, "_fingerprint": fingerprint(e.properties)}
                rows.append({
                    "from_key": dict(e.from_key),
                    "to_key": dict(e.to_key),
                    "plain": {k: v for k, v in props.items() if k not in intern},
                    "iv": {k: v for k, v in props.items() if k in intern},
                })
            query = (
                f"UNWIND $rows AS row "
                f"MATCH (a:{from_label} {{{from_clause}}}), (b:{to_label} {{{to_clause}}}) "
                f"MERGE (a)-[r:{rel_type}]->(b){on_create} SET r += row.plain{_intern_clause('r', rows)} "
                "RETURN count(r)"
            )
            # Rows skipped as unstorable already got their own warning: don't blame them on endpoints.
            # Counted per call, not on the writer: background deep passes share one across threads.
            matched, skipped = self._write_rows_counted(query, rows)
            unmatched = len(chunk) - matched - skipped
            if unmatched > 0:
                logger.warning(
                    "merge_edges: %d of %d %s edges (%s -> %s) had a missing endpoint and were skipped",
                    unmatched,
                    len(chunk),
                    rel_type,
                    from_label,
                    to_label,
                )
                self._report_missing_endpoints(rel_type, from_label, to_label, from_clause, to_clause, rows, unmatched)

    def _report_missing_endpoints(
        self, rel_type: str, from_label: str, to_label: str, from_clause: str, to_clause: str,
        rows: list[dict], unmatched: int,
    ) -> None:
        """Name up to _MISSING_ENDPOINT_SAMPLE_SIZE rows of a batch whose endpoint is missing, which
        side is missing, and the source's file (the source itself when it is a File, else its own
        `file_path`/`file`, else the File that DEFINES it). Best-effort: one read, only after a batch already came up short; a failed read leaves the
        aggregate warning alone."""
        # Repeat the same labelled key lookups, passing only endpoint keys. A
        # count mismatch cannot identify a row, and another writer may have
        # changed the endpoints since the merge. Report only what this read sees.
        endpoints = [{"i": i, "from_key": row["from_key"], "to_key": row["to_key"]} for i, row in enumerate(rows)]
        query = (
            "UNWIND $rows AS row "
            f"OPTIONAL MATCH (a:{from_label} {{{from_clause}}}) "
            f"OPTIONAL MATCH (b:{to_label} {{{to_clause}}}) "
            "WITH row.i AS i, a, b WHERE a IS NULL OR b IS NULL "
            "WITH i, a, a IS NULL AS source_missing, b IS NULL AS target_missing "
            "ORDER BY i LIMIT $limit "
            "OPTIONAL MATCH (a)-[:DEFINES|DEFINED_IN]-(f:File) "
            "WITH i, a, source_missing, target_missing, min(f.path) AS defined_in "
            "RETURN i, source_missing, target_missing, "
            "CASE WHEN a:File THEN a.path ELSE coalesce(a.file_path, a.file, defined_in) END ORDER BY i"
        )
        try:
            missing = self.ro_query(query, {"rows": endpoints, "limit": min(unmatched, _MISSING_ENDPOINT_SAMPLE_SIZE)})
        except (RedisError, UnicodeEncodeError) as exc:
            logger.debug("merge_edges: %s endpoint check failed (%s)", rel_type, type(exc).__name__)
            return
        for i, source_missing, target_missing, path in missing.result_set:
            row = endpoints[i]
            side = "both" if source_missing and target_missing else "source" if source_missing else "target"
            logger.warning(
                "merge_edges: %s endpoint check (%s -> %s) missing=%s source=%r target=%r source_path=%r",
                rel_type,
                from_label,
                to_label,
                side,
                _bounded_detail(row["from_key"].get("id")),
                _bounded_detail(row["to_key"].get("id")),
                _bounded_detail(path),
            )

    def get_property(self, label: str, key: dict, prop_name: str) -> object | None:
        """Single-node, single-property lookup -- e.g. checking a Project node's
        current `commit_sha` before deciding whether a git sync has anything to do,
        without paying for a full read_fingerprints() just to answer that
        question."""
        key_clause = ", ".join(f"{k}: ${k}" for k in key)
        result = self._graph.ro_query(f"MATCH (n:{label} {{{key_clause}}}) RETURN n.{prop_name}", dict(key))
        if not result.result_set:
            return None
        return result.result_set[0][0]

    def record_deep_unavailable(self, project_id: str, reason: str, commit_sha: str,
                                only_if_current: bool = False) -> None:
        """Record on a Project why its deep pass couldn't run AT `commit_sha` (`deep_unavailable` +
        `deep_unavailable_sha`), for `auryn_status`. The reason is commit-scoped: status honors it only
        while the Project is still at that commit, so a later fast re-index at a NEW commit (whose own
        deep pass may yet land) or a concurrent ingest that moved the Project past this attempt never
        inherits a stale "fast is final". A retry at the SAME commit is covered by
        `clear_deep_unavailable`, which the deep phase calls before each attempt. A no-op when the
        Project doesn't exist yet -- a caller whose fallback creates it records again afterwards.
        `only_if_current` writes only while the Project is still at `commit_sha`: for a caller recording
        after releasing the sync lock (the deepen daemon), so a Project a later ingest moved on -- with
        its own reason, maybe -- is left alone."""
        guard = " WHERE p.commit_sha = $sha" if only_if_current else ""
        self._write(
            "MATCH (p:Project {id: $id})" + guard + " SET p.deep_unavailable = $why, p.deep_unavailable_sha = $sha",
            {"id": project_id, "why": reason, "sha": commit_sha})

    def clear_deep_unavailable(self, project_ids: list[str], commit_sha: str) -> int:
        """Drop the deep-unavailable reasons recorded at `commit_sha` on these Projects, because a new deep
        attempt for each of them at that commit is starting. Without this, re-indexing the same commit
        after installing the missing tool (exactly what the status note asks for) would keep the old
        reason while the new pass runs, and status would say "fast is final, don't poll" as it landed. A
        pass that fails again records afresh. The write rechecks the commit, so a reason a concurrent
        ingest recorded for a newer commit in between is never erased. Reads first so the common case (no
        reason) issues no write. Returns how many Projects were cleared."""
        if not project_ids:
            return 0
        rows = self._graph.ro_query(
            "UNWIND $ids AS id MATCH (p:Project {id: id}) WHERE p.deep_unavailable_sha = $sha RETURN p.id",
            {"ids": list(project_ids), "sha": commit_sha}).result_set
        ids = [r[0] for r in rows if r and r[0] is not None]
        if ids:
            self._write("UNWIND $ids AS id MATCH (p:Project {id: id}) WHERE p.deep_unavailable_sha = $sha "
                        "SET p.deep_unavailable = NULL, p.deep_unavailable_sha = NULL",
                        {"ids": ids, "sha": commit_sha})
        return len(ids)

    def delete_node(self, label: str, key: dict) -> None:
        if not _skip_nul_keys([key], lambda k: (k,), "node delete"):
            return
        key_clause = ", ".join(f"{k}: ${k}" for k in key)
        self._write(f"MATCH (n:{label} {{{key_clause}}}) {detach_delete()}", dict(key))

    def delete_edge(self, rel_type: str, from_label: str, from_key: dict, to_label: str, to_key: dict) -> None:
        if not _skip_nul_keys([(from_key, to_key)], lambda fk_tk: fk_tk, "edge delete"):
            return
        from_params = {f"from_{k}": v for k, v in from_key.items()}
        to_params = {f"to_{k}": v for k, v in to_key.items()}
        from_clause = ", ".join(f"{k}: $from_{k}" for k in from_key)
        to_clause = ", ".join(f"{k}: $to_{k}" for k in to_key)
        invalidate = _member_edge_change(rel_type, from_label, to_label)
        query = (
            f"MATCH (a:{from_label} {{{from_clause}}})-[r:{rel_type}]->(b:{to_label} {{{to_clause}}}) "
            f"{invalidate}DELETE r"
        )
        self._write(query, {**from_params, **to_params})

    def delete_nodes(self, items: list[tuple[str, dict]]) -> None:
        """Batched equivalent of delete_node -- groups by label, one UNWIND-based
        DETACH DELETE per chunk instead of one query per node."""
        by_label: dict[str, list[dict]] = defaultdict(list)
        for label, key in _skip_nul_keys(items, lambda item: (item[1],), "node deletes"):
            by_label[label].append(key)
        for label, keys in by_label.items():
            key_cols = list(keys[0])
            key_clause = ", ".join(f"{k}: row.{k}" for k in key_cols)
            for chunk in _chunked(keys, _WRITE_BATCH_SIZE):
                query = f"UNWIND $rows AS row MATCH (n:{label} {{{key_clause}}}) {detach_delete()}"
                self._write_rows(query, chunk)

    def delete_edges(self, items: list[tuple[str, str, dict, str, dict]]) -> None:
        """Batched equivalent of delete_edge -- groups by (rel_type, from_label,
        to_label), one UNWIND-based DELETE per chunk instead of one query per edge."""
        by_group: dict[tuple[str, str, str], list[tuple[dict, dict]]] = defaultdict(list)
        for rel_type, from_label, from_key, to_label, to_key in _skip_nul_keys(
            items, lambda item: (item[2], item[4]), "edge deletes"
        ):
            by_group[(rel_type, from_label, to_label)].append((from_key, to_key))
        for (rel_type, from_label, to_label), pairs in by_group.items():
            from_cols = list(pairs[0][0])
            to_cols = list(pairs[0][1])
            from_clause = ", ".join(f"{k}: row.from_key.{k}" for k in from_cols)
            to_clause = ", ".join(f"{k}: row.to_key.{k}" for k in to_cols)
            invalidate = _member_edge_change(rel_type, from_label, to_label)
            for chunk in _chunked(pairs, _WRITE_BATCH_SIZE):
                rows = [{"from_key": dict(from_key), "to_key": dict(to_key)} for from_key, to_key in chunk]
                query = (
                    f"UNWIND $rows AS row "
                    f"MATCH (a:{from_label} {{{from_clause}}})-[r:{rel_type}]->(b:{to_label} {{{to_clause}}}) "
                    f"{invalidate}DELETE r"
                )
                self._write_rows(query, rows)

    def read_fingerprints(self, id_prefix: str, node_labels: list[str]) -> tuple[dict[NodeKey, str], dict[EdgeKey, str]]:
        """The live graph's current (key -> fingerprint) for every node/edge (both
        endpoints, for edges) that `id_prefix` owns -- the id itself and every id that
        continues it at a `/` or `.` boundary, never a sibling whose name merely starts
        with it (see _owned_ids) -- the lightweight
        current-state counterpart to a freshly computed target state, for
        graph_sync.compute_delta(). Fetches only `id` and the stored `_fingerprint`
        (see graph_sync.fingerprint()), not full properties -- a node/edge whose
        content hasn't changed since the last sync never needs its full properties
        transferred just to confirm that. Relies on the convention (true for every
        id this project's ingestors emit) that a project's own ids are always
        prefixed by that project's id, and that ingestors don't create edges
        spanning two different projects' nodes.

        `node_labels` (a project's own NODE_SCHEMAS labels) is required, not
        discovered, because of how this is queried -- see _SUBGRAPH_QUERY_TIMEOUT_MS.

        Issues one query per (label, node-or-edge) pair concurrently -- these
        reads are all independent and nothing writes to the graph in between, so
        there's no correctness reason to serialize them (see
        _SUBGRAPH_READ_WORKERS)."""
        if not node_labels:
            return {}, {}
        workers = min(len(node_labels) * 2, _SUBGRAPH_READ_WORKERS)
        node_fingerprints: dict[NodeKey, str] = {}
        edge_fingerprints: dict[EdgeKey, str] = {}
        with phase("read_fingerprints"), ThreadPoolExecutor(max_workers=workers) as pool:
            node_futures = [pool.submit(self._read_node_fingerprints, label, id_prefix) for label in node_labels]
            edge_futures = [pool.submit(self._read_edge_fingerprints, label, id_prefix) for label in node_labels]
            for future in node_futures:
                node_fingerprints.update(future.result())
            for future in edge_futures:
                edge_fingerprints.update(future.result())
            theirs = self._nested_projects(id_prefix)  # after every read has its rows -- see there
        if theirs:
            node_fingerprints = {
                k: fp for k, fp in node_fingerprints.items() if not _owned_by(dict(k[1])["id"], theirs)
            }
            edge_fingerprints = {
                k: fp for k, fp in edge_fingerprints.items()
                if not (_owned_by(dict(k[2])["id"], theirs) or _owned_by(dict(k[4])["id"], theirs))
            }
        return node_fingerprints, edge_fingerprints

    def _nested_projects(self, id_prefix: str) -> tuple[str, ...]:
        """Ids of the OTHER projects whose name continues `id_prefix` at a boundary --
        `Acme.Core.Tests` next to `Acme.Core`, or `csharp://Sol/Core` (a project in solution `Sol`)
        next to a project that is itself named `Sol`. Every id of such a project matches
        _owned_ids, shaped just like this project's own `<proj>.class.x` / `<proj>/file/...`; only
        its Project node tells the two apart. What it owns is left out of the reads (so never
        diffed away as this project's leftovers) -- where an id could be either's, it stays.

        read_fingerprints looks this up once, AFTER every read has its rows: a language ingestor's
        sync writes its Project node before its other nodes, so a project another session creates in
        the meantime is already visible here by the time any of its rows could have been read. The
        compose, k8s, terraform, helm, kustomize and ci ingestors write it last, so a brand-new
        project of theirs can still have its first batch read as leftovers."""
        owned = _owned_ids(id_prefix)
        rows = self._graph.ro_query(
            "MATCH (p:Project) WHERE p.id STARTS WITH $sub OR p.id STARTS WITH $dot RETURN p.id",
            {"sub": owned["sub"], "dot": owned["dot"]},
        ).result_set
        return tuple(row[0] for row in rows)

    def _read_node_fingerprints(self, label: str, id_prefix: str) -> dict[NodeKey, str]:
        rows = self._graph.ro_query(
            _node_fingerprint_query(label), _owned_ids(id_prefix), timeout=_SUBGRAPH_QUERY_TIMEOUT_MS
        ).result_set
        return {node_key(GraphNode(label, {"id": node_id}, {})): fp for node_id, fp in rows}

    def _read_edge_fingerprints(self, from_label: str, id_prefix: str) -> dict[EdgeKey, str]:
        """Every outgoing edge's key -> fingerprint from a node labeled `from_label`
        whose id has this project's prefix -- iterating over every one of the
        project's own labels as `from_label` in read_fingerprints() above therefore
        covers every edge the project owns exactly once, since every node this
        project ever creates has exactly one of those labels."""
        rows = self._graph.ro_query(
            _edge_fingerprint_query(from_label),
            _owned_ids(id_prefix),
            timeout=_SUBGRAPH_QUERY_TIMEOUT_MS,
        ).result_set
        return {
            edge_key(GraphEdge(rel_type, from_label, {"id": from_id}, to_label, {"id": to_id}, {})): fp
            for rel_type, to_label, from_id, to_id, fp in rows
        }

    def apply_delta(self, delta: GraphDelta) -> None:
        # The node carrying SYNC_MARKER is what the next sync short-circuits on (see
        # graph_sync.SYNC_MARKER): its stamp is cleared before anything else is written, and the
        # node is merged whole -- stamp included -- only once the rest of the delta is applied.
        markers = [n for n in delta.nodes_to_upsert if SYNC_MARKER in n.properties]
        with phase("write"):
            if markers:
                self.merge_nodes([unstamped(n) for n in markers])
            if delta.nodes_to_upsert:
                # Content-changed nodes keep their now-stale embedding through the merge (it isn't in
                # the ingestor's property set) -- clear it so the worker re-embeds. New nodes have none.
                stale = [(n.label, n.key["id"]) for n in delta.nodes_to_upsert]
                try:
                    self.merge_nodes([n for n in delta.nodes_to_upsert if SYNC_MARKER not in n.properties])
                except BaseException:
                    # Partial (split-retry) merge committed some nodes before raising: clear their
                    # stale embeddings best-effort (don't mask the original error), then re-raise (#857).
                    self._invalidate_embeddings_best_effort(stale)
                    raise
                else:
                    # Success: clear stale embeddings and let a failure here SURFACE, else a committed
                    # new fingerprint keeps an old vector the next (unchanged-fingerprint) sync never refreshes.
                    self.invalidate_embeddings(stale)
            if delta.edges_to_upsert:
                self.merge_edges(delta.edges_to_upsert)
            if delta.edges_to_remove:
                self.delete_edges(delta.edges_to_remove)
            if delta.nodes_to_remove:
                self.delete_nodes(delta.nodes_to_remove)
            if markers:
                self.merge_nodes(markers)

    # -- embeddings (semantic search) -------------------------------------------------------
    #
    # An embedded node carries the shared `embedding` vector property plus a shared marker label
    # (default `Embeddable`) so ONE vector index + ONE KNN query span every node kind
    # (Function/Method/Class/File/...). The presence of the `embedding` property is itself the
    # "already embedded?" state -- no per-node model/dim/hash bookkeeping (see
    # core/embeddings/embedder.py). vectors are written as FalkorDB `vecf32(...)` values.

    SHARED_EMBEDDING_LABEL = "Embeddable"
    EMBEDDING_PROPERTY = "embedding"
    FULLTEXT_PROPERTIES = ("name", "doc")  # fields the lexical (full-text) ranker indexes

    def write_embeddings(
        self,
        items: list[tuple[str, str, list[float], str | None]],
        *,
        member_revisions: dict[tuple[str, str], int] | None = None,
    ) -> int:
        """Attach vectors to existing nodes. `items` is (kind_label, node_id, vector, fingerprint)
        tuples; each node is matched by its own kind label + id (index-backed) and gains the shared
        marker label + `embedding` property. Grouped by kind label and batched (Cypher can't
        parametrize a label), one UNWIND write per chunk.

        The write is **guarded by the content fingerprint** observed when the document was built:
        `coalesce(n._fingerprint,'') = row.fp`. If the node's content changed in between -- e.g. a
        concurrent resync re-merged it (new `_fingerprint`) and cleared its embedding -- the match
        fails and the now-stale vector is dropped rather than marking the node done, so it stays
        pending for the next pass. (Nodes written without a fingerprint, e.g. in tests, compare
        '' = '' and still take the vector.) For type and container documents, also check the
        membership revision captured before gathering edges, so a vector computed during a
        membership change stays pending.
        Return the number of accepted writes."""
        written = 0
        member_revisions = member_revisions or {}
        by_label: dict[str, list[tuple[str, list[float], str | None]]] = defaultdict(list)
        for kind_label, node_id, vector, fp in _skip_nul_keys(
            items, lambda item: ({"id": item[1]},), "embeddings"
        ):
            by_label[kind_label].append((node_id, vector, fp))
        for kind_label, group in by_label.items():
            for chunk in _chunked(group, _WRITE_BATCH_SIZE):
                # Only the short strings go through _replace_nul (fp is a hex digest in practice, but
                # this is a public method); the vectors are floats, so the write below skips the walk.
                rows = [
                    {"id": nid, "vec": list(vec), "fp": _replace_nul(fp or "")} for nid, vec, fp in chunk
                ]
                member_guard = ""
                revs = [member_revisions.get((kind_label, row["id"])) for row in rows]
                if any(rev is not None for rev in revs):  # type/container rows: -1 = no revision captured, skip the check
                    for row, rev in zip(rows, revs):
                        row["rev"] = -1 if rev is None else rev
                    member_guard = "AND (row.rev = -1 OR coalesce(n._embedding_member_rev, 0) = row.rev) "
                query = (
                    f"UNWIND $rows AS row MATCH (n:{kind_label} {{id: row.id}}) "
                    "WHERE coalesce(n._fingerprint, '') = row.fp "
                    f"{member_guard}SET n:{self.SHARED_EMBEDDING_LABEL}, n.{self.EMBEDDING_PROPERTY} = vecf32(row.vec) "
                    "RETURN count(n)"
                )
                # No NUL can be left in these rows (NUL ids skipped above, fp replaced just above), so
                # skip the walk over the vectors (~60ms per 500x768d batch otherwise).
                written += self._write_rows(query, rows, replace_nul=False)
        return written

    def clear_embeddings(self, items: list[tuple[str, str]]) -> None:
        """Remove the vector + marker label from nodes so the embed worker re-embeds them -- used
        when an incremental resync changes a node's content. `items` is (kind_label, node_id)
        pairs. Grouped by label + batched."""
        by_label: dict[str, list[str]] = defaultdict(list)
        # A NUL id was never stored (see _key_has_nul); sent through _write it would become U+FFFD and
        # clear the embedding of a different node whose id holds that character.
        for kind_label, node_id in _skip_nul_keys(items, lambda item: ({"id": item[1]},), "embedding clears"):
            by_label[kind_label].append(node_id)
        for kind_label, ids in by_label.items():
            for chunk in _chunked(ids, _WRITE_BATCH_SIZE):
                query = (
                    f"UNWIND $ids AS id MATCH (n:{kind_label} {{id: id}}) "
                    f"REMOVE n:{self.SHARED_EMBEDDING_LABEL}, n.{self.EMBEDDING_PROPERTY}"
                )
                self._write_rows(query, chunk, param="ids")

    def clear_all_embeddings(self) -> None:
        """Remove every vector + the shared marker label from the graph -- the data half of a model
        switch (pair with drop_vector_index, which removes the index half). The embed worker then
        recomputes every node from scratch under the new model's dimension. The graph's record of
        which model made its vectors goes too."""
        self._write(
            f"MATCH (n:{self.SHARED_EMBEDDING_LABEL}) "
            f"REMOVE n:{self.SHARED_EMBEDDING_LABEL}, n.{self.EMBEDDING_PROPERTY}"
        )
        self._write("MATCH (p:Project) WHERE p._embed_model IS NOT NULL REMOVE p._embed_model")

    def vector_index_dim(self) -> int | None:
        """The vector size the graph's embedding index was built for, or None when it has no
        vector index (or no graph key yet). Lets a caller check a model against a graph that was
        embedded before graphs recorded their model."""
        try:
            rows = self.ro_query(
                "CALL db.indexes() YIELD label, types, options, entitytype "
                "WHERE label = $label AND entitytype = 'NODE' RETURN types, options",
                {"label": self.SHARED_EMBEDDING_LABEL},
            ).result_set
        except ResponseError as exc:
            # Only a never-written graph key means "no index". Any other error (a server-side
            # timeout) must not pass for an empty graph: the model check would then let another
            # model's vectors in.
            if "empty key" in str(exc):
                return None
            raise
        for types, options in rows:
            if "VECTOR" in (types or {}).get(self.EMBEDDING_PROPERTY, ()):
                dim = ((options or {}).get(self.EMBEDDING_PROPERTY) or {}).get("dimension")
                return int(dim) if dim is not None else None
        return None

    def stored_vector_dim(self) -> int | None:
        """The size of a vector already stored in the graph, or None when it holds none. One
        label-scoped read that stops at the first embedded node, so it's cheap even on a big graph.
        Lets the embed worker build a missing vector index over vectors an interrupted run wrote."""
        try:
            rows = self.ro_query(
                f"MATCH (n:{self.SHARED_EMBEDDING_LABEL}) WHERE n.{self.EMBEDDING_PROPERTY} IS NOT NULL "
                f"RETURN n.{self.EMBEDDING_PROPERTY} LIMIT 1"
            ).result_set
        except ResponseError as exc:
            if "empty key" in str(exc):  # a never-written graph; any other error is re-raised (see above)
                return None
            raise
        return len(rows[0][0]) if rows and rows[0][0] is not None else None

    def recorded_embed_models(self) -> set[str]:
        """The embedding model(s) the graph's vectors were made with, as recorded on its :Project
        nodes when they were embedded (`stamp_embed_model`). Empty for a graph embedded before
        graphs carried the record, or never embedded."""
        try:
            rows = self.ro_query(
                "MATCH (p:Project) WHERE p._embed_model IS NOT NULL RETURN DISTINCT p._embed_model"
            ).result_set
        except ResponseError as exc:
            if "empty key" in str(exc):  # a never-written graph; any other error is re-raised (see above)
                return set()
            raise
        return {r[0] for r in rows if isinstance(r[0], str) and r[0]}

    def stamp_embed_model(self, model_id: str) -> None:
        """Record on every :Project in the graph which model made its vectors. The vector index is
        shared by every project in the graph, so the record is graph-wide."""
        self._write("MATCH (p:Project) SET p._embed_model = $m", {"m": model_id})

    def invalidate_embeddings(self, items) -> None:
        """Clear embeddings for the embeddable nodes among `items` ((kind_label, node_id) pairs).
        Called by the sync paths when a node's content (`source`/`doc`) changed: merging the new
        properties leaves the worker-written `embedding` in place (it isn't in the ingestor's
        property set), so it would go stale -- clearing it re-queues the node for the embed worker.
        Non-embeddable labels are skipped; a node with no embedding is a harmless no-op."""
        from auryn.core.embeddings.documents import EMBEDDABLE_LABELS

        pairs = [(label, node_id) for label, node_id in items if label in EMBEDDABLE_LABELS]
        if pairs:
            self.clear_embeddings(pairs)

    def _invalidate_embeddings_best_effort(self, items) -> None:
        """invalidate_embeddings for a `finally` clause: it runs while another exception may already
        be propagating (a partial/split write that failed), so its own failure is logged, not raised
        -- re-raising here would mask the original write error (#857 review)."""
        try:
            self.invalidate_embeddings(items)
        except Exception:  # noqa: BLE001
            logger.warning("Clearing stale embeddings after a write failure did not complete; the "
                           "embed worker may keep a stale vector until the node next changes", exc_info=True)

    def knn_search(
        self, query_vec: list[float], k: int, *, return_properties: tuple[str, ...] = ()
    ) -> list[dict]:
        """K nearest embedded nodes to `query_vec`, nearest first. Returns one dict per hit with
        `id`, `kind` (the node's real label, not the shared marker), `score` (cosine distance --
        smaller is closer), and any `return_properties` projected from the node. Read-only; returns
        [] cleanly if no vector index exists yet (embeddings still building)."""
        proj = "".join(f", n.{p} AS {p}" for p in return_properties)
        query = (
            f"CALL db.idx.vector.queryNodes('{self.SHARED_EMBEDDING_LABEL}', "
            f"'{self.EMBEDDING_PROPERTY}', $k, vecf32($q)) YIELD node AS n, score "
            f"RETURN n.id AS id, {semantic_label('n')} AS kind, "
            f"score{proj} ORDER BY score"
        )
        try:
            result = self._graph.ro_query(query, {"k": k, "q": list(query_vec)})
        except ResponseError:
            return []  # no vector index yet -> semantic search unavailable, degrade to empty
        columns = [name for _, name in result.header]
        return [dict(zip(columns, row)) for row in result.result_set]

    def fulltext_index_status(self) -> str | None:
        """The full-text (lexical) index's `db.indexes()` status (e.g. OPERATIONAL), or None when
        the graph has no full-text index -- or no graph key at all yet."""
        try:
            rows = self.ro_query(
                "CALL db.indexes() YIELD label, types, entitytype, status "
                "WHERE label = $label AND entitytype = 'NODE' RETURN types, status",
                {"label": self.SHARED_EMBEDDING_LABEL},
            ).result_set
        except ResponseError as e:
            if "empty" in str(e).lower():  # no graph key yet (same test as _read_catalog)
                return None
            raise
        for types, status in rows:
            if any("FULLTEXT" in types.get(prop, ()) for prop in self.FULLTEXT_PROPERTIES):
                return status
        return None

    def fulltext_search(
        self, query: str, k: int, *, return_properties: tuple[str, ...] = (),
        raise_on_error: bool = False,
    ) -> list[dict]:
        """Top-k embedded nodes by lexical (BM25) relevance to `query` -- the keyword half of
        hybrid retrieval. The query is reduced to content tokens (see `_fulltext_tokens`) and
        OR-joined, so a natural-language phrase matches on any term (FalkorDB's default AND would
        over-filter). The index keeps an identifier as one word, so for a query written in up to
        `_NAME_QUERY_WORDS` words names are also searched inside: `strip ansi` finds `strip_ansi`,
        `lazy` finds `LazyFile` (see _words_in_name). A name must hold two of the words that aren't
        stopwords, or the only one; one that holds two of four only fills an answer short of `k`. The
        engine picks the names, over its index's word list, and they are matched and ranked here:
        nothing more is stored. Same result shape as `knn_search` (`id`,
        `kind`, `score`, projected props), best-first (`score` is relevance -- higher is better,
        opposite of the vector distance).
        Returns [] on an empty token set. Errors are treated as empty results by default so
        hybrid retrieval can fall back to the vector index."""
        tokens = _fulltext_tokens(query)
        if not tokens:
            return []
        ft_query = "|".join(tokens)  # OR semantics for recall; tokens are sanitized to be operator-safe
        proj = "".join(f", n.{p} AS {p}" for p in return_properties)
        call = f"CALL db.idx.fulltext.queryNodes('{self.SHARED_EMBEDDING_LABEL}', $q) YIELD node AS n, score "
        ret = f"RETURN n.id AS id, {semantic_label('n')} AS kind, score{proj}"

        def rows(cypher: str, params: dict) -> list[dict]:
            result = self._graph.ro_query(cypher, params)
            columns = [name for _, name in result.header]
            return [dict(zip(columns, row)) for row in result.result_set]

        try:
            hits = rows(f"{call}{ret} ORDER BY score DESC LIMIT $k", {"q": ft_query, "k": k})
        except ResponseError:
            if raise_on_error:
                raise
            return []
        written = re.findall(r"[a-z0-9_]+", query.lower())
        words = [w for w in dict.fromkeys(t.strip("_") for t in tokens) if len(w) >= 2]
        # A `*word*` reads the index's whole word list, so only as many as it takes are searched for: a
        # name holding two of the words holds one of all but one. Two letters are inside too many names.
        probes = sorted((w for w in words if len(w) >= 3), key=len, reverse=True)[:max(1, len(words) - 1)]
        if not probes or len(written) > _NAME_QUERY_WORDS:
            return hits
        whole = "_".join(written), "".join(written)
        named = []
        try:
            for c in rows(f"{call}RETURN id(n) AS node, n.name AS name, score ORDER BY score DESC, size(n.name) LIMIT $max",
                          {"q": "@name:(" + "|".join(f"*{p}*" for p in probes) + ")", "max": _NAME_CANDIDATES}):
                held, low = _words_in_name(c["name"], words), c["name"].lower()
                scored = sum(w in probes for w in held)
                if not scored or len(held) < min(len(words), 2):
                    continue
                # the name is the query, or is but for underscores; holds two thirds of the words; or fewer
                tier = (0 if low in whole else 1 if low.replace("_", "") == whole[1].replace("_", "")
                        else 2 if 3 * len(held) >= 2 * len(words) else 3)
                # the score is of the words searched for: the others count the same
                named.append((tier, -c["score"] * len(held) / scored, len(low), c["node"]))
            best = [[node, tier, -score] for tier, score, _, node in sorted(named)[:k]]
            # by UNWIND, which seeks each id: `id(n) IN $ids` scans every node
            named = rows(f"UNWIND $best AS b MATCH (n) WHERE id(n) = b[0] WITH n, b[2] AS score, b[1] AS tier {ret}, tier",
                         {"best": best}) if best else []
        except ResponseError as e:
            # an engine without `*word*` queries has a syntax error: whole words only. Any other error is
            # raised only when there is no whole-word hit to answer with, so it never reads as "no match"
            if raise_on_error and not hits and "syntax error" not in str(e).lower():
                raise
            return hits
        found: dict[str, dict] = {}
        for h in sorted(named + hits, key=lambda h: (h.pop("tier", 2), -h["score"])):
            found.setdefault(h["id"], h)
        return list(found.values())[:k]
