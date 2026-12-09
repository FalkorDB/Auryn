"""Compact, budgeted text answers for `locate` and the natural-language `ask` tool (which routes
to the callers/callees/impact/trace renderers below).

The JSON view of a traversal carries every node's full property bag -- for 32 direct callers
that was ~50K characters, most of it ids, linkage keys, flags and source text the agent never
reads. This module renders the same answer the way a person would write it down:

    callers of utils.cypher.sanitize_cypher_label(label: str) -> str  graphrag_sdk/.../cypher.py:7
    32 callers in 14 files (all direct)
    graphrag_sdk/src/graphrag_sdk/core/tables.py
      L178  _check_label(label: str) -> str
      L201  Tables.create(self, ...) [inferred]
    ...
    +5 more (graphrag_sdk/.../x.py x3, ...) -- narrow with max_depth=1, budget=4000 or format="json"

* one line per node -- `L<line>  <qualified name relative to its file>(<signature>)`, grouped
  under its file, `[inferred]` when only an inferred edge reaches it;
* for a direct caller/callee, the call site under it -- `call L<n>: <code>` plus the other call
  lines -- from the `lines` the ingestor stores on CALLS edges (#791): file:line evidence the
  agent can cite without opening the file. A caller's call lines are in its own file (the group
  header); a callee's are in the center's file (named in the head);
* reachability is the STATIC call graph: answers that follow paths say so, and a call that cannot
  run as written -- `await` on an async generator, a TypeError at runtime -- is marked `[!]`;
  a node or endpoint reached only through such a call is marked too (see runtime_flag);
* edges (`a -> b`) only when the walk went more than one hop;
* test files hidden unless `include_tests`;
* ranked (direct before transitive, project before tests/external, resolved before inferred)
  and cut at `budget` tokens, ending with how many were left out and how to narrow.

Everything here is formatting over the read-only helpers in graph_queries.py.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from falkordb.node import Node

from auryn.core import graph_queries as gq
from auryn.core.graph_client import first_semantic_label

CHARS_PER_TOKEN = 4  # the usual rough yardstick for English/code text
DEFAULT_BUDGET = 2000  # tokens; about what graphify caps a query answer at
MIN_BUDGET = 200
MAX_BUDGET = 50_000
_DISPLAY_MAX = 110  # a single node's display text (qualified name + signature)
_INFERRED = frozenset({"inferred", "name"})
_TAIL_RESERVE = 220  # room kept for the "+N more" line
_SITE_CODE_MAX = 90  # a call site's code, clipped
_SITE_MORE_MAX = 4  # other call lines listed after the first

_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|testing|e2e|spec|specs)(/|$)"
    r"|(^|/)test_[^/]*$|(^|/)[^/]*_tests?\.[A-Za-z0-9]+$"
    r"|\.(test|spec)\.[A-Za-z0-9]+$|(^|/)conftest\.py$"
    r"|(^|/)[A-Za-z0-9_]*Tests?\.(cs|java|kt|swift|scala)$"
)
_TEST_QNAME = re.compile(r"(^|[./:])(tests?|__tests__|conftest)([./:]|$)")


class SymbolNotFound(LookupError):
    pass


def budget_chars(budget: int | None) -> int:
    b = DEFAULT_BUDGET if budget is None else int(budget)
    return max(MIN_BUDGET, min(MAX_BUDGET, b)) * CHARS_PER_TOKEN


def is_test(path: str | None, qualified_name: str | None) -> bool:
    if path:
        return bool(_TEST_PATH.search(path.replace("\\", "/")))
    return bool(qualified_name and _TEST_QNAME.search(qualified_name))


# -- one node -> one line ---------------------------------------------------------------------


@dataclass
class Hit:
    id: str
    label: str
    props: dict
    path: str | None = None
    line: int | None = None
    depth: int = 0
    inferred: bool = False
    test: bool = False
    external: bool = False
    via: str = ""  # non-CALLS edge type that reached it (impact_of), shown as a tag
    call_lines: list = field(default_factory=list)  # call lines of its edge to the center (direct hits)
    call_code: str | None = None  # the code on call_lines[0]
    call_flag: str | None = None  # why that call fails as written (runtime_flag), if it does
    via_broken: bool = False  # reached only through calls that fail as written

    @property
    def qualified(self) -> str:
        return str(self.props.get("qualified_name") or self.props.get("name") or self.id)

    def short(self) -> str:
        """The qualified name with the file's own module prefix removed (the file is already
        printed as the group header), e.g. `GraphRAG.completion` under graphrag_sdk/api/main.py."""
        qn = self.qualified
        if not self.path:
            return qn
        for sep in (":", "::", "#"):
            if qn.startswith(self.path + sep):
                return qn[len(self.path) + len(sep):]
        for prefix in _module_prefixes(self.path):
            if qn.startswith(prefix + ".") and len(qn) > len(prefix) + 1:
                return qn[len(prefix) + 1:]
        return qn

    def display(self, full: bool = False) -> str:
        text = _with_signature(self.qualified if full else self.short(), self.props)
        if self.label == "APIEndpoint" and self.props.get("handler"):
            text = f"{self.props.get('name') or text} (handler {self.props['handler']})"
        return text if len(text) <= _DISPLAY_MAX else text[: _DISPLAY_MAX - 1] + "…"

    def location(self) -> str:
        if self.path and self.line is not None:
            return f"{self.path}:{self.line}"
        return self.path or self.label


def _module_prefixes(path: str) -> list[str]:
    """Dotted forms of a file's module path, longest first: `pkg/src/pkg/core/x.py` ->
    `pkg.src.pkg.core.x`, `src.pkg.core.x`, `pkg.core.x`, `core.x`, `x`."""
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", path.replace("\\", "/"))
    parts = [p for p in stem.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return [".".join(parts[i:]) for i in range(len(parts))]


_SELF_PARAM = re.compile(r"\((?:self|cls)(?:, |(?=\)))")


def _with_signature(name: str, props: dict) -> str:
    """`Class.method` + its signature, minus the implicit `self`/`cls` parameter."""
    sig, bare = props.get("signature"), props.get("name")
    if isinstance(sig, str) and isinstance(bare, str) and bare and sig.startswith(bare + "("):
        sig = _SELF_PARAM.sub("(", sig, count=1)
        return (name[: -len(bare)] if name.endswith(bare) else name + ".") + sig
    return name


def make_hits(graph, nodes: list[tuple[Node | dict, dict]]) -> list[Hit]:
    """Hits from (node, extra) pairs; `node` is a FalkorDB Node or a serialized node dict.
    Fills in each node's file from its container when the node doesn't carry one."""
    hits: list[Hit] = []
    for node, extra in nodes:
        if isinstance(node, Node):
            props = gq._visible_properties(node.properties)
            label = first_semantic_label(node.labels)
        else:
            props = dict(node.get("properties") or {})
            props.setdefault("id", node.get("id"))
            props.setdefault("name", node.get("name"))
            label = node.get("label")
        hits.append(Hit(id=str(props.get("id")), label=label or "", props=props,
                        path=gq.node_file(props), line=gq.node_line(props), **extra))
    missing = [h.id for h in hits if h.path is None and not gq.is_external(h.props)]
    if missing:
        paths = gq.file_paths(graph, missing)
        for h in hits:
            if h.path is None:
                h.path = paths.get(h.id)
    for h in hits:
        h.external = gq.is_external(h.props)
        h.test = is_test(h.path, h.props.get("qualified_name"))
    return hits


def hits_from_walk(graph, walk: dict) -> list[Hit]:
    pairs = []
    for w in walk["hits"]:
        res = {r for r in w["resolutions"] if r}
        types = w["edge_types"] - {"CALLS"}
        pairs.append((w["node"], {
            "depth": w["depth"],
            "inferred": bool(res) and res <= _INFERRED,
            "via": "/".join(sorted(types)) if types and "CALLS" not in w["edge_types"] else "",
        }))
    return make_hits(graph, pairs)


def center_line(hit: Hit) -> str:
    return f"{hit.display(full=True)}  {hit.location()}"


# -- symbol references --------------------------------------------------------------------------


def resolve_hits(graph, ref: str, *, prefer_callable: bool = True) -> tuple[list[Hit], int]:
    """The symbols an id OR a name refers to, narrowed by preferring callables, then project
    code, then non-test code. Returns (pool, total matches before narrowing); a pool of one means
    the reference is unambiguous. Raises SymbolNotFound when nothing matches."""
    nodes = gq.find_symbol(graph, ref)
    if not nodes:
        raise SymbolNotFound(
            f"no symbol {ref!r} in this graph -- try locate(name=...) for a substring search"
        )
    hits = make_hits(graph, [(n, {}) for n in nodes])
    pool = hits
    for keep in (
        (lambda h: h.label in gq.CALLABLE_LABELS) if prefer_callable else None,
        lambda h: not h.external,
        lambda h: not h.test,
    ):
        if keep is None:
            continue
        narrowed = [h for h in pool if keep(h)]
        if narrowed:
            pool = narrowed
    return pool, len(hits)


def resolve(graph, ref: str, *, prefer_callable: bool = True) -> tuple[Hit | None, str | None]:
    """(hit, None) when `ref` names exactly one symbol; (None, text) with a short candidate list
    when it's ambiguous. Raises SymbolNotFound when nothing matches."""
    pool, total = resolve_hits(graph, ref, prefer_callable=prefer_callable)
    if len(pool) == 1:
        return pool[0], None
    return None, ambiguous_text(ref, pool, total=total)


