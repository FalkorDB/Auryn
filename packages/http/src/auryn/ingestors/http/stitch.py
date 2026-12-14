"""HTTP call<->endpoint stitch (ADR 0006).

Callers (any language) materialize each outbound request as a route-keyed placeholder
`APIEndpoint{resolved:false, provenance:"http-derived"}` they `CALLS_API`-> . This pass resolves
each placeholder to its handler `Method`(s) across the shared multi-repo graph -- by route + verb,
never by symbol -- and links them with `EXPOSES_ENDPOINT`, so the golden path reads:

    caller -CALLS_API-> APIEndpoint <-EXPOSES_ENDPOINT- handler Method

Language-agnostic: it neither knows nor cares that the caller is JS and the handler C#.
Idempotent + order-independent: it owns its layer (the `http-stitch` EXPOSES_ENDPOINT edges + the
`resolved` flag), rebuilt from the current graph each run, so JS-first vs C#-first converge and a
re-ingest self-corrects. 1-to-many is deliberate -- a route matching handlers in two repos
(monolith + platform service) links both, the capability-existence signal (doc S6.1).
"""

from __future__ import annotations

import logging

from auryn.core.graph_client import GraphWriter, semantic_label, write_chunked
from auryn.core.graph_model import GraphEdge
from auryn.ingestors.http.schema import NODE_SCHEMAS

logger = logging.getLogger("auryn.http")


def run(writer: GraphWriter, repo, target_sha: str) -> dict | None:
    """GraphEnrichment entrypoint. `repo`/`target_sha` are unused -- the stitch reads only the
    finished graph. Returns None when there are no HTTP-derived placeholders to resolve."""
    return stitch(writer)


def stitch(writer: GraphWriter) -> dict | None:
    # An attribute-routed endpoint declaration and a caller that reaches the same route+verb now key
    # to the SAME route-keyed APIEndpoint (core.http_seam), so they arrive already merged -- one node,
    # no duplicate. This pass only has to (a) reach the endpoints that DON'T converge by id: MVC
    # `/Controller/Action` conventions and `/api/x/5` -> `api/x/{id}` templates; (b) set every
    # endpoint's `resolved` from whether a handler exposes it; (c) GC endpoints left with no caller, no
    # handler, AND no deployment exposure (SERVES/ROUTES, a k8s Ingress -- ADR 0007) -- e.g. a route deleted
    # from the code and from every manifest.
    if not writer.ro_query("MATCH (e:APIEndpoint) RETURN e.id LIMIT 1").result_set:
        # No endpoints remain -- but if the LAST route was just removed from the code, this layer's
        # EXPOSES_ENDPOINT/INVOKES edges are now stale. Returning here without clearing would leave
        # them behind (traversal would still report the deleted call), so drop them before returning.
        _clear_prior_layer(writer)
        return None  # nothing to stitch -- also guards the empty-graph "operation on empty key"

    writer.setup_schema(NODE_SCHEMAS)
    _clear_prior_layer(writer)
    # GC before resolving: with this hook's own EXPOSES edges cleared, an endpoint whose callers are
    # all gone has no referrer left. After resolving, the edge this pass re-adds to its handler would
    # keep it alive on every later run.
    orphans_removed = _gc_orphan_endpoints(writer)

    placeholders = writer.ro_query(
        "MATCH (e:APIEndpoint {provenance:'http-derived'}) RETURN e.id, e.route, e.http_method"
    ).result_set
    real_endpoints = _real_endpoint_index(writer)  # (template segs, verb, handler id, endpoint id) -- once
    edges: list[GraphEdge] = []
    resolved_ids: list[str] = []
    ambiguous: list[str] = []
    unresolved: list[str] = []
    for endpoint_id, route, http_method in placeholders:
        handlers = _resolve_handlers(writer, endpoint_id, route, http_method, real_endpoints)
        if not handlers:
            unresolved.append(route)
            continue
        resolved_ids.append(endpoint_id)
        if len({method_id for method_id, _, _ in handlers}) > 1:
            ambiguous.append(route)  # matches >1 repo -> the "does this already exist as a service?" signal
        # Exact-route declarations: these handlers already EXPOSE this very node (that's why it
        # merged). Re-adding an `http-stitch` edge -- from the exact match OR from a convention match
        # that reaches the same handler -- would overwrite the declared edge's provenance, and the
        # next run's _clear would then delete it. So never write one for a handler that declares it.
        declaring = {mid for mid, matched, _ in handlers if matched == endpoint_id}
        for method_id, matched_endpoint_id, handler_label in handlers:
            if method_id in declaring:
                continue
            # A handler is a Method (C#/Java controllers) or a Function (Python FastAPI/Flask routes
            # synthesized by pyframework); use its real label so the MERGE matches the right node.
            edges.append(GraphEdge("EXPOSES_ENDPOINT", handler_label, {"id": method_id},
                                   "APIEndpoint", {"id": endpoint_id}, {"provenance": "http-stitch"}))

    writer.merge_edges(edges)
    _recompute_resolved(writer)
    invokes = _build_invokes_edges(writer)
    writer.merge_edges(invokes)

    report = {
        "placeholders": len(placeholders),
        "resolved": len(resolved_ids),
        "unresolved_routes": unresolved,
        "ambiguous_routes": ambiguous,
        "exposes_edges": len(edges),
        "invokes_edges": len(invokes),
        "orphans_removed": orphans_removed,
    }
    logger.info("http-endpoints: %d placeholders, %d resolved, %d exposes + %d invokes edges (%d ambiguous, %d orphans GC'd)",
                len(placeholders), len(resolved_ids), len(edges), len(invokes), len(ambiguous), orphans_removed)
    return report


