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

import math
import re
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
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


class SymbolNotFound(LookupError):
    pass


def budget_chars(budget: int | None) -> int:
    b = DEFAULT_BUDGET if budget is None else int(budget)
    return max(MIN_BUDGET, min(MAX_BUDGET, b)) * CHARS_PER_TOKEN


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
    sites: list[str] = field(default_factory=list)  # `related`: the calls that connect it, one line each
    via_broken: bool = False  # reached only through calls that fail as written
    show_id: bool = False  # its line adds the id: the name alone names several symbols (_show_ids)

    @property
    def qualified(self) -> str:
        if self.label == "CodeRef":  # a docs placeholder answers no lookup by name: its id is what to pass on
            return self.id
        return str(self.props.get("qualified_name") or self.props.get("name") or self.id)

    def short(self) -> str:
        """The qualified name with the file's own module prefix removed (the file is already
        printed as the group header), e.g. `GraphRAG.completion` under graphrag_sdk/api/main.py,
        `Store::commit` under shop/src/store.rs."""
        qn = self.qualified
        if not self.path:
            return qn
        for sep in (":", "::", "#"):
            if qn.startswith(self.path + sep):
                return qn[len(self.path) + len(sep):]
        for prefix in _module_prefixes(self.path):
            if qn.startswith(prefix + ".") and len(qn) > len(prefix) + 1:
                return qn[len(prefix) + 1:]
        if self.path.endswith(".rs"):
            # `crate::module::path::Item`: the crate's name need not be a directory of the file's path
            crate, _, inner = qn.partition("::")
            for prefix in _module_prefixes(re.sub(r"/mod\.rs$", ".rs", self.path)):
                if inner.startswith(module := prefix.replace(".", "::") + "::") and len(inner) > len(module):
                    return inner[len(module):]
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


_hit_ids: ContextVar[set[str] | None] = ContextVar("hit_ids", default=None)