def ambiguous_text(ref: str, pool: list[Hit], total: int, show: int = 12) -> str:
    qn_counts = Counter(h.qualified for h in pool)
    lines = [f"{ref!r} matches {len(pool)} symbols; call again with one qualified name (or id):"]
    for h in sorted(pool, key=lambda h: (h.test, h.external, h.path or "~", h.line or 0))[:show]:
        tail = f"  id={h.id}" if qn_counts[h.qualified] > 1 else ""
        lines.append(f"  {h.qualified}  {h.label}  {h.location()}{tail}")
    if len(pool) > show:
        lines.append(f"  +{len(pool) - show} more")
    if total > len(pool):
        lines.append(f"  ({total - len(pool)} weaker matches hidden: tests, external or non-callable)")
    return "\n".join(lines)


# -- budgeted rendering ------------------------------------------------------------------------


def _rank_key(h: Hit):
    return (h.test, h.external, h.depth, h.inferred, h.path or "~", h.line or 0)


def _node_text(h: Hit, *, show_depth: bool, show_label: bool, show_test: bool) -> str:
    line = f"L{h.line}" if h.line is not None else "-"
    text = f"  {line}  {h.display()}"
    if show_label:
        text += f"  {h.label}"
    if h.via:
        text += f" [{h.via}]"
    if h.inferred:
        text += " [inferred]"
    if show_depth and h.depth > 1:
        text += f" (hop {h.depth})"
    if show_test and h.test:
        text += " [test]"
    if h.call_lines:
        first, rest = h.call_lines[0], h.call_lines[1:]
        site = f"      call L{first}"
        if h.call_code:
            code = " ".join(h.call_code.split())
            site += ": " + (code if len(code) <= _SITE_CODE_MAX else code[: _SITE_CODE_MAX - 1] + "…")
        if rest:
            shown = ", ".join(f"L{n}" for n in rest[:_SITE_MORE_MAX])
            # "more calls at", not "+N: L24": the code shown is the first call's, not every line's
            plural = "s" if len(rest) > 1 else ""
            site += f"  (+{len(rest)} more call{plural} at {shown}{', …' if len(rest) > _SITE_MORE_MAX else ''})"
        if h.call_flag:
            site += f"  [!] {h.call_flag}"
        text += "\n" + site
    if h.via_broken:
        text += " [!] only via a call that fails at runtime"
    return text