def _clear_prior_layer(writer: GraphWriter) -> None:
    """Recompute-from-scratch: drop this hook's EXPOSES_ENDPOINT and INVOKES edges. A declared
    (language-parser) edge has no `http-stitch` provenance and survives; `resolved` is rebuilt
    afterward by _recompute_resolved, so it isn't reset here."""
    writer.query("MATCH ()-[r:EXPOSES_ENDPOINT]->() WHERE r.provenance = 'http-stitch' DELETE r")
    writer.query("MATCH ()-[r:INVOKES]->() WHERE r.provenance = 'http-stitch' DELETE r")


def _build_invokes_edges(writer: GraphWriter) -> list[GraphEdge]:
    """A direct, traversable `caller -[:INVOKES {via:"http"}]-> handler` edge for every resolved
    seam. The endpoint node forms a "V" -- the caller points INTO it (CALLS_API) and the handler
    points INTO it (EXPOSES_ENDPOINT) -- so a single-direction reachability walk (who_calls upstream,
    impact_of) can't make the forward-then-backward turn and dies at the boundary. This collapses
    that V into one call-like edge the curated traversal tools follow, so blast radius spans repos
    and languages in one query.

    Read straight off the finished graph -- every (caller, handler) pair that shares a route-keyed
    APIEndpoint -- so it catches BOTH stitched seams and the exact-route merges where the declaration
    and the call already collapsed onto one node (there the EXPOSES edge is the language parser's, so
    a placeholder-driven pass would miss it). Raw CALLS_API/EXPOSES_ENDPOINT stay (provenance + the
    viewer); INVOKES is the derived convenience edge, tagged so it's never confused with an in-process
    CALLS. 1-to-many preserved: a route served in two repos links the caller to each handler."""
    rows = writer.ro_query(
        "MATCH (caller)-[:CALLS_API]->(e:APIEndpoint)<-[:EXPOSES_ENDPOINT]-(handler) "
        "WHERE e.protocol IS NULL "  # a protocol-tagged endpoint (GraphQL) is owned by its own stitch
        "AND (caller:Function OR caller:Method) AND (handler:Function OR handler:Method) "
        "AND caller.id <> handler.id "
        f"RETURN DISTINCT caller.id, {semantic_label('caller')}, handler.id, {semantic_label('handler')}"
    ).result_set
    return [
        GraphEdge("INVOKES", str(caller_label), {"id": str(caller_id)},
                  str(handler_label), {"id": str(handler_id)},
                  {"provenance": "http-stitch", "via": "http"})
        for caller_id, caller_label, handler_id, handler_label in rows
    ]


