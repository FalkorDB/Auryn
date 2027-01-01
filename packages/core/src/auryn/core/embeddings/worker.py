"""Compute embeddings for the graph's callables and named types, then index them.

`embed_graph` scans for embeddable, source-bearing nodes that don't yet have an `embedding`,
builds each one's document (`documents.build_document`), embeds them in batches with the
configured `Embedder`, and writes the vectors. It then ensures the vector index exists:

- **First run** -> every vector is written and the index is created once at the end.
  Compute-then-index is far cheaper than maintaining an HNSW index through a bulk load.
- **Later runs** -> the index already exists (create is a no-op), so newly written / re-embedded
  nodes are indexed as they're written.

The work queue is implicit: a node needs embedding iff it has content (`source`/`doc`, or -- for
a container -- child symbols) but no `embedding` property. An incremental resync that changes a
node's content clears its embedding (`GraphWriter.invalidate_embeddings`), so it re-appears in the
queue -- no per-node model/dim/hash bookkeeping (see `embedder.py`).

What gets embedded:
- **Callables** (Function/Method) -- `doc` + `source`, directly from the node.
- **Named types** (Class/Struct/Interface/...) -- `doc` + declaration header, enriched with member
  signatures gathered from the graph (HAS_METHOD/HAS_FIELD/HAS_PROPERTY children).
- **Containers** (File/Module/Package/Namespace) -- a synthesized symbol inventory (the names of
  the callables/types they contain, via outgoing HAS_* / incoming DEFINED_IN). Best-effort and
  language-shape-dependent: a container is embedded only when that traversal yields symbols (or it
  has a doc), so bare/empty containers are skipped.
"""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from dataclasses import dataclass

from auryn.core.embeddings.documents import (
    CALLABLE_LABELS,
    CONTAINER_LABELS,
    MAX_CHARS,
    MAX_TOKENS,
    TYPE_LABELS,
    TYPE_MEMBER_RELATIONS,
    build_document,
    estimate_tokens,
)
from auryn.core.embeddings.embedder import Embedder, get_embedder
from auryn.core.graph_client import GraphWriter

logger = logging.getLogger(__name__)

# Nodes that store `source`/`doc` directly. Sorted for deterministic scan order.
_SOURCE_BEARING_LABELS = tuple(sorted(CALLABLE_LABELS | TYPE_LABELS))
_CONTAINER_SCAN_LABELS = tuple(sorted(CONTAINER_LABELS))
# Child labels a container's symbol inventory pulls in (callables + named types).
_MEMBER_KINDS = sorted(CALLABLE_LABELS | TYPE_LABELS)

_DEFAULT_BATCH = 128
"""Upper bound on documents per model call (a count cap). The ACTUAL batch is also bounded by
memory via `_memory_aware_batches` below, so this only caps the short-document case."""


def _token_counter(embedder: "Embedder"):
    """The embedder's exact token count as a `text -> int` callable (#882), or None when it has no
    local tokenizer (an HTTP API, a fastembed without a token-count API). With None, documents keep
    the character cap (`MAX_CHARS`) exactly as before and batches are sized by the chars -> tokens
    estimate, so a tokenizer-less embedder's documents -- and so its vectors -- are unchanged. The
    one probe call initializes a local model, which the embedding that follows needs anyway."""
    counter = getattr(embedder, "count_tokens", None)
    if not callable(counter) or counter("") is None:
        return None

    def count(text: str) -> int:
        return int(counter(text))
    return count


def _env_budget(name: str) -> int:
    try:
        return max(0, int(os.environ.get(name, "") or 0))
    except ValueError:
        return 0