@contextmanager
def collect_hit_ids():
    """Collect the id of every node a compact answer read into a Hit -- shown, or summarised in a
    count / "+N more" tail -- so a caller can tell which projects the answer touched without
    scraping its text."""
    ids: set[str] = set()
    token = _hit_ids.set(ids)
    try:
        yield ids
    finally:
        _hit_ids.reset(token)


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
                        line=gq.node_line(props), **extra))
    for h, path in zip(hits, gq.node_files(graph, [h.props for h in hits])):
        h.path = path
        h.external = gq.is_external(h.props)
        h.test = gq.is_test(path, h.props.get("qualified_name"), h.props.get("test_role"))
    if (collected := _hit_ids.get()) is not None:
        collected.update(h.id for h in hits)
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
    """The symbols an id OR a name refers to, narrowed by preferring callables, then code over a doc
    section named by its heading ("## Ledger" next to `class Ledger`), then project code, then
    non-test code. Returns (pool, total matches before narrowing). Raises SymbolNotFound
    when nothing matches. A `total` at the lookup cap means the rows may be truncated (see
    gq.lookup_truncated), so callers must not read a pool of one as the only candidate."""
    nodes = gq.find_symbol(graph, ref)
    if not nodes:
        raise SymbolNotFound(
            f"no symbol {ref!r} in this graph -- try locate(name=...) for a substring search"
        )
    hits = make_hits(graph, [(n, {}) for n in nodes])
    pool = hits
    for keep in (
        (lambda h: h.label in gq.CALLABLE_LABELS) if prefer_callable else None,
        lambda h: h.label not in gq.DOC_LABELS,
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
    if len(pool) == 1 and not gq.lookup_truncated(total):
        return pool[0], None
    return None, ambiguous_text(ref, pool, total=total)


def needs_id(pool: list[Hit], total: int) -> set[str]:
    """The ids of an ambiguous reference's candidates that only their id can pick: another has the same
    qualified name, or it has none and another has the same name (a bare name finds every one of them).
    Every one, when the lookup's `total` rows were cut at the cap: what is past it is unknown."""
    if gq.lookup_truncated(total):
        return {h.id for h in pool}
    qualified = Counter(h.qualified for h in pool)
    named = Counter(h.props.get("name") for h in pool)
    return {h.id for h in pool
            if qualified[h.qualified] > 1 or (not h.props.get("qualified_name") and named[h.props.get("name")] > 1)}


def ambiguous_text(ref: str, pool: list[Hit], total: int, show: int = 12) -> str:
    by_id = needs_id(pool, total)
    if gq.lookup_truncated(total):  # the lookup stopped at its cap: there may be more
        count = f"at least {total}"
    else:
        count = str(len(pool))
    lines = [f"{ref!r} matches {count} symbols; call again with one qualified name (or id):"]
    for h in sorted(pool, key=lambda h: (h.test, h.external, h.path or "~", h.line or 0))[:show]:
        tail = f"  id={h.id}" if h.id in by_id else ""
        lines.append(f"  {h.qualified}  {h.label}  {h.location()}{tail}")
    if len(pool) > show:
        lines.append(f"  +{len(pool) - show} more")
    if total > len(pool):
        lines.append(f"  ({total - len(pool)} weaker matches hidden: tests, external or non-callable)")
    return "\n".join(lines)


# -- budgeted rendering ------------------------------------------------------------------------


def _rank_key(h: Hit):
    return (h.test, h.external, h.depth, h.inferred, h.path or "~", h.line or 0)


def _site_text(lines: list[int], code: str | None, path: str | None = None) -> str:
    """One call site, the line under a node: `call L12: save(x)  (+1: L40)`. `path` when the line is in
    neither the file the node is listed under nor the one the head names."""
    first, rest = lines[0], lines[1:]
    site = f"      call {path}:{first}" if path else f"      call L{first}"
    if code:
        code = " ".join(code.split())
        site += ": " + (code if len(code) <= _SITE_CODE_MAX else code[: _SITE_CODE_MAX - 1] + "…")
    if rest:
        shown = ", ".join(f"L{n}" for n in rest[:_SITE_MORE_MAX])
        site += f"  (+{len(rest)}: {shown}{', …' if len(rest) > _SITE_MORE_MAX else ''})"
    return site


def _reach_tags(h: Hit, show_depth: bool) -> str:
    """How an external symbol was reached, as `_node_text` says it for the others."""
    return (f" [{h.via}]" if h.via else "") + (f" (hop {h.depth})" if show_depth and h.depth > 1 else "")


def _node_text(h: Hit, *, show_depth: bool, show_label: bool, show_test: bool) -> str:
    line = f"L{h.line}" if h.line is not None else "-"
    text = f"  {line}  {h.display()}"
    if show_label:
        text += f"  {h.label}"
    if h.show_id:
        text += f"  id={h.id}"
    if h.via:
        text += f" [{h.via}]"
    if h.inferred:
        text += " [inferred]"
    if show_depth and h.depth > 1:
        text += f" (hop {h.depth})"
    if show_test and h.test:
        text += " [test]"
    if h.call_lines:
        text += "\n" + _site_text(h.call_lines, h.call_code) + (f"  [!] {h.call_flag}" if h.call_flag else "")
    for site in h.sites:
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
    uncut: bool = False,
) -> str:
    """The shared layout: `head` lines, then hits grouped by file in rank order until the budget
    runs out, then edges between the nodes shown, then external symbols on one line, then a
    "+N more" tail naming where the rest are and how to narrow. `uncut` prints every hit, the external
    ones with their tags: for a tool with no `budget` argument, whose reader could not ask for the rest."""
    limit = math.inf if uncut else budget_chars(budget)
    out = list(head)
    used = sum(len(s) + 1 for s in out)
    project = sorted((h for h in hits if not h.external), key=_rank_key)
    external = sorted((h for h in hits if h.external), key=lambda h: (h.depth, h.qualified, h.id))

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
        # `httpx.get` and `requests.get` are both `get` where only the short name is kept: those show their id
        alike = Counter(name for name, _id in {(h.qualified, h.id) for h in external})
        names = list(dict.fromkeys((h.id if alike[h.qualified] > 1 else h.qualified)
                                   + (_reach_tags(h, show_depth) if uncut else "") for h in external))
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
        detail = f"{direct} direct; " if show_depth else ""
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


