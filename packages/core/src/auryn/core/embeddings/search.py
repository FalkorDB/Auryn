"""Hybrid retrieval: fuse the lexical (full-text / BM25) and vector (semantic) rankers with
Reciprocal Rank Fusion (RRF).

Each ranker is imperfect alone -- lexical misses paraphrase ("verify identity" never matches a
`login` whose text says "authenticate"), vector under-separates exact identifier hits. RRF
combines them using only *ranks*: no incompatible score scales to reconcile, no per-query
tuning. A node both rankers surface gets two contributions and rises to the top; a node only one
finds is still kept (recall preserved). Both rankers run natively against the same FalkorDB nodes
(one store -- full-text index + vector index), so hybrid is a small fusion step, not a second
system.

Degrades gracefully: no embedding model or no vector index yet -> lexical-only; no full-text index
yet -> vector-only.
"""

from __future__ import annotations

import logging
import shlex

from auryn.core.embeddings.embedder import Embedder
from auryn.core.graph_client import GraphWriter

logger = logging.getLogger(__name__)

RRF_K = 60
"""RRF damping constant -- the value from Cormack et al.'s original RRF paper and the de facto
default. Larger k flattens the contribution of top ranks (less winner-take-all)."""

DEFAULT_RETURN_PROPERTIES = ("name", "qualified_name", "doc", "source")


def no_vectors_reason(graph_name: str) -> str:
    """Why a graph without a vector index is searched by keywords only, as the user or agent reads it. A
    search can't tell whether the background pass is running, failed or is switched off, so the text has
    to be true for each, and leads to the command that gives the reason. Anyone who can create a graph
    picks its name, so only a plain word goes into the command: other names may hold a second command,
    or text that steers the agent."""
    name = graph_name if shlex.quote(graph_name) == graph_name else "<graph>"
    return ("this graph has no embeddings yet. They are normally built in the background after indexing; if "
            f"they don't appear, `auryn embed --graph-name {name}` builds them or says why it can't.")


def rrf_fuse(ranked_id_lists: list[list[str]], k: int = RRF_K) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion over several best-first id lists -> (id, fused_score) pairs, highest
    first. score(d) = Σ 1/(k + rank_d) over the lists that contain d (rank is 1-based); a list
    without d contributes nothing. Deterministic and scale-free (uses ranks, not raw scores)."""
    scores: dict[str, float] = {}
    for ids in ranked_id_lists:
        for rank, node_id in enumerate(ids, 1):
            scores[node_id] = scores.get(node_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: -kv[1])


def hybrid_search(
    writer: GraphWriter,
    embedder: Embedder | None,
    query: str,
    k: int = 10,
    *,
    return_properties: tuple[str, ...] = DEFAULT_RETURN_PROPERTIES,
    candidates: int | None = None,
    notes: list[str] | None = None,
) -> list[dict]:
    """Fused lexical + vector search. Pulls `candidates` (default max(3k, 20)) from each ranker,
    fuses by RRF, returns the top `k` rows (`id`, `kind`, the projected props, and a fused
    `score`), best-first. `embedder=None` or a model that can't load -> lexical-only; so is a graph
    without a vector index yet, and the model isn't loaded for it; a graph without a full-text index
    yet -> vector-only. Returns [] only when both rankers are empty. When the graph has no vector index
    or the vector ranker fails, the reason is appended to `notes` (if given) so the caller can tell the
    user why the results are keyword matches only."""
    n = candidates or max(3 * k, 20)
    lexical = writer.fulltext_search(query, n, return_properties=return_properties)
    vector: list[dict] = []
    if embedder is not None:
        try:
            # Checked first: embedding the query loads the model, which may have to be downloaded.
            if writer.vector_index_dim() is not None:
                vector = writer.knn_search(embedder.embed_query(query), n, return_properties=return_properties)
            elif notes is not None:
                notes.append(no_vectors_reason(writer._graph.name))
        except Exception as exc:  # model unavailable (offline / not installed, API down) -> lexical-only
            logger.debug("hybrid_search: vector ranker unavailable; lexical-only", exc_info=True)
            if notes is not None:
                notes.append(str(exc) or type(exc).__name__)

    fused = rrf_fuse([[r["id"] for r in lexical], [r["id"] for r in vector]])

    # Merge the two rankers' rows so the fused result carries the node's properties regardless of
    # which ranker surfaced it (both project the same props; either row will do).
    rows_by_id: dict[str, dict] = {}
    for r in vector:
        rows_by_id[r["id"]] = r
    for r in lexical:
        rows_by_id.setdefault(r["id"], r)

    out: list[dict] = []
    for node_id, score in fused[:k]:
        row = dict(rows_by_id.get(node_id, {"id": node_id}))
        row["score"] = round(score, 6)  # fused RRF score (higher = better), replaces per-ranker score
        out.append(row)
    return out