STATIC_NOTE = ("static call graph: a path shows code wired to make the call, not that it runs; "
               "[!] marks a call that fails as written")


def runtime_flag(caller: dict, callee: dict, edge_props: dict) -> tuple[str | None, bool]:
    """`(why, breaks_reach)` for a CALLS edge: `why` warns when ANY of the edge's call sites can't
    run as written; `breaks_reach` is True only when EVERY code-resolved site fails, so the edge is
    excluded from reachability only then. Today one precise case: awaiting an async generator
    (`async def` with `yield`) raises TypeError -- it's consumed with `async for`. A caller that both
    `await`s and `async for`s the same callee (two lines, one CALLS edge) keeps its reachability
    through the valid site (#889 review). Needs the callee's `is_async`/`is_generator` (Python
    ingestor) and the call's `lines` (#791), whose code comes from the caller's `source`, else the
    edge's `site_code` (module-level callers)."""
    if not (callee.get("is_async") and callee.get("is_generator")):
        return None, False
    name = str(callee.get("name") or "")
    if not name:
        return None, False
    awaited = re.compile(rf"\bawait\s+(?:[\w.\[\]]+\.)?{re.escape(name)}\s*\(")
    stored = {}
    for item in edge_props.get("site_code") or []:
        ln, _, code = str(item).partition(":")
        if ln.strip().isdigit():
            stored[int(ln)] = code
    resolved = 0
    failing: list[int] = []
    for ln in edge_props.get("lines") or []:
        if not isinstance(ln, int):
            continue
        code = gq._source_line(caller.get("source"), caller.get("line_start"), ln) or stored.get(ln)
        if not code:
            continue  # couldn't fetch the site's code -> can't condemn it; leave reachability intact
        resolved += 1
        if awaited.search(code):
            failing.append(ln)
    if not failing:
        return None, False
    why = f"awaits async generator {name}() at L{min(failing)}: TypeError at runtime"
    return why, len(failing) == resolved  # breaks reach only if no resolved site is valid