def _batch_token_budget() -> int:
    """Ceiling on `len(batch) * longest_doc_tokens**2` per model call. fastembed pads a batch to its
    longest encoding and transformer attention is quadratic in the padded length, so one token-dense
    document in a large batch can allocate tens or hundreds of GB (issue #835: a 217 GB fused-MatMul
    alloc). Bounding batch*tokens^2 caps that quadratic term by the real cost driver, not chars.

    The measured cost is ~300 bytes/token^2 for jina-v2-base-code via fastembed (#855). The DEFAULT is
    MAX_TOKENS**2, so a whole batch never costs more memory than a single longest document (~2.8 GB =
    ~1.3 GB baseline + ~1.5 GB attention at MAX_TOKENS=2,200) -- short documents still batch together
    up to that same ceiling. Overrides:
    - AURYN_EMBED_BATCH_BUDGET keeps its historical chars^2 units (clamped up to >= MAX_CHARS**2) and
      is converted to token^2 at the MAX_CHARS -> MAX_TOKENS ratio, so existing configured values
      retain their prior batch ceiling.
    - AURYN_EMBED_BATCH_TOKEN_BUDGET sets token^2 directly (clamped up to >= MAX_TOKENS**2); it wins
      when both are set."""
    floor = MAX_TOKENS * MAX_TOKENS
    token_override = _env_budget("AURYN_EMBED_BATCH_TOKEN_BUDGET")
    if token_override:
        return max(token_override, floor)
    legacy = _env_budget("AURYN_EMBED_BATCH_BUDGET")
    if legacy:
        # Legacy override was chars^2 with a MAX_CHARS**2 floor; translate at the same scale so a
        # value tuned for the character budget keeps its batch shape under the token budget.
        legacy_floor = MAX_CHARS * MAX_CHARS
        return max(legacy, legacy_floor) * floor // legacy_floor
    return floor


def _doc_tokens(item: tuple) -> int:
    """Tokens of a document tuple: the exact/estimated count carried as its fifth field, falling
    back to the text length for the legacy 4-tuple shape."""
    return item[4] if len(item) > 4 else len(item[2])


def _memory_aware_batches(documents: list, token_budget: int, max_count: int):
    """Yield batches of `documents` (each `(kind, id, doc, fp, tokens)`) so every batch keeps
    `len(batch) * longest_doc_tokens**2 <= token_budget` and `len(batch) <= max_count`. Documents are
    sorted by token length first, so long ones batch TOGETHER instead of padding many short docs up to
    a single long one's length (which is what makes `batch * longest^2` explode). A document on its
    own always fits (the budget is >= MAX_TOKENS**2 and every document is built within MAX_TOKENS)."""
    ordered = sorted(documents, key=_doc_tokens)
    batch: list = []
    longest = 0
    for item in ordered:
        tokens = _doc_tokens(item)
        candidate_longest = max(longest, tokens)
        if batch and ((len(batch) + 1) * candidate_longest * candidate_longest > token_budget
                      or len(batch) >= max_count):
            yield batch
            batch, longest, candidate_longest = [], 0, tokens
        batch.append(item)
        longest = candidate_longest
    if batch:
        yield batch


def _is_allocation_error(exc: BaseException) -> bool:
    """Whether `exc` is an out-of-memory / allocation failure worth retrying at a smaller batch.
    MemoryError always; otherwise ONNX Runtime surfaces an over-allocation as a RuntimeError (or an
    onnxruntime-specific type) whose message names the allocation -- so match the message. A smaller
    batch can't fix an ImportError (fastembed's lazy install), a programming error, or bad input, so
    those must NOT be retried."""
    if isinstance(exc, MemoryError):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(s in text for s in ("alloc", "out of memory", "oom", "onnxruntimeerror"))


def _embed_batch(embedder: "Embedder", docs: list) -> list:
    """`embedder.embed` for one batch, halving on an ALLOCATION failure and retrying each half (down
    to a single document, then re-raising). Only out-of-memory failures are retried -- an ImportError
    from fastembed's lazy install, a programming error, or bad input won't improve with a smaller
    batch and is propagated immediately (no repeating a failing install log2(batch) times). The retry
    recursion runs OUTSIDE the except block, so the failed call's frame -- and any large buffers it
    still references -- is released before the smaller retry; the point is to reduce memory pressure,
    not keep the over-allocation alive underneath it."""
    try:
        return embedder.embed([doc for _, _, doc, *_ in docs])
    except Exception as exc:  # noqa: BLE001 -- allocation failures aren't a single fixed exception type
        if len(docs) <= 1 or not _is_allocation_error(exc):
            raise
        # Keep the message TEXT, not the exception: its traceback would pin the failed embed frame's
        # locals (the big batch) alive through the retry, defeating the release described above.
        failure = f"{type(exc).__name__}: {exc}"
    mid = len(docs) // 2
    logger.warning("Embedding a batch of %d over-allocated (%s); halving to %d/%d and retrying",
                   len(docs), failure, mid, len(docs) - mid)
    return _embed_batch(embedder, docs[:mid]) + _embed_batch(embedder, docs[mid:])

_ID_CHUNK = 1000
"""Ids per `WHERE id IN $ids` member-gathering query -- keeps a single request's parameter list
bounded regardless of how many types/containers are pending."""


