"""`ask` on the explore surface: the answer carries the code itself.

The lesson from codegraph (colbymchenry/codegraph): an agent stops grepping and reading only when
the tool's answer IS the reading -- the verbatim, line-numbered source of the code the question
needs, in the `<n>\\t<line>` shape the Read tool gives, so the agent can cite it and edit from it
without opening the file. `ask`'s compact map (core/ask.py, core/compact.py) names the right
symbols and call lines; this module puts their source under that map:

    <the compact map: callers / callees / path / impact, as `ask` gives it>

    source -- verbatim, line-numbered like Read, checked against the files on disk:
    == pkg/svc.py
    -- Store.save  L20-22
    20\\tdef save(self, x: int) -> None:
    21\\t    y = x + 1
    22\\t    return sanitize(y)

What gets source depends on the question's traversal (ask.Plan.kind):

* a symbol, or "how does X work" (neighbourhood) -- X, any other symbols the question names, then
  the functions X calls, in the order it calls them;
* who calls X / what breaks if X changes / which endpoints reach X -- X, then each direct caller cut
  to its first line and the lines around each call (+/- _WINDOW);
* what does X call / impact downstream -- X, then its callees' bodies; trace X / a route -- two hops;
* the path from A to B -- each node on the path cut to its call into the next, then B's body;
* an ambiguous name -- each of its definitions; no symbol named -- the best lexical matches.

Every piece is checked against the file on disk (the repo the server runs in, else a registered
checkout of the graph). Unchanged lines are shown. A file whose lines differ from the graph's copy
gets no source, only a `⚠` line telling the agent to Read it, so what this hands over is always
safe to edit from. A file not found on disk is shown from the graph's copy and labelled so.

Size: `budget` tokens (x4 chars) for the whole answer, never more than _MAX_CHARS -- above ~25K
characters Claude Code moves a tool result into a file the agent has to Read back (codegraph
measured this). The map gets at most a quarter (_MAP_MAX_CHARS), except for list questions (who
calls / what reaches / which endpoints) where it may take _LIST_SHARE so the list is complete;
source fills the rest, most relevant first; a body longer than its cap shows its first lines and
says which lines it left out, and left-over room brings cut bodies back whole.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from auryn.core import ask as ask_mod
from auryn.core import compact as cx
from auryn.core import graph_queries as gq

DEFAULT_BUDGET = 4500  # tokens, ~18K chars: codegraph's answer size for a 150-500-file repo
_MAX_CHARS = 24_000
_MAP_MAX_CHARS = 4_000
_LIST_KINDS = ("callers", "endpoints", "impact")  # questions whose answer is a list of symbols
_LIST_SHARE = 0.6  # of the budget a list's map may take
_CENTER_LINES = 80  # the symbol the question is about
_BODY_LINES = 40  # every other body
_MIN_LINES = 6  # a body cut shorter than this to fit isn't worth showing
_WINDOW = 2  # lines shown each side of a call
_MAX_CALL_SITES = 3  # per caller
_MAX_NAMED = 6  # symbols named in one question
_LINE_MAX = 500  # a longer line (minified code) is clipped
_CONTAINER_LABELS = frozenset({"Class", "Interface", "Struct", "Trait", "Enum", "Module", "Package", "Namespace"})
_PATHISH = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.[A-Za-z0-9]{1,6}$")


@dataclass
class Piece:
    """Source to show for one symbol: its whole body (capped at `cap` lines), or `calls` -- the
    call lines to show with _WINDOW lines around each, plus the symbol's first line."""

    hit: cx.Hit
    note: str
    cap: int = _BODY_LINES
    calls: list[int] = field(default_factory=list)
    grow: bool = False  # the symbol the question is about: shown whole when it fits in half the room


class Disk:
    """The files a graph's paths point to, read once per answer. `roots` are the directories a
    repo-relative path is tried under, in order."""

    def __init__(self, roots):
        self.roots = [Path(r) for r in dict.fromkeys(str(r) for r in roots if r)]
        self._files: dict[str, list[str] | None] = {}

    def lines(self, path: str) -> list[str] | None:
        if path not in self._files:
            self._files[path] = self._read(path)
        return self._files[path]

    def _read(self, path: str) -> list[str] | None:
        p = Path(path)
        for cand in ([p] if p.is_absolute() else [r / p for r in self.roots]):
            try:
                if cand.is_file():
                    return cand.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
        return None