def _recompute_resolved(writer: GraphWriter) -> None:
    """`resolved` = does any handler expose this endpoint? Recomputed over every route-keyed endpoint
    (both caller placeholders and merged declarations) so the flag is a pure function of the current
    graph -- independent of ingest order and of which side (call or declaration) wrote the node."""
    writer.query(
        "MATCH (e:APIEndpoint) WHERE e.id STARTS WITH 'extern://http/' "
        "OPTIONAL MATCH ()-[x:EXPOSES_ENDPOINT]->(e) "
        "WITH e, count(x) AS handlers SET e.resolved = handlers > 0"
    )


def _gc_orphan_endpoints(writer: GraphWriter) -> int:
    """Delete route-keyed endpoints left with no referrer at all: no caller (CALLS_API), no handler
    (EXPOSES_ENDPOINT), and no deployment exposure (SERVES or ROUTES, a k8s Ingress -- ADR 0007; an
    Ingress whose backend workload isn't indexed writes ROUTES without SERVES). These are the
    residue of a removed route/call/Ingress: the `extern://http/` node lives outside any single
    project's id-prefix, so a project resync can't reclaim it -- this does. Scoped to `extern://http/`
    so it never touches a project-scoped endpoint another ingestor owns (e.g. pyframework's
    `Function`-exposed routes). An endpoint that is merely uncalled (declared, or Ingress-served, with
    no caller) keeps its EXPOSES/SERVES/ROUTES and is NOT an orphan. Runs right after `_clear_prior_layer`,
    so an EXPOSES edge seen here is a declared one, never this hook's own."""
    orphans = writer.ro_query(
        "MATCH (e:APIEndpoint) WHERE e.id STARTS WITH 'extern://http/' "
        "AND NOT ()-[:EXPOSES_ENDPOINT]->(e) AND NOT ()-[:CALLS_API]->(e) AND NOT ()-[:SERVES]->(e) "
        "AND NOT ()-[:ROUTES]->(e) "
        "RETURN e.id"
    ).result_set
    ids = [r[0] for r in orphans]
    write_chunked(writer, "MATCH (e:APIEndpoint) WHERE e.id IN $ids DETACH DELETE e", {"ids": ids}, "ids")
    return len(orphans)


def _segments(route: str) -> list[str]:
    return [s for s in route.lower().split("/") if s]


def _controller_action(route: str) -> tuple[str, str] | None:
    """`/api/Widgets/List` -> ("widgetscontroller", "list") by the MVC `/Controller/Action`
    convention (last two path segments). None if the route has fewer than two segments."""
    segs = _segments(route)
    if len(segs) < 2:
        return None
    return f"{segs[-2]}controller", segs[-1]


def _verb_compatible(call_verb: str, endpoint_verb: str) -> bool:
    """A call verb matches an endpoint verb if either side is ANY (unknown / any-verb action)."""
    return call_verb == "ANY" or endpoint_verb == "ANY" or call_verb == endpoint_verb


def _is_param(seg: str) -> bool:
    return seg.startswith("{") and seg.endswith("}")