class EmbedModelMismatch(RuntimeError):
    """The graph's vectors were made by another model (or have another size) than the embedder at
    hand. Adding vectors would mix two vector spaces in one index, so nothing is written; the fix is
    `auryn embed --reembed` (rebuild with the new model) or switching back to the graph's model."""


def model_conflict(writer: GraphWriter, embedder: Embedder, *, stored_dim: int | None = None) -> str | None:
    """Why `writer`'s graph can't take (or be searched with) `embedder`'s vectors, or None when it
    can. Three cases: the graph records another model; its vector index has another size (a graph
    embedded before graphs recorded their model); or it holds unrecorded vectors and `embedder` is
    an embedding API -- vectors from before the record were always made by a local model, and two
    models of the same size (jina and nomic are both 768) still don't share a vector space.

    `stored_dim` stands in for the index's size when the graph has vectors but no index yet (the
    size of one stored vector), so a caller about to build that index applies the same checks."""
    others = sorted(writer.recorded_embed_models() - {embedder.model_id})
    if others:
        return f"was embedded with {', '.join(others)}"
    index_dim = writer.vector_index_dim() or stored_dim
    if not index_dim:
        return None
    dim = embedder.dim
    if dim and index_dim != dim:
        return f"holds {index_dim}-dimension vectors, but {embedder.model_id} makes {dim}-dimension ones"
    if not writer.recorded_embed_models() and getattr(embedder, "endpoint", None) is not None:
        return "was embedded with a local model"
    return None


def check_compatible(writer: GraphWriter, embedder: Embedder) -> None:
    """Raise EmbedModelMismatch when `writer`'s graph can't take `embedder`'s vectors (see
    model_conflict)."""
    conflict = model_conflict(writer, embedder)
    if conflict:
        raise _mismatch(writer, embedder, conflict)


def _mismatch(writer: GraphWriter, embedder: Embedder, conflict: str) -> EmbedModelMismatch:
    graph = getattr(getattr(writer, "_graph", None), "_name", None) or "this graph"
    return EmbedModelMismatch(
        f"graph {graph!r} {conflict}, but the embedder is set to {embedder.model_id}. "
        f"Run `auryn embed --graph-name {graph} --reembed` to rebuild it with {embedder.model_id}, "
        f"or switch back to the graph's model."
    )


@dataclass
class EmbedStats:
    scanned: int = 0  # nodes found pending (had content, no embedding)
    embedded: int = 0  # vectors actually written (scanned minus any with an empty document)
    model_id: str = ""
    dim: int = 0
    index_ready: bool = False
    # A run that embedded nothing but built the missing index over vectors already stored (see
    # embed_graph); lets the caller tell "created, still building" from "unchanged".
    index_created: bool = False

    def to_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "embedded": self.embedded,
            "model_id": self.model_id,
            "dim": self.dim,
            "index_ready": self.index_ready,
            "index_created": self.index_created,
        }


