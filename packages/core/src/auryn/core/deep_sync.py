"""The deep-pass OVERLAY invariant, shared by every language's deep `git_sync`.

Which fast, name-resolved `CALLS` edges a resolved SCIP pass is allowed to DELETE is correctness-sensitive:
drift across languages silently corrupts the graph (a real call edge dropped with no deep replacement, or a
wrong name-guess kept). That logic lived copied verbatim in all five deep passes; it lives here now, once.

Imported lazily on the DEEP path only (inside each `_deep_sync_at`, behind the same `ImportError` guard as
`core.scip_resolve`), so a plugin-only upgrade against an older core degrades to the fast pass rather than
breaking it -- the fast pass never imports this module. The rest of the two-phase shell (`sync_at`,
`_deep_sync_at`, `_apply`, `_finish`, and the trivial `_DEPTH_RANK` / `_project_node`) genuinely differs per
language and stays there."""

from __future__ import annotations


DEEP_BLIND_PROP = "_deep_blind"
"""Hidden edge property a fast pass sets on a name-CALLS edge whose call the deep indexer cannot see
(scip-typescript records no occurrence for `super(...)`): the overlay never retires such an edge, since no
deep edge can replace it. Its per-caller by-name rule would otherwise drop it whenever deep identified
another call of the same target name in that caller. Hidden (`_`-prefixed) like all resync bookkeeping;
a producer writes it as None when unset, so a resync clears a stale flag."""


def is_name_calls_edge(item) -> bool:
    """A fast pass's NAME-resolved CALLS edge -- the only kind the deep overlay may drop (a deep pass
    replaces name guesses with resolved edges; structure / extern / already-resolved edges pass through).
    Duck-typed on the class name so this stays importable wherever the graph-model item is constructed."""
    return (type(item).__name__ == "GraphEdge" and item.rel_type == "CALLS"
            and (item.properties or {}).get("resolution") == "name")


def should_drop_name_edge(item, deep, loc_by_id) -> bool:
    """Given a fast name-CALLS edge (see `is_name_calls_edge`), True if the deep pass IDENTIFIED that call,
    so the fast edge must be retired: deep either resolved it in-source (a resolved edge replaces it) or
    found it was an external callee the fast pass wrongly guessed local (e.g. `std::mem::drop` guessed as a
    local `drop`). A call deep could NOT identify (an ambiguous same-line def, a function pointer) keeps its
    fast edge. `loc_by_id` maps a node id to its CallableLocation -- `callee is None` means an extern /
    other-repo target, which is always kept. An edge flagged `DEEP_BLIND_PROP` is always kept. `deep` is the
    DeepCalls result (covered_ids + seen_by_caller)."""
    if (item.properties or {}).get(DEEP_BLIND_PROP):
        return False  # deep cannot see this call, so it never identified it: keep the only edge it has
    frm = item.from_key["id"]
    callee = loc_by_id.get(item.to_key["id"])
    return (frm in deep.covered_ids and callee is not None
            and callee.name in deep.seen_by_caller.get(frm, set()))


def mark_deep(writer, source, proj_id: str, target_sha: str) -> None:
    """Stamp `depth="deep"` on a project after its deep pass -- only if the graph is STILL at
    `target_sha` (one guarded write, `GraphWriter.set_if`, so a concurrent ingest that moved the commit
    never gets a stale deep claim) and the files the pass read still match the snapshot. A deep engine
    (Jedi workers, a SCIP indexer, Roslyn) reads a local source's live tree, not the hash-checked
    `read_blob`, so a file saved mid-pass raises SnapshotChangedError here: depth stays "fast", and the
    next sync re-runs the deep pass. A git source is immutable and has nothing to re-check."""
    verify = getattr(source, "verify_snapshot", None)
    if verify is not None:
        verify()
    writer.set_if("Project", proj_id, "depth", "deep", "commit_sha", target_sha)