def _route_matches(call_segs: list[str], template_segs: list[str]) -> bool:
    """Concrete call route vs an endpoint route template, segment-wise. A `{param}` template segment
    matches any single call segment (`/api/widgets/5` matches `api/widgets/{id}`). A client call may
    also carry a leading VARIABLE base-URL prefix -- a frontend's `this.serverUrl + '/api/...'` is
    captured as `/{param}/api/...` -- so when the call route is longer, the template is matched
    against its TAIL, but only when the extra leading call segments are all variables (so a real
    extra path segment never matches; this just tolerates an opaque base-URL prefix)."""
    extra = len(call_segs) - len(template_segs)
    if extra < 0 or (extra and not all(_is_param(c) for c in call_segs[:extra])):
        return False
    return all(_is_param(t) or c == t for c, t in zip(call_segs[extra:], template_segs))


def _real_endpoint_index(writer: GraphWriter) -> list[tuple[list[str], str, str, str, str]]:
    """(template segments, verb, handler id, endpoint id, handler label) for every DECLARED endpoint,
    fetched once so route-template matching is an in-memory pass, not a query per placeholder. A
    declared endpoint is identified by a non-`http-stitch` EXPOSES_ENDPOINT edge (the language
    parser's own), not by node provenance -- a merged exact-route node carries the caller's
    `http-derived` provenance yet is still a real declaration by virtue of that edge. The handler is
    a Method (C#/Java controllers) or a Function (Python FastAPI/Flask routes from pyframework), so
    match both and carry the real label back for the EXPOSES edge. The endpoint id lets the caller
    loop skip the exact-merge case (where the placeholder IS the declared node)."""
    rows = writer.ro_query(
        "MATCH (m)-[r:EXPOSES_ENDPOINT]->(real:APIEndpoint) "
        "WHERE (m:Method OR m:Function) AND real.route IS NOT NULL AND real.protocol IS NULL "
        "AND coalesce(r.provenance, '') <> 'http-stitch' "
        f"RETURN real.route, coalesce(real.http_method, 'ANY'), m.id, real.id, {semantic_label('m')}"
    ).result_set
    return [(_segments(route), str(verb).upper(), mid, rid, str(lbl)) for route, verb, mid, rid, lbl in rows]


def _resolve_handlers(
    writer: GraphWriter,
    placeholder_id: str,
    route: str,
    http_method,
    real_endpoints: list[tuple[list[str], str, str, str, str]],
) -> list[tuple[str, str | None, str]]:
    """(handler id, matched declared-endpoint id | None, handler label) for a route, across all repos
    (1-to-many). Two strategies: the MVC `/Controller/Action` convention (the caller's own node is the
    endpoint, so matched-id is None), and a verb-aware route-template match against declared endpoints
    (`/api/x/5` ↔ `api/x/{id}`; matched-id is that declaration's id -- equal to `placeholder_id` only
    on an exact-route merge). The label ("Method" or "Function") lets the EXPOSES edge MERGE against
    the handler's real node kind."""
    handlers: list[tuple[str, str | None, str]] = []
    seen: set[tuple[str, str | None]] = set()

    def add(method_id: str, endpoint_id: str | None, label: str) -> None:
        if (method_id, endpoint_id) not in seen:
            seen.add((method_id, endpoint_id))
            handlers.append((method_id, endpoint_id, label))

    ca = _controller_action(route)
    if ca is not None:
        controller_class, action = ca
        rows = writer.ro_query(
            "MATCH (c:Class)-[:HAS_METHOD]->(m:Method) "
            "WHERE toLower(c.name) = $cc AND (toLower(m.name) = $a OR toLower(m.action_name) = $a) "
            "RETURN DISTINCT m.id",
            {"cc": controller_class, "a": action},
        ).result_set
        for r in rows:
            add(r[0], None, "Method")  # MVC actions are always Methods on a controller Class

    call_segs = _segments(route)
    call_verb = str(http_method or "ANY").upper()
    for template_segs, endpoint_verb, method_id, real_id, handler_label in real_endpoints:
        if _verb_compatible(call_verb, endpoint_verb) and _route_matches(call_segs, template_segs):
            add(method_id, real_id, handler_label)

    return handlers