def calls(graph, ref: str, direction: str, max_depth: int = 1, *, include_tests: bool = False,
          budget: int | None = None) -> str:
    """Callers (direction="callers") / callees (direction="callees") as compact text (for `ask`)."""
    center, ambiguous = resolve(graph, ref)
    if ambiguous:
        return ambiguous
    walk = gq.walk_levels(graph, center.id, "upstream" if direction == "callers" else "downstream",
                          max_depth, ("CALLS",), limit=gq.DEFAULT_TRAVERSAL_LIMIT * 2)
    hits, hidden = _split_tests(hits_from_walk(graph, walk), include_tests)
    flagged = _mark_broken(hits, center, walk["edges"], "upstream" if direction == "callers" else "downstream")
    with_sites = _attach_call_sites(hits, center, walk["edges"], direction)
    noun = "callers" if direction == "callers" else "callees"
    head = [f"{noun} of {center_line(center)}", _count_line(noun, hits, hidden, max_depth)]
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
    # tables_mapped: the tables its ORM models map to -- MAPS_TO carries no read/write direction.
    for key, word in (("tables_read", "reads"), ("tables_written", "writes"),
                      ("tables_mapped", "uses ORM models mapped to")):
        names = [t.get("name") or t.get("id") for t in result[key]]
        if names:
            head.append(f"{word} {len(names)} table(s): " + ", ".join(map(str, names[:20]))
                        + (f", +{len(names) - 20}" if len(names) > 20 else ""))
    if result["truncated"]:
        head.append(f"(stopped at limit={limit})")
    return render(head, hits, budget=budget, show_test=include_tests,
                  narrow='max_depth=2, budget=<more> or format="json"')


def _show_ids(graph, hits: list[Hit], kind: str | None) -> None:
    """Mark the hits whose printed name, passed back to a tool, would not pick them alone, so their line
    adds the id: the graph has others of that name, or the line cuts it short. No name leads to a
    Parameter, and its id repeats the whole signature: only a search for parameters shows those. A document
    or a section always shows its id: code of its name, in any case, answers first (find_symbol)."""
    printed = {h.id: h.short() for h in hits if h.label not in ("Parameter", *gq.DOC_LABELS)}
    picked = gq.symbols_named(graph, [(str(h.props.get("name") or ""), printed[h.id]) for h in hits if h.id in printed])
    for h in hits:
        if h.label == "Parameter":
            h.show_id = kind == "Parameter"
        elif h.label in gq.DOC_LABELS:
            h.show_id = True
        else:
            picks = printed[h.id] == h.id or picked[printed[h.id]] == {h.id}  # a docs placeholder prints its id
            h.show_id = not picks or printed[h.id] not in h.display()


def locate(graph, name: str, kind: str | None = None, limit: int = 20, *, include_tests: bool = False,
           budget: int | None = None) -> str:
    hits, hidden, capped = gq.locate_matches(
        graph, name, kind,
        lambda nodes: [(h, h.test) for h in make_hits(graph, [(n, {}) for n in nodes])],
        limit, include_tests=include_tests,
    )
    hits.sort(key=lambda h: gq.locate_rank(name, h.props, h.label, h.path))
    shown, rest = hits[:limit], hits[limit:]
    exact = sum(1 for h in hits if gq.name_match(name, h.props) == 0)
    head = [f"{len(hits)} symbol(s) named like {name!r}" + (f" (kind={kind})" if kind else "")
            + (f"; {exact} exact" if exact else "")
            + (f"; {hidden} in tests hidden" if hidden else "")
            + (f"; {gq.LOCATE_CAPPED_HINT}" if capped else "")
            + ("; pass a name below (its id, where shown) to related / path_between" if hits else "")]
    _show_ids(graph, shown, kind)
    for i, h in enumerate(shown):
        h.depth = i  # keep the relevance order through render()'s ranking
    return render(head, shown, budget=budget, show_label=True, show_test=include_tests,
                  extra_dropped=len(rest), narrow="kind=, a longer name, or limit=")


# -- related: one line per node, nothing cut ---------------------------------------------------

_MAX_NODE_SITES = 3  # call sites printed under one node (a node may call several members of a class)
# For each node m of $shown: how many calls join it to $own, and the first ones, the only ones printed. A node can be
# joined to thousands of a big file's functions. A call to a method of $across counts for the nodes of $dispatched only.
_CALLS_WITH = ("MATCH (m:Entity) WHERE m.id IN $shown MATCH {calls} WHERE n.id IN $own AND size(r.lines) > 0 "
               "AND (NOT n.id IN $across OR m.id IN $dispatched) WITH m, n, r ORDER BY r.lines, n.id "
               f"WITH m, count(r) AS total, collect(r)[0..{_MAX_NODE_SITES}] AS first "
               "RETURN m.id, total, [c IN first | [startNode(c).id, endNode(c).id, properties(c)]]")