def flag_edges(edges: list[dict], props_by_id: dict[str, dict]) -> int:
    """Set e["flag"] (a warning) on every CALLS edge with a call site that can't run as written, and
    e["flag_breaks_reach"] when EVERY resolved site fails; returns how many were warned."""
    n = 0
    for e in edges:
        if e.get("type") != "CALLS":
            continue
        a, b = props_by_id.get(e["from"]), props_by_id.get(e["to"])
        if a is not None and b is not None:
            why, breaks_reach = runtime_flag(a, b, e.get("properties") or {})
            if why:
                e["flag"] = why
                if breaks_reach:
                    e["flag_breaks_reach"] = True
                n += 1
    return n


def clean_reach(center_id: str, edges: list[dict], direction: str) -> set[str]:
    """Node ids the walk reaches from `center_id` without crossing an edge whose every call site
    fails (`flag_breaks_reach`). An edge merely warned (one failing site among valid ones) is still
    traversable, so reachability through its valid site is preserved (#889 review)."""
    step: dict[str, list[str]] = {}
    for e in edges:
        if e.get("flag_breaks_reach"):
            continue
        a, b = (e["to"], e["from"]) if direction == "upstream" else (e["from"], e["to"])
        step.setdefault(a, []).append(b)
    seen, todo = {center_id}, [center_id]
    while todo:
        for nxt in step.get(todo.pop(), []):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def _mark_broken(hits: list[Hit], center: Hit, edges: list[dict], direction: str) -> int:
    """Flag the walk's edges and mark hits reachable only through a flagged one. Returns how many
    edges were flagged (0 = nothing to say)."""
    n = flag_edges(edges, {center.id: center.props, **{h.id: h.props for h in hits}})
    if n:
        ok = clean_reach(center.id, edges, direction)
        for h in hits:
            h.via_broken = h.id not in ok
    return n