def explore(graph, query: str, budget: int | None = None, roots=()) -> str:
    """The explore answer for `query`: the compact map, then the source of what it names."""
    try:
        empty = not graph.ro_query("MATCH (n:Entity) RETURN 1 LIMIT 1", timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:  # a graph that was never written has no key at all
        empty = True
    if empty:
        return ("this graph is empty: the repo isn't indexed, so answer with Read/Grep here "
                "(the user can index it with `auryn ingest`)")
    total = min(_MAX_CHARS, cx.budget_chars(budget or DEFAULT_BUDGET))
    map_tokens = max(cx.MIN_BUDGET, min(_MAP_MAX_CHARS, total // 4) // cx.CHARS_PER_TOKEN)
    disk = Disk(roots)
    path = _named_file(graph, query)
    if path is not None:
        head = _file_map(graph, path, map_tokens)
        return head + "\n\n" + _file_source(path, disk, total - len(head) - 2)
    plan = ask_mod.route(graph, query, explore=True)
    if plan.kind == "none" or (plan.sym is not None and plan.sym.external) or (
            plan.kind in ("neighbourhood", "trace") and _loosely_named(plan)):
        hits = _lexical(graph, query, plan.sym)
        if hits:
            head = cx.render([f"no symbol named exactly; best matches for {', '.join(_words(query))}:"], hits,
                             budget=map_tokens, show_label=True, narrow="name one of them")
            pieces = [Piece(h, f"matches the question, {_span_note(h)}") for h in hits]
            return head + "\n\n" + render_source(pieces, disk, total - len(head) - 2)
    if plan.kind == "neighbourhood" and plan.sym.label in _FILE_LABELS and plan.sym.path:
        head = _file_map(graph, plan.sym.path, map_tokens)
        return head + "\n\n" + _file_source(plan.sym.path, disk, total - len(head) - 2)
    if plan.kind in _LIST_KINDS:
        # Who calls X / what reaches X: the complete list IS the answer, so the map gets the room it
        # needs (up to _LIST_SHARE of the budget) before any source. At a quarter of the default
        # budget a 33-caller list was cut at ~20 and agents re-asked and grepped (A/B round 2).
        map_tokens = max(map_tokens, int(total * _LIST_SHARE) // cx.CHARS_PER_TOKEN)
    head = ask_mod.answer(graph, plan, map_tokens)
    pieces = _pieces(graph, plan)
    body = render_source(pieces, disk, total - len(head) - 2) if pieces else ""
    return head + "\n\n" + body if body else head


# -- what to show --------------------------------------------------------------------------------


def _pieces(graph, plan: ask_mod.Plan) -> list[Piece]:
    kind, sym = plan.kind, plan.sym
    if kind == "route":
        return _trace_pieces(graph, plan.endpoint_id)
    if kind == "path":
        return _path_pieces(graph, sym, plan.other)
    if kind == "ambiguous":
        return _ambiguous_pieces(graph, plan.cands)
    center = Piece(sym, _span_note(sym), cap=_CENTER_LINES, grow=True)
    if kind in ("callers", "endpoints") or (kind == "impact" and plan.direction == "upstream"):
        return [center, *_caller_pieces(graph, sym)]
    if kind == "trace":
        return [center, *_callee_pieces(graph, sym, depth=2)]
    if kind in ("callees", "impact"):
        return [center, *_callee_pieces(graph, sym, depth=1)]
    named = [Piece(h, _span_note(h)) for h in _other_named(graph, plan, sym)]
    return [center, *named, *_callee_pieces(graph, sym, depth=1)]


def _span_note(h: cx.Hit) -> str:
    n = len(str(h.props.get("source") or "").splitlines())
    return f"L{h.line}-{h.line + n - 1}" if h.line is not None and n else h.location()


def _project(hits: list[cx.Hit]) -> list[cx.Hit]:
    return [h for h in hits if not h.external and not h.test and h.path]


def _caller_pieces(graph, sym: cx.Hit) -> list[Piece]:
    walk = gq.walk_levels(graph, sym.id, "upstream", 1, ("CALLS",), limit=gq.DEFAULT_TRAVERSAL_LIMIT)
    lines_by_caller: dict[str, list[int]] = {}
    for e in walk["edges"]:
        if e["to"] == sym.id:
            ls = (e.get("properties") or {}).get("lines") or []
            lines_by_caller.setdefault(e["from"], []).extend(x for x in ls if isinstance(x, int))
    out = []
    for h in sorted(_project(cx.hits_from_walk(graph, walk)), key=cx._rank_key):
        calls = sorted(set(lines_by_caller.get(h.id, [])))
        note = ("calls it at " + ", ".join(f"L{x}" for x in calls[:_MAX_CALL_SITES])
                + (f" (+{len(calls) - _MAX_CALL_SITES} more)" if len(calls) > _MAX_CALL_SITES else "")
                if calls else "calls it (no call line stored)")
        out.append(Piece(h, note, cap=12, calls=calls[:_MAX_CALL_SITES]))
    return out


def _callee_pieces(graph, sym: cx.Hit, depth: int) -> list[Piece]:
    """The project functions `sym` calls, in call order (first call line), hop 1 before hop 2."""
    walk = gq.walk_levels(graph, sym.id, "downstream", depth, ("CALLS",), limit=gq.DEFAULT_TRAVERSAL_LIMIT)
    first_call: dict[str, int] = {}
    for e in walk["edges"]:
        ls = [x for x in (e.get("properties") or {}).get("lines") or [] if isinstance(x, int)]
        if ls:
            first_call[e["to"]] = min(first_call.get(e["to"], 1 << 30), min(ls))
    hits = [h for h in _project(cx.hits_from_walk(graph, walk)) if h.label in gq.CALLABLE_LABELS]
    hits.sort(key=lambda h: (h.depth, h.inferred, first_call.get(h.id, 1 << 30), h.path or "", h.line or 0))
    return [Piece(h, (f"called at L{first_call[h.id]}" if h.id in first_call and h.depth == 1
                      else f"{h.depth} hops in") + f", {_span_note(h)}") for h in hits]


def _trace_pieces(graph, entry_id: str) -> list[Piece]:
    hits = _full_hits(graph, [entry_id])
    if not hits:
        return []
    entry = hits[0]
    if entry.label in gq.CALLABLE_LABELS:
        return [Piece(entry, _span_note(entry), cap=_CENTER_LINES, grow=True), *_callee_pieces(graph, entry, depth=2)]
    # An endpoint: its handler(s) carry the code.
    rows = graph.ro_query("MATCH (h)-[:EXPOSES_ENDPOINT]->(e:Entity {id: $id}) RETURN h.id LIMIT 3",
                          {"id": entry_id}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    out: list[Piece] = []
    for h in _full_hits(graph, [r[0] for r in rows if r and r[0]]):
        out += [Piece(h, f"handles {entry.props.get('name') or entry.id}, {_span_note(h)}", cap=_CENTER_LINES),
                *_callee_pieces(graph, h, depth=1)]
    return out


def _path_pieces(graph, a: cx.Hit, b: cx.Hit) -> list[Piece]:
    for directed, types in ((True, ["CALLS"]), (True, None), (False, None)):
        res = gq.shortest_path(graph, a.id, b.id, 8, directed, types)
        if res and res["found"]:
            break
    else:
        return [Piece(a, _span_note(a)), Piece(b, _span_note(b))]
    ids = [n["id"] for n in res["nodes"]]
    by_id = {h.id: h for h in _full_hits(graph, ids)}
    out = []
    for i, nid in enumerate(ids):
        h = by_id.get(nid)
        if h is None:
            continue
        nxt = res["edges"][i] if i < len(res["edges"]) else None
        calls = [x for x in ((nxt or {}).get("properties") or {}).get("lines") or [] if isinstance(x, int)]
        if nxt is not None and nxt["from"] == nid and calls:
            out.append(Piece(h, f"step {i + 1}: calls the next at L{calls[0]}", calls=calls[:1], cap=12))
        else:
            out.append(Piece(h, f"step {i + 1}, {_span_note(h)}"))
    return out


def _ambiguous_pieces(graph, cands: list[str]) -> list[Piece]:
    for c in cands:
        try:
            pool, _total = cx.resolve_hits(graph, c)
        except cx.SymbolNotFound:
            continue
        if len(pool) > 1:
            return [Piece(h, f"one of {len(pool)} named {c!r}, {_span_note(h)}") for h in _project(pool)[:_MAX_NAMED]]
    return []


_FILE_LABELS = frozenset({"Module", "File", "Package"})
_STOP = frozenset("""
during using into about across inside within through without whether their there them they when
where while also only just work works working done make makes made like have has should code
""".split())
_SUFFIX = re.compile(r"(ations?|ing|ed|es|s)$")


def _words(query: str) -> list[str]:
    """The question's content words, crudely stemmed (`generated` -> `generat`), identifiers split
    at `_` and camel humps, grammar and question words dropped."""
    out = []
    for word in re.findall(r"[A-Za-z][A-Za-z0-9]+", query):
        for part in re.split(r"_|(?<=[a-z])(?=[A-Z])", word):
            low = part.lower()
            if len(low) < 4 or low in ask_mod._GRAMMAR or low in ask_mod._DOMAIN or low in _STOP:
                continue
            root = _SUFFIX.sub("", low)
            out.append(root if len(root) >= 4 else low)
    return list(dict.fromkeys(out))


def _loosely_named(plan: ask_mod.Plan) -> bool:
    """The symbol came from a plain word (`cypher`), not a code-like name, in a question with other
    content words -- "how is the cypher query generated" is about generating queries, not `cypher`."""
    named = plan.named or ""
    acronym = named.isalpha() and named.isupper() and len(named) <= 5  # SQL, UI, API
    if f"`{named}`" in plan.query or (_CODE_LIKE.search(named) and not acronym):
        return False
    return len([w for w in _words(plan.query) if w not in named.lower()]) >= 2


def _lexical(graph, query: str, also: cx.Hit | None = None, limit: int = 4) -> list[cx.Hit]:
    """The project symbols whose qualified name, file path and doc share the most of the question's
    words -- from the full-text index (names, docs) and a name search per word."""
    words = _words(query)
    if not words:
        return []
    pool: dict[str, cx.Hit] = {}
    try:
        from auryn.core.graph_client import GraphWriter

        for h in _full_hits(graph, [f["id"] for f in GraphWriter(graph).fulltext_search(query, 40) if f.get("id")]):
            pool[h.id] = h
    except Exception:
        pass  # no full-text index: the name search below still runs
    for w in words[:6]:
        for h in cx.make_hits(graph, [(n, {}) for n in gq.name_search(graph, w, None, limit=40)]):
            pool.setdefault(h.id, h)
    if also is not None:
        pool.setdefault(also.id, also)

    def score(h: cx.Hit) -> tuple:
        hay = f"{h.qualified} {h.path or ''}".lower()
        doc = str(h.props.get("doc") or "")[:300].lower()
        in_name = sum(1 for w in words if w in hay)
        in_doc = sum(1 for w in words if w in doc and w not in hay)
        return (-(2 * in_name + in_doc), h.label not in gq.CALLABLE_LABELS, len(h.qualified)), in_name

    ranked = []
    for h in _project(list(pool.values())):
        if h.label in ("Parameter", "Attribute") or not h.props.get("source"):
            continue
        key, in_name = score(h)
        if in_name:
            ranked.append((key, h))
    ranked.sort(key=lambda kh: kh[0])
    return [h for _key, h in ranked[:limit]]


def _other_named(graph, plan: ask_mod.Plan, sym: cx.Hit) -> list[cx.Hit]:
    """Other symbols the question names exactly (`how does mutate_element reach render_scene`)."""
    ticked = set(re.findall(r"`([^`]+)`", plan.query))
    code = [c for c in plan.cands if c in ticked or _CODE_LIKE.search(c)]  # not plain words (`strategy`)
    found, _ = ask_mod._resolve_first(graph, code, _MAX_NAMED, skip_external=True)
    return [h for h, _named in found if h.id != sym.id and not h.test]


def _full_hits(graph, ids: list[str]) -> list[cx.Hit]:
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return []
    rows = graph.ro_query("MATCH (n:Entity) WHERE n.id IN $ids RETURN n", {"ids": ids},
                          timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    hits = {h.id: h for h in cx.make_hits(graph, [(r[0], {}) for r in rows])}
    return [hits[i] for i in ids if i in hits]


# -- a file named in the question ---------------------------------------------------------------


_CODE_LIKE = re.compile(r"[_.:]|[a-z][A-Z]")


def _named_file(graph, query: str) -> str | None:
    """The indexed file a question names (`pkg/core/tables.py`, or a unique `tables.py`) when it
    names no code-like symbol besides -- "who calls save in svc.py" is about `save`."""
    for m in re.finditer(r"[\w./-]+", query):
        tok = m.group(0).strip("./")
        if not _PATHISH.search(tok):
            continue
        rows = graph.ro_query(
            "MATCH (n:Entity) WHERE n.file_path = $p OR n.file_path ENDS WITH $tail "
            "RETURN DISTINCT n.file_path LIMIT 2",
            {"p": tok, "tail": "/" + tok}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        if len(rows) != 1:
            continue
        rest = query[: m.start()] + " " + query[m.end():]
        low = rest.lower()
        if any(_CODE_LIKE.search(c) for c in ask_mod._candidates(rest)) or any(
            p.search(low) for p in (ask_mod._CALLERS, ask_mod._CALLEES, ask_mod._IMPACT, ask_mod._ENDPOINTS,
                                    ask_mod._TRACE, ask_mod._PATH)):
            return None
        return rows[0][0]
    return None


def _file_map(graph, path: str, budget: int) -> str:
    """What the graph holds for a file: its symbols, one line each, by line."""
    types = gq._containment_types(graph)
    nodes = []
    if types:
        rows = graph.ro_query(
            f"MATCH (f:Entity {{file_path: $p}})-[:{types}*1..2]->(n) RETURN DISTINCT n LIMIT 300",
            {"p": path}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        nodes = [r[0] for r in rows]
    hits = [h for h in cx.make_hits(graph, [(n, {}) for n in nodes]) if h.label not in ("Parameter", "Attribute")]
    for h in hits:
        h.path = h.path or path
    head = [f"file {path}: {len(hits)} symbol(s) in the graph"]
    return cx.render(head, hits, budget=budget, show_label=True, narrow="ask about one symbol")


def _file_source(path: str, disk: Disk, room: int) -> str:
    """The file's current source, numbered as Read numbers it, cut to the room."""
    lines = disk.lines(path)
    if lines is None:
        return f"source: {path} is in the graph but not on disk here -- Read it where it lives"
    out = [f"source -- {path}, current on disk, line-numbered like Read:"]
    used = len(out[0]) + 1
    for i, code in enumerate(lines, 1):
        text = f"{i}\t{code[:_LINE_MAX]}"
        if used + len(text) + 1 > room - 160:
            out.append(f"… L{i}-{len(lines)} not shown ({len(lines) - i + 1} lines): ask about a symbol "
                       "in them, or Read those lines")
            break
        out.append(text)
        used += len(text) + 1
    return "\n".join(out)


# -- rendering -----------------------------------------------------------------------------------


def _stored(h: cx.Hit) -> tuple[list[str], int] | None:
    src, start = h.props.get("source"), h.line
    if not isinstance(src, str) or not src.strip() or not isinstance(start, int):
        return None
    return src.splitlines(), start


def _numbers(piece: Piece, n_lines: int, start: int, cap: int) -> tuple[list[int | None], int]:
    """The absolute line numbers to show (None = a `…` gap) and how many body lines were left out."""
    end = start + n_lines - 1
    if piece.calls:
        keep = {start}
        for c in piece.calls:
            keep.update(range(max(start, c - _WINDOW), min(end, c + _WINDOW) + 1))
        nums: list[int | None] = []
        prev = None
        for n in sorted(keep):
            if prev is not None and n != prev + 1:
                nums.append(None)
            nums.append(n)
            prev = n
        return nums, 0
    if n_lines <= cap:
        return list(range(start, end + 1)), 0
    return list(range(start, start + cap)), n_lines - cap


_MEMBER = re.compile(r"(async\s+)?def\s|(public|private|protected|internal|static|func|fn|function)\b")


def _container_outline(piece: Piece, lines: list[str], start: int) -> list[int | None]:
    """A class too long to show whole: its first lines, then each member's first line (the
    least-indented `def`/`public ...`/`func` lines), so the agent sees what to ask about next."""
    head = list(range(start, start + min(6, len(lines))))
    members = [(i, len(code) - len(code.lstrip())) for i, code in enumerate(lines[6:], start + 6)
               if _MEMBER.match(code.lstrip())]
    if not members:
        return head
    indent = min(d for _, d in members)
    picks = [i for i, d in members if d == indent][: max(0, piece.cap - len(head))]
    return head + [None] + picks


def _same_line(mine: str, theirs: str, first: bool, last: bool) -> bool:
    """Whether a stored source line is still the disk's line. An ingestor stores a definition from
    its first token to its last, so the stored first line can be the END of the disk's line
    (`({` of `const ChatInterface = ({`, an unindented `def`) and the last line its START (`}` of
    `};`); what's shown is always the disk's whole line."""
    a, b = mine.strip(), theirs.strip()
    if a == b:
        return True
    if not a:
        return False
    if first and last:
        return a in b
    return (first and b.endswith(a)) or (last and b.startswith(a))


def _render_piece(piece: Piece, disk: Disk, cap: int) -> tuple[str, str | None]:
    """(text, status) where status is None (fine), "graph" (no file on disk) or "stale"."""
    h = piece.hit
    stored = _stored(h)
    title = f"-- {h.short()}  {piece.note}"
    if stored is None:
        return "", None
    lines, start = stored
    on_disk = disk.lines(h.path) if h.path else None
    outline = not piece.calls and h.label in _CONTAINER_LABELS and len(lines) > cap
    if outline:
        nums, left_out = _container_outline(Piece(h, piece.note, cap=cap), lines, start), 0
    else:
        nums, left_out = _numbers(piece, len(lines), start, cap)
    if on_disk is not None:
        for n in (x for x in nums if x is not None):
            i = n - start
            mine = lines[i] if 0 <= i < len(lines) else None
            theirs = on_disk[n - 1] if 0 <= n - 1 < len(on_disk) else None
            if mine is None or theirs is None or not _same_line(mine, theirs, i == 0, i == len(lines) - 1):
                return title, "stale"
    status = None if on_disk is not None else "graph"
    out = [title + ("  (graph copy: file not on disk here)" if status else "")]
    for n in nums:
        if n is None:
            out.append("…")
            continue
        code = on_disk[n - 1] if on_disk is not None else lines[n - start]
        out.append(f"{n}\t{code[:_LINE_MAX]}")
    if outline:
        out.append(f"… outline of L{start}-{start + len(lines) - 1}: first lines and each member's first "
                   "line; ask about a member for its body")
    elif left_out:
        first = start + len(lines) - left_out
        out.append(f"… L{first}-{start + len(lines) - 1} not shown ({left_out} lines): "
                   f"ask(\"{h.short()}\") with budget=<more>, or Read those lines")
    return "\n".join(out), status


def render_source(pieces: list[Piece], disk: Disk, room: int) -> str:
    """The pieces grouped by file (files in first-appearance order, pieces by line), most relevant
    kept first when the room runs out."""
    header = "source -- verbatim, line-numbered like Read, checked against the files on disk:"
    used = len(header) + 1 + 160  # room kept for the "+N more" line
    seen: set[str] = set()
    kept: list[tuple[Piece, str]] = []
    stale: list[str] = []
    dropped: list[Piece] = []
    for piece in pieces:
        h = piece.hit
        if h.id in seen or not h.path:
            continue
        seen.add(h.id)
        if h.path in stale:
            continue
        text, status = _render_piece(piece, disk, piece.cap)
        if piece.grow and status is None and "not shown (" in text:
            whole, _ = _render_piece(piece, disk, 1 << 20)
            if used + len(whole) <= room // 2:
                text = whole
        if status == "stale":
            stale.append(h.path)
            continue
        if not text:
            continue
        cost = len(text) + 1 + len(h.path) + 4
        if used + cost > room and not piece.calls:
            # Cut the body to what fits, if that still says something.
            fit = (room - used - len(h.path) - 200) // 60
            if fit >= _MIN_LINES:
                text, _ = _render_piece(piece, disk, min(piece.cap, fit))
                cost = len(text) + 1 + len(h.path) + 4
        if used + cost > room:
            dropped.append(piece)
            continue
        used += cost
        kept.append((piece, text))
    # The caps keep one long body from crowding out the rest; with room left over, the cut bodies
    # come back whole, most relevant first (agents otherwise Read exactly the lines left out).
    for i, (piece, text) in enumerate(kept):
        if "not shown (" not in text and "… outline of" not in text:
            continue
        whole, status = _render_piece(piece, disk, 1 << 20)
        if status is None and used + len(whole) - len(text) <= room:
            used += len(whole) - len(text)
            kept[i] = (piece, whole)
    if not kept and not stale:
        return ""
    out = [header]
    files: dict[str, list[tuple[Piece, str]]] = {}
    for piece, text in kept:
        files.setdefault(piece.hit.path, []).append((piece, text))
    for path, group in files.items():
        out.append(f"== {path}")
        out.extend(text for _p, text in sorted(group, key=lambda pt: pt[0].hit.line or 0))
    for path in stale:
        out.append(f"⚠ {path} changed since the last sync: its source is left out -- Read it for the current code")
    if dropped:
        names = ", ".join(f"{p.hit.short()} {p.hit.location()}" for p in dropped[:4])
        out.append(f"+{len(dropped)} more not shown ({names}{', ...' if len(dropped) > 4 else ''}) "
                   "-- ask about one of them, or budget=<more>")
    return "\n".join(out)