_CALLS_IN = _CALLS_WITH.replace("{calls}", "(m)-[r:CALLS]->(n:Entity)")
_CALLS_OUT = _CALLS_WITH.replace("{calls}", "(m)<-[r:CALLS]-(n:Entity)")
_SHOWN_CHUNK = 500
_OTHER_IN = "MATCH (n:Entity {id: $id})<-[r]-() WHERE NOT type(r) IN $followed RETURN type(r), count(*)"
_OTHER_OUT = "MATCH (n:Entity {id: $id})-[r]->() WHERE NOT type(r) IN $followed RETURN type(r), count(*)"


def _related_call_sites(graph, center: Hit, own: dict[str, bool], pairs: list[tuple[dict, Hit]],
                        direction: str) -> None:
    """Print under each node the calls that connect it DIRECTLY to `own`, {id: is it callable} of the
    center and, for a class or file, its members. Every site is read from the CALLS edge between those two
    nodes, never matched by name; for a caller reached across dispatch, that edge goes to the interface or
    base method the call was written against. A caller's line is in its own file. A callee's is in the file
    of `own` that calls it, named when the head doesn't: another file than the center's, or an answer that
    mixes callers and callees."""
    for way in ("in", "out"):
        near = {h.id: (rec, h) for rec, h in pairs
                if (rec.get("direction") or direction) in (way, "both") and not h.external and _hops(rec, way) <= 1}
        if not near:
            continue
        across: set[str] = set()
        if way == "in" and any(rec.get("via_dispatch") for rec, _ in near.values()):
            ifaces, bases = gq._dispatch_sources(graph, sorted(i for i, callable_ in own.items() if callable_))
            across = {*ifaces, *bases} - own.keys()
        params = {"own": sorted({*own, *across}), "across": sorted(across),
                  "dispatched": sorted(i for i, (rec, _) in near.items() if rec.get("via_dispatch"))}
        shown_ids, totals, edges = sorted(near), {}, []
        for i in range(0, len(shown_ids), _SHOWN_CHUNK):
            for nid, total, first in graph.ro_query(
                    _CALLS_IN if way == "in" else _CALLS_OUT, {**params, "shown": shown_ids[i:i + _SHOWN_CHUNK]},
                    timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set:
                totals[nid] = total
                edges += [gq.serialize_edge_lean(a, b, "CALLS", props) for a, b, props in first]
        sites: dict[str, list[tuple]] = {}
        for e in gq._add_call_evidence(graph, edges):
            h = near[e["from"] if way == "in" else e["to"]][1]
            lines = [n for n in e.get("lines") or [] if isinstance(n, int)]
            if not lines:
                continue
            path = e.get("file") if way == "out" else None
            if direction == "out" and path == center.path:
                path = None
            code = next((s["code"] for s in e.get("sites") or [] if s["line"] == lines[0]), None)
            sites.setdefault(h.id, []).append((path or "", lines, code))
        for hid, found in sites.items():
            found.sort(key=lambda site: site[:2])
            shown = [_site_text(lines, code, path) for path, lines, code in found]
            if totals[hid] > len(found):
                shown.append(f"      +{totals[hid] - len(found)} more calls")
            near[hid][1].sites += shown


def _hops(rec: dict, way: str) -> int:
    """How many links away a `related` record is in the direction `way`; 1 when the walk didn't record it."""
    return int((rec.get("hops") or {}).get(way) or rec.get("hop") or 1)


def _related_tag(rec: dict, direction: str, calls: bool) -> str:
    """What a node has to do with the center, where the title alone doesn't say: the member of a class or
    file it calls or is called by (`calls save`; `reaches save` when through other functions), the links it
    is joined by when not by calls (`DEPENDS_ON`; `EXTENDS Base`), or, in an answer for both directions,
    which of the two it is."""
    tags = ["via interface"] if rec.get("via_dispatch") else []
    members, links, label = rec.get("members") or {}, rec.get("links") or {}, rec.get("label")
    roles = []
    for way, role, near, far in (("in", "caller", "calls", "reaches"), ("out", "callee", "called by", "reached from")):
        by = "/".join(links.get(way, ()))
        at = f" at hop {_hops(rec, way)}" if rec.get("hops") else ""  # the line's own `(hop N)` is the nearer one's
        if way in members:
            names = members[way]["names"]
            named = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
            if _hops(rec, way) > 1:
                tags.append(f"{far} {named}" + (f" by {by}" if by else "") + at)
            else:
                tags.append((f"{by}{'' if way == 'in' else ' of'} {named}" if by else f"{near} {named}") + at)
        elif by:
            tags.append(f"{by} {way}{at}" if direction == "both" else by)
        elif direction == "both" and not members and (rec.get("direction") or "both") in (way, "both"):
            roles.append(role + at)
    if roles:
        tags.append(" and ".join(roles) if calls else rec.get("direction") or "both")
    if links and label and label not in gq.CALLABLE_LABELS:
        tags.append(label)
    return "; ".join(tags)


def _other_links(graph, node_id: str, direction: str, followed: list[str]) -> str | None:
    """The links `related` did not follow when none was named (all but the types `followed`), counted by type,
    so a node that is imported, or that only tests run, does not read as unused."""
    counts: Counter = Counter()
    for d, cypher in (("in", _OTHER_IN), ("out", _OTHER_OUT)):
        if direction in (d, "both"):
            for t, n in graph.ro_query(cypher, {"id": node_id, "followed": followed},
                                       timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set:
                counts[str(t)] += int(n)
    if not counts:
        return None
    most = sorted(counts.items(), key=lambda c: (-c[1], c[0]))  # by name too: equal counts come back in any order
    listed = ", ".join(f"{t} {n}" for t, n in most[:6])
    return f"other links here, not followed: {listed} -- pass edge_types=[...] to follow them"


_CALL_NOUNS = {"in": "callers", "out": "callees", "both": "callers and callees"}
_USE_NOUNS = {"in": "callers and other links", "out": "callees and other links", "both": "callers, callees and other links"}


def related(graph, result: dict, *, direction: str, default_edges: bool,
            limit: int = gq.DEFAULT_TRAVERSAL_LIMIT, own: dict[str, bool] | None = None) -> str:
    """`related` as text: every node found, one line each (`L<line>  name(signature)`) under its
    file, direct callers/callees with their call line, deeper ones tagged `(hop N)`, tests last and
    tagged. Nothing is cut: a walk that hit `limit` says so. Hops (`hop`) and interface/base
    dispatch (`via_dispatch`) are shown when the walk recorded them. `default_edges`: no edge type was named;
    `own` is then what `related_uses` returns with the answer."""
    center, _ = resolve(graph, result["center"]["id"])
    edge_types = list(result.get("edge_types") or [])
    calls = default_edges or [str(t).upper() for t in edge_types] == ["CALLS"]
    records = result["related"]
    # A plain walk returns the set it reached, not how far away each node is: say nothing about hops then.
    hops_known = any("hop" in rec for rec in records)
    max_depth = int(result.get("max_depth") or 1) if hops_known else 1
    hits = make_hits(graph, [(rec, {"depth": int(rec.get("hop") or 1), "via": _related_tag(rec, direction, calls)})
                             for rec in records])
    linked = sum(1 for rec in records if rec.get("links"))
    if calls:
        _related_call_sites(graph, center, own or {center.id: True}, list(zip(records, hits)), direction)
        noun = (_USE_NOUNS if linked else _CALL_NOUNS)[direction]
        title = f"{noun} of {center_line(center)}"
    else:
        noun = "nodes"
        title = f"{'/'.join(edge_types) or 'any'} links ({direction}) of {center_line(center)}"
    head = [title, _count_line(noun, hits, 0, max_depth if calls else 1)]
    if linked:
        head[-1] += f"; {linked} not by calls alone, tagged with the link"
    if result.get("through_members"):
        head[-1] += f"; of it and its {result['through_members']} methods/functions (links between them left out)"
    if not hits:  # with a hint the graph is known to miss some, so don't say it has none
        head[-1] = f"no {noun} {'found' if result.get('hint') else 'in the graph'}"
    if result.get("hint"):
        head.append(result["hint"])
    if calls and not default_edges and center.label not in (*gq.CALLABLE_LABELS, "Project"):
        head.append("(its own calls only -- leave `edge_types` blank to add those of its methods/functions)")
    if result.get("truncated") and not result.get("server_capped"):  # a higher limit would not help then: see the hint
        head.append(f"(walk stopped at limit={limit} nodes{' each way' if direction == 'both' else ''} "
                    "-- raise `limit` to see the rest)")
    if default_edges:
        other = _other_links(graph, center.id, direction, edge_types)
        if other:
            head.append(other)
    return render(head, hits, budget=None, uncut=True, show_depth=max_depth > 1,
                  show_label=not calls, show_test=True)