def _attach_call_sites(hits: list[Hit], center: Hit, edges: list[dict], direction: str) -> int:
    """Put #791's call-site evidence on each DIRECT caller/callee: the sorted `lines` of its CALLS
    edge to the center, and the code on the first one -- cut from the source of the function that
    makes the call (the caller, or for callees the center), else from the edge's `site_code` (a
    Module/Package caller stores no source). Returns how many hits got call lines."""
    edge_by_other: dict[str, dict] = {}
    for e in edges:
        if e.get("type") != "CALLS":
            continue
        if direction == "callers" and e["to"] == center.id:
            edge_by_other.setdefault(e["from"], e)
        elif direction == "callees" and e["from"] == center.id:
            edge_by_other.setdefault(e["to"], e)
    n = 0
    for h in hits:
        edge = edge_by_other.get(h.id)
        props = (edge or {}).get("properties") or {}
        if h.depth != 1 or not props:
            continue
        h.call_flag = (edge or {}).get("flag")
        lines = sorted({int(x) for x in props.get("lines") or [] if isinstance(x, int)})
        if not lines:
            continue
        owner = h if direction == "callers" else center
        code = gq._source_line(owner.props.get("source"), owner.props.get("line_start"), lines[0])
        if code is None:
            for item in props.get("site_code") or []:
                ln, _, text = str(item).partition(":")
                if ln.strip().isdigit() and int(ln) == lines[0]:
                    code = text
                    break
        h.call_lines, h.call_code = lines, code
        n += 1
    return n


def render(
    head: list[str],
    hits: list[Hit],
    *,
    budget: int | None,
    edges: list[dict] | None = None,
    show_depth: bool = False,
    show_label: bool = False,
    show_test: bool = False,
    narrow: str = 'budget=<more> or format="json"',
    extra_dropped: int = 0,
) -> str:
    """The shared layout: `head` lines, then hits grouped by file in rank order until the budget
    runs out, then edges between the nodes shown, then external symbols on one line, then a
    "+N more" tail naming where the rest are and how to narrow."""
    limit = budget_chars(budget)
    out = list(head)
    used = sum(len(s) + 1 for s in out)
    project = sorted((h for h in hits if not h.external), key=_rank_key)
    external = sorted((h for h in hits if h.external), key=lambda h: (h.depth, h.qualified))

    kept: list[Hit] = []
    file_order: list[str] = []
    groups: dict[str, list[Hit]] = {}
    dropped: list[Hit] = []
    for i, h in enumerate(project):
        key = h.path or "(no file)"
        text = _node_text(h, show_depth=show_depth, show_label=show_label, show_test=show_test)
        cost = len(text) + 1 + (0 if key in groups else len(key) + 1)
        if used + cost > limit - _TAIL_RESERVE:
            dropped = project[i:]
            break
        used += cost
        kept.append(h)
        if key not in groups:
            groups[key] = []
            file_order.append(key)
        groups[key].append(h)
    for key in file_order:
        out.append(key)
        out.extend(
            _node_text(h, show_depth=show_depth, show_label=show_label, show_test=show_test)
            for h in sorted(groups[key], key=lambda h: (h.line or 0, h.qualified))
        )

    if edges:
        # One line per source node: `caller -> callee, callee2`. Edges touching the target itself
        # are left out -- the node lines already say which hits are direct (no "hop" tag).
        names = {h.id: h.short() for h in kept}
        by_src: dict[str, list[str]] = {}
        for e in edges:
            if e["from"] not in names or e["to"] not in names:
                continue
            tag = "" if e["type"] == "CALLS" else f"[{e['type']}] "
            ls = e["properties"].get("lines")
            ln = ls[0] if isinstance(ls, list) and ls else (e["properties"].get("line") or e["properties"].get("line_number"))
            by_src.setdefault(e["from"], []).append(
                f"{tag}{names[e['to']]}" + (f" (L{ln})" if isinstance(ln, int) else "")
                + (" [!]" if e.get("flag") else ""))
        edge_lines = [f"  {names[src]} -> {', '.join(dsts)}" for src, dsts in by_src.items()]
        if edge_lines:
            room = limit - _TAIL_RESERVE - used - 7
            block = []
            for s_ in edge_lines:
                if room - (len(s_) + 1) < 0:
                    break
                room -= len(s_) + 1
                block.append(s_)
            if block:
                out.append("edges:")
                out.extend(block)
                used += 7 + sum(len(s_) + 1 for s_ in block)
                if len(block) < len(edge_lines):
                    out.append(f"  +{len(edge_lines) - len(block)} more callers' edges")

    if external:
        names = list(dict.fromkeys(h.qualified for h in external))
        room = max(0, limit - _TAIL_RESERVE - used - 20)
        shown_names: list[str] = []
        for n in names:
            if room - (len(n) + 2) < 0:
                break
            room -= len(n) + 2
            shown_names.append(n)
        if shown_names:
            more = f", +{len(names) - len(shown_names)}" if len(shown_names) < len(names) else ""
            out.append(f"external ({len(names)}): " + ", ".join(shown_names) + more)
        else:
            out.append(f"external: {len(names)} symbols outside the graph")

    n_dropped = len(dropped) + extra_dropped
    if n_dropped:
        where = Counter(h.path or "(no file)" for h in dropped).most_common(3)
        where_txt = ", ".join(f"{p} x{c}" for p, c in where)
        direct = sum(1 for h in dropped if h.depth <= 1)
        # say plainly how far they are: a bare "0 direct; requests.py x2" was read as two callers
        if not show_depth:
            detail = ""
        elif direct == 0:
            detail = "none direct, all 2+ hops away; "
        else:
            detail = f"{direct} direct, {n_dropped - direct} 2+ hops away; "
        out.append(f"+{n_dropped} more ({detail}{where_txt}) -- narrow with {narrow}")
    return "\n".join(out)