def _chunked(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _scan_pending(writer: GraphWriter, labels: tuple[str, ...]) -> list[tuple[str, str, dict]]:
    """(kind_label, node_id, props) for every embeddable node with content but no embedding yet.
    One index-backed query per label; only the properties the document assembler needs are
    fetched (not full nodes)."""
    pending: list[tuple[str, str, dict]] = []
    for label in labels:
        query = (
            f"MATCH (n:{label}) "
            "WHERE n.embedding IS NULL AND (coalesce(n.source, '') <> '' OR coalesce(n.doc, '') <> '') "
            "RETURN n.id, n.name, n.qualified_name, n.doc, n.source, n._fingerprint, coalesce(n._embedding_member_rev, 0)"
        )
        for node_id, name, qname, doc, source, fp, rev in writer.ro_query(query).result_set:
            pending.append(
                (label, node_id,
                 {"name": name, "qualified_name": qname, "doc": doc, "source": source,
                  "_fingerprint": fp, "_embedding_member_rev": rev})
            )
    return pending


def _scan_pending_containers(writer: GraphWriter, labels: tuple[str, ...]) -> list[tuple[str, str, dict]]:
    """(kind_label, node_id, props) for every container node (File/Module/Package/...) without an
    embedding yet. Containers store no `source`, so the filter is just embedding-absence; whether
    a container is worth embedding is decided later, once its symbol inventory is gathered."""
    pending: list[tuple[str, str, dict]] = []
    for label in labels:
        query = (
            f"MATCH (c:{label}) WHERE c.embedding IS NULL "
            "RETURN c.id, c.name, c.qualified_name, c.doc, c._fingerprint, coalesce(c._embedding_member_rev, 0)"
        )
        for node_id, name, qname, doc, fp, rev in writer.ro_query(query).result_set:
            pending.append((label, node_id,
                            {"name": name, "qualified_name": qname, "doc": doc, "source": "",
                             "_fingerprint": fp, "_embedding_member_rev": rev}))
    return pending


def _gather_type_members(writer: GraphWriter, pending: list[tuple[str, str, dict]]) -> dict[str, list[str]]:
    """Member signatures per type id, for enriching a type's document beyond its declaration
    header: the `signature` (falling back to `name`) of each HAS_METHOD/HAS_FIELD/HAS_PROPERTY
    child. Batched by label + id chunk so it's index-backed, not a scan."""
    ids_by_label: dict[str, list[str]] = defaultdict(list)
    for label, node_id, _ in pending:
        if label in TYPE_LABELS:
            ids_by_label[label].append(node_id)
    out: dict[str, list[str]] = {}
    for label, ids in ids_by_label.items():
        for chunk in _chunked(ids, _ID_CHUNK):
            rows = writer.ro_query(
                f"MATCH (t:{label})-[:{'|'.join(TYPE_MEMBER_RELATIONS)}]->(m) WHERE t.id IN $ids "
                "RETURN t.id, collect(coalesce(m.signature, m.name))",
                {"ids": chunk},
            ).result_set
            for tid, sigs in rows:
                vals = [s for s in sigs if s]
                if vals:
                    out[tid] = vals
            # Member names a type stores on itself, having no member nodes: an enum's values (C, C++,
            # TypeScript) or a Lean inductive's constructors. Its declaration header is often only the first
            # line, which leaves them out.
            for tid, names in writer.ro_query(
                f"MATCH (t:{label}) WHERE t.id IN $ids AND t.members IS NOT NULL RETURN t.id, t.members",
                {"ids": chunk},
            ).result_set:
                vals = [str(n) for n in (names if isinstance(names, list) else []) if n]
                if vals:
                    out[tid] = out.get(tid, []) + [v for v in vals if v not in out.get(tid, [])]
    return out


def _gather_container_members(writer: GraphWriter, containers: list[tuple[str, str, dict]]) -> dict[str, list[str]]:
    """Symbol inventory per container id: the names of the callables/types it contains -- via any
    outgoing edge to a callable/type-labeled node (HAS_FUNCTION/HAS_TYPE/... across
    languages) and via incoming DEFINED_IN (types/functions that declare themselves in a File).
    `any(l IN labels(x) ...)` (not `labels(x)[0]`) so an already-embedded child -- which also
    carries the shared marker label -- is still recognised."""
    ids_by_label: dict[str, list[str]] = defaultdict(list)
    for label, node_id, _ in containers:
        ids_by_label[label].append(node_id)
    out: dict[str, list[str]] = defaultdict(list)
    for label, ids in ids_by_label.items():
        for chunk in _chunked(ids, _ID_CHUNK):
            for cid, names in writer.ro_query(
                f"MATCH (c:{label})-->(x) WHERE c.id IN $ids AND x.name IS NOT NULL "
                "AND any(l IN labels(x) WHERE l IN $kinds) "
                "RETURN c.id, collect(DISTINCT x.name)",
                {"ids": chunk, "kinds": _MEMBER_KINDS},
            ).result_set:
                out[cid].extend(n for n in names if n)
            for cid, names in writer.ro_query(
                f"MATCH (x)-[:DEFINED_IN]->(c:{label}) WHERE c.id IN $ids AND x.name IS NOT NULL "
                "RETURN c.id, collect(DISTINCT x.name)",
                {"ids": chunk},
            ).result_set:
                out[cid].extend(n for n in names if n)
    return {cid: list(dict.fromkeys(names)) for cid, names in out.items()}  # dedup, keep order


def embed_graph(
    writer: GraphWriter,
    embedder: Embedder | None = None,
    *,
    batch_size: int = _DEFAULT_BATCH,
) -> EmbedStats:
    """Embed every pending callable/type/container node and (re)ensure the vector index.
    Idempotent: a second run with no new/changed content embeds nothing. Returns EmbedStats."""
    embedder = embedder or get_embedder()
    # Never mix two models' vectors in one index: check before the first write. A known-dimension
    # embedder is checked up front, before token counting may initialize its model/tokenizer; an
    # embedder that learns its size from the first answer (an API without a configured dim) is
    # checked once it has. A run with nothing to embed is checked too, so `auryn embed` under
    # another model says the graph's vectors don't match instead of reporting a clean no-op.
    checked = False
    if embedder.dim:
        check_compatible(writer, embedder)
        checked = True
    pending = _scan_pending(writer, _SOURCE_BEARING_LABELS)
    containers = _scan_pending_containers(writer, _CONTAINER_SCAN_LABELS)

    # Enrich types (member signatures) and containers (symbol inventory) with graph context.
    member_revisions = {
        (label, node_id): props["_embedding_member_rev"]
        for label, node_id, props in pending if label in TYPE_LABELS
    }
    member_revisions.update({
        (label, node_id): props["_embedding_member_rev"]
        for label, node_id, props in containers
    })
    members = _gather_type_members(writer, pending)
    members.update(_gather_container_members(writer, containers))
    # A bare container (no member inventory and no doc) is never embedded; filter it out before
    # probing the embedder's tokenizer so a run with only bare containers stays a model-free no-op.
    eligible_containers = [
        (kind_label, node_id, props)
        for kind_label, node_id, props in containers
        if members.get(node_id) or (props.get("doc") or "").strip()
    ]

    # Token-exact document and batch budgeting (#882): trim each document to the embedder's own
    # token budget and carry its real token count into the batcher, so attention memory tracks
    # tokens rather than chars (dense CJK text can be ~3x the tokens per char the old char cap
    # assumed). An embedder without a tokenizer keeps the character cap, and its batches are sized
    # by the chars -> tokens estimate. Probed only when there is something to embed, so a no-op run
    # never loads a model.
    count_tokens = _token_counter(embedder) if (pending or eligible_containers) else None
    measure = count_tokens or estimate_tokens

    # (kind_label, node_id, document text, content fingerprint observed at scan time, tokens). The
    # fingerprint rides along so the write can drop a vector whose node changed underneath it.
    documents: list[tuple[str, str, str, str | None, int]] = []
    for kind_label, node_id, props in pending:
        document = build_document(kind_label, props, members=members.get(node_id), node_id=node_id,
                                  count_tokens=count_tokens)
        if document:
            documents.append((kind_label, node_id, document, props.get("_fingerprint"),
                              measure(document)))
    for kind_label, node_id, props in eligible_containers:
        mem = members.get(node_id)
        document = build_document(kind_label, props, members=mem, count_tokens=count_tokens)
        if document:
            documents.append((kind_label, node_id, document, props.get("_fingerprint"),
                              measure(document)))

    scanned = len(pending) + len(containers)
    logger.info(
        "Embedding %d node(s) (%d scanned) with %s (dim=%d)",
        len(documents), scanned, embedder.model_id, embedder.dim,
    )

    if not checked and not documents:
        check_compatible(writer, embedder)
        checked = True

    embedded = 0
    stamped = False
    for chunk in _memory_aware_batches(documents, _batch_token_budget(), batch_size):
        vectors = _embed_batch(embedder, chunk)
        if not checked:
            check_compatible(writer, embedder)  # the first answer has set embedder.dim
            checked = True
        if not stamped:
            # Record the model BEFORE the first vector lands: if a later batch fails (quota, network),
            # the vectors already written still name their model, so a retry with it resumes and a
            # run with another model is refused instead of mixing into them.
            writer.stamp_embed_model(embedder.model_id)
            stamped = True
        embedded += writer.write_embeddings(
            [(kind_label, node_id, vec, fp)
             for (kind_label, node_id, _, fp, _), vec in zip(chunk, vectors)],
            member_revisions=member_revisions,
        )
        logger.debug("Embedded %d/%d", embedded, len(documents))

    # Compute-then-index: create the vector index after the vectors are written (first run) or
    # confirm it exists (later runs -- create is a no-op). A run that wrote nothing leaves the schema
    # alone -- unless the graph holds vectors but no vector index: a run stopped after its last
    # batch landed but before this point (quickstart embeds on a thread that ends with the viewer).
    # The next run then has nothing left to embed, so it builds the index over the stored vectors.
    index_dim = embedder.dim if embedded else 0
    index_created = False
    if not embedded and writer.vector_index_dim() is None:
        stored_dim = writer.stored_vector_dim() or 0
        # With no index, check_compatible had no size to compare the embedder against: apply the
        # same checks to the stored vectors (their size; unrecorded local vectors vs an embedding
        # API), and never build an index the embedder's query vectors can't search.
        conflict = model_conflict(writer, embedder, stored_dim=stored_dim) if stored_dim else None
        if conflict:
            raise _mismatch(writer, embedder, conflict)
        if stored_dim:
            logger.info("Building the missing vector index over the %d-dimension vectors already stored", stored_dim)
            index_dim = stored_dim
            index_created = True
    index_ready = False
    if index_dim:
        writer.create_vector_index(
            writer.SHARED_EMBEDDING_LABEL, writer.EMBEDDING_PROPERTY, index_dim
        )
        # The lexical half of hybrid retrieval: a full-text index over name+doc on the same
        # shared label, so `search_code` can fuse keyword + semantic ranking (see embeddings/search).
        writer.create_fulltext_index(writer.SHARED_EMBEDDING_LABEL, *writer.FULLTEXT_PROPERTIES)
        # CREATE INDEX returns before the index is built, and a search against one still under
        # construction comes back empty -- so "ready" waits until FalkorDB says it is.
        index_ready = writer.await_indexes(writer.SHARED_EMBEDDING_LABEL)

    stats = EmbedStats(
        scanned=scanned,
        embedded=embedded,
        model_id=embedder.model_id,
        dim=embedder.dim,
        index_ready=index_ready,
        index_created=index_created,
    )
    logger.info("Embedding complete: %s", stats.to_dict())
    return stats


def build_lexical_index(writer: GraphWriter) -> bool:
    """Build just the LEXICAL half of search -- the full-text (BM25) index over name+doc -- which
    needs NO embedding model. Stamps the shared marker label on every embeddable, content-bearing
    node and (re)creates the full-text index on it. So `search_code`'s lexical and hybrid modes work
    on a graph ingested with embeddings off, or before a deferred/background vector pass runs (#862).

    Idempotent: an already-labelled node and an existing index are no-ops, so it's safe to call every
    ingest and alongside the vector pass. `embed_graph` builds this same index as a side effect of
    writing vectors (the marker label rides along with each vector), so the two paths converge on the
    same end state. Returns True once the index is operational."""
    label = writer.SHARED_EMBEDDING_LABEL
    for scan_label in _SOURCE_BEARING_LABELS + _CONTAINER_SCAN_LABELS:
        # Only content-bearing nodes, and only those not already labelled (so a resync labels just the
        # new ones). A single SET per label -- the whole point is to avoid the per-node model compute.
        writer.query(
            f"MATCH (n:{scan_label}) WHERE NOT n:{label} "
            "AND (coalesce(n.name, '') <> '' OR coalesce(n.doc, '') <> '') "
            f"SET n:{label}"
        )
    writer.create_fulltext_index(label, *writer.FULLTEXT_PROPERTIES)
    return writer.await_indexes(label)


def reembed_all(writer: GraphWriter, embedder: Embedder | None = None, *, batch_size: int = _DEFAULT_BATCH) -> EmbedStats:
    """Drop the vector index and every stored vector, then embed the whole graph from scratch.
    This is the model-switch path: the index is fixed-dimension, so a new model needs a fresh
    index (see embedder.py). Order matters -- drop the old (possibly different-dimension) index
    BEFORE embed_graph creates the new one, or create_vector_index would no-op onto the stale
    index."""
    embedder = embedder or get_embedder()
    logger.info("Re-embedding whole graph with %s (dim=%d): dropping index + clearing vectors",
                embedder.model_id, embedder.dim)
    try:
        writer.drop_vector_index(writer.SHARED_EMBEDDING_LABEL, writer.EMBEDDING_PROPERTY)
        writer.clear_all_embeddings()
        stats = embed_graph(writer, embedder, batch_size=batch_size)
    except BaseException:
        # Clearing took the shared label the keyword index is built on. If the rebuild stops part
        # way (an API that fails mid-run, or the clear itself), put the label back on every content
        # node so keyword search keeps working; the vectors written so far are recorded under the
        # new model, so `auryn embed` finishes the job.
        try:
            build_lexical_index(writer)
        except Exception:  # noqa: BLE001 -- don't hide the original failure
            logger.warning("Could not restore the keyword index after a failed re-embed", exc_info=True)
        raise
    # Also after a successful rebuild: a node with a name but nothing to embed (a CI workflow File)
    # lost the label in the clear and got no vector, so only this puts it back in keyword search.
    build_lexical_index(writer)
    return stats