def _count_line(noun: str, hits: list[Hit], hidden_tests: int, max_depth: int) -> str:
    project = [h for h in hits if not h.external]
    files = len({h.path for h in project if h.path})
    parts = [f"{len(project)} {noun} in {files} file{'s' if files != 1 else ''}"]
    if max_depth > 1:
        direct = sum(1 for h in project if h.depth == 1)
        parts.append(f"{direct} direct, {len(project) - direct} up to {max_depth} hops")
    ext = len(hits) - len(project)
    if ext:
        parts.append(f"{ext} external")
    if hidden_tests:
        parts.append(f"{hidden_tests} in tests hidden (include_tests=true shows them)")
    return "; ".join(parts)


def _split_tests(hits: list[Hit], include_tests: bool) -> tuple[list[Hit], int]:
    if include_tests:
        return hits, 0
    kept = [h for h in hits if not h.test]
    return kept, len(hits) - len(kept)


# -- the tools ---------------------------------------------------------------------------------


def _is_test_node(node) -> bool:
    props = node.properties if isinstance(node, Node) else (node or {})
    return is_test(gq.node_file(props), props.get("qualified_name"))


def _base_methods(graph, center: Hit, limit: int = 4) -> list[Hit]:
    """The methods `center` overrides: same-named methods of the classes its class extends or
    implements (up to 4 levels up), nearest first."""
    if center.label != "Method" or not center.props.get("name"):
        return []
    rows = graph.ro_query(
        "MATCH (c)-[:HAS_METHOD]->(m:Entity {id: $id}) "
        "MATCH p = (c)-[:EXTENDS|IMPLEMENTS*1..4]->(a)-[:HAS_METHOD]->(b) "
        "WHERE b.name = m.name AND b.id <> m.id "
        "RETURN b, min(length(p)) AS d ORDER BY d LIMIT $limit",
        {"id": center.id, "limit": limit}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return make_hits(graph, [(r[0], {}) for r in rows])


def calls(graph, ref: str, direction: str, max_depth: int = 1, *, include_tests: bool = False,
          budget: int | None = None) -> str:
    """Callers (direction="callers") / callees (direction="callees") as compact text (for `ask`)."""
    center, ambiguous = resolve(graph, ref)
    if ambiguous:
        return ambiguous
    way = "upstream" if direction == "callers" else "downstream"
    test_node = None if include_tests else _is_test_node
    walk = gq.walk_levels(graph, center.id, way, max_depth, ("CALLS",),
                          limit=gq.DEFAULT_TRAVERSAL_LIMIT * 2, hidden=test_node)
    hits, hidden = _split_tests(hits_from_walk(graph, walk), include_tests)
    flagged = _mark_broken(hits, center, walk["edges"], way)
    with_sites = _attach_call_sites(hits, center, walk["edges"], direction)
    via_base = []
    if direction == "callers":
        # A call through the base class (`self.matches(...)` in BaseRoute, `route.matches(...)`
        # over a list of routes) resolves to the base method, yet dispatch runs this override:
        # its callers are this method's callers too, tagged with the base they go through.
        known = {center.id} | {h.id for h in hits}
        for base in _base_methods(graph, center):
            bwalk = gq.walk_levels(graph, base.id, way, max_depth, ("CALLS",),
                                   limit=gq.DEFAULT_TRAVERSAL_LIMIT, hidden=test_node)
            bhits, bhidden = _split_tests(hits_from_walk(graph, bwalk), include_tests)
            bhits = [h for h in bhits if h.id not in known]
            if not bhits:
                continue
            flagged += _mark_broken(bhits, base, bwalk["edges"], way)
            with_sites += _attach_call_sites(bhits, base, bwalk["edges"], direction)
            for h in bhits:
                h.via = f"via {base.short()}"
                known.add(h.id)
            hits += bhits
            hidden += bhidden
            walk["edges"] += bwalk["edges"]
            walk["truncated"] = walk["truncated"] or bwalk["truncated"]
            via_base.append(f"{sum(1 for h in bhits if h.depth == 1)} call it through the base method "
                            f"{base.qualified} ({base.location()}), which dispatches here [via {base.short()}]")
    noun = "callers" if direction == "callers" else "callees"
    head = [f"{noun} of {center_line(center)}", _count_line(noun, hits, hidden, max_depth), *via_base]
    if flagged or max_depth > 1:
        head.append(STATIC_NOTE)
    if with_sites and direction == "callees" and center.path:
        head.append(f"call lines are in {center.path}")
    if not hits:
        head[-1] = f"no {noun} in the graph" + (f" ({hidden} in tests hidden)" if hidden else "")
    if walk["truncated"]:
        head.append(f"(walk stopped at {gq.DEFAULT_TRAVERSAL_LIMIT * 2} nodes)")
    narrow = ("max_depth=1, " if max_depth > 1 else "") + 'budget=<more> or format="json"'
    return render(head, hits, budget=budget, edges=walk["edges"] if max_depth > 1 else None,
                  show_depth=max_depth > 1, show_test=include_tests,
                  narrow=narrow)


def impact(graph, ref: str, direction: str = "downstream", max_depth: int = gq.DEFAULT_MAX_DEPTH,
           edge_types=None, *, include_tests: bool = False, budget: int | None = None,
           limit: int = gq.DEFAULT_TRAVERSAL_LIMIT) -> str:
    if direction not in ("downstream", "upstream", "both"):
        raise ValueError(f"direction must be 'downstream', 'upstream', or 'both', got {direction!r}")
    center, ambiguous = resolve(graph, ref)
    if ambiguous:
        return ambiguous
    types = tuple(edge_types or gq.DEFAULT_IMPACT_EDGE_TYPES)
    dirs = ["upstream", "downstream"] if direction == "both" else [direction]
    sections = []
    for d in dirs:
        walk = gq.walk_levels(graph, center.id, d, max_depth, types, limit=limit)
        hits, hidden = _split_tests(hits_from_walk(graph, walk), include_tests)
        _mark_broken(hits, center, walk["edges"], d)
        what = "reaches it (upstream)" if d == "upstream" else "it reaches (downstream)"
        head = [f"impact of {center_line(center)}" if not sections else "",
                f"what {what}: " + _count_line("nodes", hits, hidden, max_depth),
                STATIC_NOTE if not sections else ""]
        head = [h for h in head if h]
        if walk["truncated"]:
            head.append(f"(stopped at limit={limit})")
        sections.append(render(
            head, hits, budget=(budget or DEFAULT_BUDGET) // len(dirs),
            edges=walk["edges"] if max_depth > 1 else None,
            show_depth=max_depth > 1, show_test=include_tests,
            narrow="max_depth=1, edge_types=[\"CALLS\"], budget=<more> or format=\"json\"",
        ))
    return "\n".join(sections)


def trace(graph, ref: str, max_depth: int | None = None, limit: int = gq.DEFAULT_TRAVERSAL_LIMIT, *,
          include_tests: bool = False, budget: int | None = None) -> str:
    center, ambiguous = resolve(graph, ref, prefer_callable=False)
    if ambiguous:
        return ambiguous
    result = gq.trace_entrypoint(graph, center.id, max_depth, limit)
    hits, hidden = _split_tests(make_hits(graph, [(n, {}) for n in result["functions"]]), include_tests)
    head = [f"trace of {center_line(center)}",
            _count_line("functions reached", hits, hidden, 1), STATIC_NOTE]
    for key, word in (("tables_read", "reads"), ("tables_written", "writes")):
        names = [t.get("name") or t.get("id") for t in result[key]]
        if names:
            head.append(f"{word} {len(names)} table(s): " + ", ".join(map(str, names[:20]))
                        + (f", +{len(names) - 20}" if len(names) > 20 else ""))
    if result["truncated"]:
        head.append(f"(stopped at limit={limit})")
    return render(head, hits, budget=budget, show_test=include_tests,
                  narrow='max_depth=2, budget=<more> or format="json"')


_LABEL_RANK = {label: 0 for label in (*gq.CALLABLE_LABELS, "Class", "Interface", "APIEndpoint", "Table")}


def locate(graph, name: str, kind: str | None = None, limit: int = 20, *, include_tests: bool = False,
           budget: int | None = None) -> str:
    nodes = gq.name_search(graph, name, kind, limit=max(limit * 5, 100))
    hits, hidden = _split_tests(make_hits(graph, [(n, {}) for n in nodes]), include_tests)
    low = name.lower()

    def rank(h: Hit):
        bare = str(h.props.get("name") or "").lower()
        return (h.external, h.label in ("Parameter", "Attribute"),
                0 if bare == low else 1 if bare.startswith(low) else 2,
                _LABEL_RANK.get(h.label, 1 if h.label in ("Module", "Package") else 2),
                h.path or "~", h.line or 0)

    hits.sort(key=rank)
    shown, rest = hits[:limit], hits[limit:]
    exact = sum(1 for h in hits if str(h.props.get("name") or "").lower() == low)
    head = [f"{len(hits)} symbol(s) named like {name!r}" + (f" (kind={kind})" if kind else "")
            + (f"; {exact} exact" if exact else "")
            + (f"; {hidden} in tests hidden" if hidden else "")
            + ("; pass an id below to related / path_between / get_entities" if hits else "")]
    for i, h in enumerate(shown):
        h.depth = i  # keep the relevance order through render()'s ranking
    return render(head, shown, budget=budget, show_label=True, show_test=include_tests,
                  extra_dropped=len(rest), narrow="kind=, a longer name, or limit=")
