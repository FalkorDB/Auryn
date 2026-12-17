"""`ask` under the explore tool profile (AURYN_MCP_TOOLS=explore): the answer carries the code itself.

An agent stops grepping and reading only when the tool's answer IS the reading -- the verbatim,
line-numbered source of the code the question needs, in the `<n>\\t<line>` shape the Read tool gives,
so the agent can cite it and edit from it without opening the file. `ask`'s compact map (core/ask.py,
core/compact.py) names the right symbols and call lines; this module puts their source under that map:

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
* subtypes / supertypes of a type, an inheritance chain, a common supertype, the most-implemented
  types -- the type asked about as an outline, then each listed type's declaration lines
  (`class HTTPTransport(BaseTransport):`), which show how it inherits;
* an ambiguous name -- each of its definitions; no symbol named -- the best lexical matches.

Every piece is checked against the file on disk (the repo the server runs in, else a registered
checkout of the graph). Unchanged lines are shown. A file whose lines differ from the graph's copy
gets no source, only a `⚠` line telling the agent to Read it, so what this hands over is always
safe to edit from; a body cut short whose left-out lines changed keeps the lines it shows, with that
`⚠` line. A file not found on disk is shown from the graph's copy and labelled so.

Size: `budget` tokens (x4 chars) for the whole answer, never more than _MAX_CHARS -- above ~25K
characters Claude Code moves a tool result into a file the agent has to Read back. The map gets at
most a quarter (_MAP_MAX_CHARS), except for list questions (who calls / what reaches / which
endpoints) where it may take _LIST_SHARE so the list is complete; source fills the rest, most
relevant first; a body longer than its cap shows its first lines and says which lines it left out,
and left-over room brings cut bodies back whole.
"""

from __future__ import annotations

import functools
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple

from auryn.core import ask as ask_mod
from auryn.core import comments
from auryn.core import compact as cx
from auryn.core import graph_queries as gq
from auryn.core.embeddings.documents import CONTAINER_LABELS
from auryn.core.graph_client import GraphWriter, _owned_by
from auryn.core.registry import discover_git_languages
from auryn.ingestors.docs.matching import MEMBER_LABELS

DEFAULT_BUDGET = 4500  # tokens (~18K characters)
_MAX_CHARS = 24_000
_MAP_MAX_CHARS = 4_000
# questions whose answer is a list of symbols
_LIST_KINDS = ("callers", "endpoints", "impact", "subtypes", "supertypes", "hierarchy", "most")
_LIST_SHARE = 0.6  # of the budget a list's map may take
_CENTER_LINES = 80  # the symbol the question is about
_BODY_LINES = 40  # every other body
_CALLER_LINES = 12  # a caller whose call lines aren't stored
_MIN_CUT_LINES = 6  # a body cut shorter than this to fit isn't worth showing
_WINDOW = 2  # lines shown each side of a call
_OUTLINE_LINES = 20  # a type a hierarchy question is about: longer ones become an outline
_OUTLINE_HEAD = 6  # an outline's first lines, before each member's first line
_HEAD_LINES = 4  # a listed type's declaration, at most
_MAX_HEADS = 40  # listed types given their declaration
_MAX_MOST = 5  # the types with the most subtypes given source
_MAX_HANDLERS = 3  # an endpoint's handlers given source
_MAX_CALL_SITES = 3  # per caller
_MAX_NAMED = 6  # symbols named in one question
_LINE_MAX = 500  # a longer line (minified code) is cut, and marked as cut (see _shown)
_WHOLE = 1 << 20  # a cap no body reaches: the whole body
_TAIL_RESERVE = 160  # room kept for the closing "+N more" or "… not shown" line
_CUT_OVERHEAD = 200  # a cut body's title, file header and "not shown" line
_CUT_LINE_CHARS = 60  # a source line's length, on average, when cutting a body to fit
_DROPPED_NAMED = 4  # pieces left out that the "+N more" line names
_FILE_SYMBOLS = 300  # a named file's symbols listed
# The kinds whose long body becomes an outline of its members (see _container_outline): the types
# that hold methods and the module-like containers. Not documents.CONTAINER_LABELS: that set leaves
# the types out, and a File's own source isn't stored.
_OUTLINED_LABELS = frozenset({"Class", "Interface", "Struct", "Trait", "Enum", "Module", "Package", "Namespace"})
# The nodes that stand for one file: named alone, the answer is the file. A Namespace spans files.
_FILE_LABELS = CONTAINER_LABELS - {"Namespace"}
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
    head: bool = False  # the declaration lines only (a type in a hierarchy list), never regrown


def _shown(code: str) -> str:
    """A source line as shown: whole, or cut at _LINE_MAX with a mark, so a cut line is never taken for
    the whole line and edited from."""
    if len(code) <= _LINE_MAX:
        return code
    return f"{code[:_LINE_MAX]} … [line cut at {_LINE_MAX} of {len(code)} chars: Read it before editing]"


def _split_lines(text: str) -> list[str]:
    """The lines of `text` as the Read tool numbers them: split at "\\n" only (a form feed, a U+2028
    or a lone "\\r" inside a line starts no new one), a "\\r" before it dropped, and no empty line
    after a final newline."""
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    if lines[-1] == "":
        lines.pop()
    return lines


class Disk:
    """The files a graph's paths point to, read once per answer. `roots` are the directories a
    repo-relative path is tried under, in order. A path is read only where it lands inside its root once
    `..` and symlinks are followed, so a graph path never reads a file outside the checkout. With `owners`
    (Project id -> the root of the checkout that holds it, see owners_of) and the graph's Project ids, a
    node's path is read under its own project's root only: two repos of a graph can share a path, and
    another repo's file is never this one's, however alike. `claimed` are the roots of the checkouts
    registered to the graph. A node whose project has no checkout here, or whose project is not known
    (`projects` None: the lookup failed), reads from no root. The roots no checkout is registered to (the
    agent's own, unregistered) serve only a graph with one Project -- or none, and one root -- never another
    project of a graph with several: an unregistered checkout is not any project's unless its repo identity
    says so (see owners_of). A lone Project with no repo identity stored (`identified` lacks it) may still be
    the agent's own checkout; one whose stored repo_uri names another checkout is never served by it.
    Without `owners`, each root that has the path gives a copy."""

    def __init__(self, roots, owners=None, projects=None, claimed=(), identified=()):
        self.roots = [Path(r) for r in dict.fromkeys(str(r) for r in roots if r)]
        self.owners = None if owners is None else {pid: Path(r) for pid, r in owners.items()}
        self.projects = None if projects is None else sorted(projects, key=len, reverse=True)  # innermost first
        self.claimed = {Path(r) for r in claimed}
        self.identified = set(identified)  # the Project ids whose repo_uri is stored
        self._files: dict[tuple[str, tuple[Path, ...]], list[list[str]]] = {}

    def holds(self, owner: str | None) -> bool:
        """Whether a checkout here is known to hold `owner`'s files (always, without ownership information)."""
        return self.owners is None or (owner is not None and owner in self.owners)

    def _unclaimed(self) -> list[Path]:
        return [r for r in self.roots if r not in self.claimed]

    def roots_of(self, node_id: str | None = None) -> list[Path]:
        """The roots `node_id`'s file is read under: the checkout that holds its project, when the graph says
        which project it is (the most specific one, at a `/` or `.` boundary) and one is known."""
        if self.owners is None:
            return self.roots
        if self.projects is None:  # the graph's Projects could not be read: no node's project is known
            return []
        if not self.projects:  # a graph with no Project node: its one checkout here, else the unregistered ones
            return self.roots if len(self.roots) == 1 else self._unclaimed()
        project = next((p for p in self.projects if node_id and _owned_by(node_id, (p,))), None)
        if project is not None and project in self.owners:
            return [self.owners[project]]
        lone = len(self.projects) == 1 and self.projects[0] not in self.identified
        return self._unclaimed() if lone else []

    def copies(self, path: str, node_id: str | None = None) -> list[list[str]]:
        """Each copy of `path` under the roots of `node_id` (see roots_of), in root order."""
        roots = self.roots_of(node_id)
        key = (path, tuple(roots))
        if key not in self._files:
            self._files[key] = self._read(path, roots)
        return self._files[key]

    def _read(self, path: str, roots: list[Path]) -> list[list[str]]:
        found: list[list[str]] = []
        seen: set[Path] = set()
        for root in roots:
            try:
                cand = (root / path).resolve()  # an absolute path stays itself, and must be under the root
                if cand not in seen and cand.is_relative_to(root.resolve()) and cand.is_file():
                    seen.add(cand)
                    found.append(_split_lines(cand.read_text(encoding="utf-8", errors="replace")))
            except (OSError, RuntimeError):  # a symlink loop is a RuntimeError before Python 3.13
                continue
        return found


@dataclass(frozen=True)
class Checkout:
    """A checkout of the graph here: its root, the project names it is registered as (the names its ingest
    gave its projects; none for a checkout nobody registered), and the repo identities a Project's `repo_uri`
    may name it by: its path, a linked worktree's and its main checkout's, and their origin remote."""

    root: str
    names: frozenset[str] = frozenset()
    repo_ids: frozenset[str] = frozenset()


def owners_of(projects: list[tuple[str, str, str | None]], checkouts: list[Checkout]) -> dict[str, str]:
    """The root of the one checkout that holds each Project id, from (id, name, repo_uri) of each Project. A
    checkout holds the Projects named as it is registered -- one per language, `python://a` and `docs://a` --
    and a Project whose `repo_uri` names another checkout is none of its. A Project two checkouts could hold,
    or two Projects of one language and name that one checkout could hold (C#: `csharp://One/Core` and
    `csharp://Two/Core`), is held by neither: nothing is guessed from the files or the order of registration.
    A checkout nobody registered holds only the Project whose `repo_uri` names it alone: its identity, not its
    name, is what says so."""
    by_name: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for pid, name, uri in projects:
        by_name[name].append((pid, uri))
    holders: dict[str, list[Checkout]] = defaultdict(list)
    for checkout in checkouts:
        for name in checkout.names:
            holders[name].append(checkout)
    held: dict[tuple[str, str], list[tuple[str, bool]]] = defaultdict(list)  # (root, language) -> (id, by repo_uri)
    for name, found in holders.items():
        for pid, uri in by_name.get(name, ()):
            targets = (found if len(found) == 1 else []) if uri is None else [c for c in found if uri in c.repo_ids]
            if len(targets) == 1:
                held[(targets[0].root, pid.split("://", 1)[0])].append((pid, uri is not None))
    for pid, _name, uri in projects:
        targets = [c for c in checkouts if uri is not None and uri in c.repo_ids]
        if len(targets) == 1 and not targets[0].names:
            held[(targets[0].root, pid.split("://", 1)[0])].append((pid, True))
    owners: dict[str, str] = {}
    for (root, _language), ids in held.items():
        exact = [pid for pid, by_uri in ids if by_uri] or [pid for pid, _by_uri in ids]
        if len(exact) == 1:
            owners[exact[0]] = root
    return owners


def _projects(graph) -> list[tuple[str, str, str | None]] | None:
    """Each Project node as (id, name, repo_uri); the name is the id's last segment when it has none. None when
    the graph could not be read: then no node's project is known."""
    try:
        rows = graph.ro_query("MATCH (p:Project) RETURN p.id, p.name, p.repo_uri",
                              timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:
        return None
    return [(str(pid), str(name or str(pid).split("://", 1)[-1].rsplit("/", 1)[-1]), str(uri) if uri else None)
            for pid, name, uri in rows]


def _disk(graph, roots, checkouts) -> Disk:
    """The disk the graph's files are read from: each root a copy when `checkouts` is None (no ownership known),
    else each Project's files from the one checkout that holds it (see owners_of and Disk)."""
    if checkouts is None:
        return Disk(roots)
    projects = _projects(graph)
    owners = owners_of(projects, checkouts) if projects is not None else {}
    return Disk(roots, owners, None if projects is None else [pid for pid, _name, _uri in projects],
                claimed=[c.root for c in checkouts if c.names],
                identified=[] if projects is None else [pid for pid, _name, uri in projects if uri])


def explore(graph, query: str, budget: int | None = None, roots=(), checkouts=None) -> str:
    """The explore answer for `query`: the compact map, then the source of what it names. `roots` and
    `checkouts` say where the graph's files are on disk (see Checkout and Disk)."""
    try:
        empty = not graph.ro_query("MATCH (n:Entity) RETURN 1 LIMIT 1", timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception as e:
        if "empty key" not in str(e).lower():  # a graph never written has no key; a failed query is an error
            raise
        empty = True
    if empty:
        return ("this graph is empty: the repo isn't indexed, so answer with Read/Grep here "
                "(the user can index it with `auryn ingest`)")
    total = min(_MAX_CHARS, cx.budget_chars(budget or DEFAULT_BUDGET))
    map_tokens = max(cx.MIN_BUDGET, min(_MAP_MAX_CHARS, total // 4) // cx.CHARS_PER_TOKEN)
    disk = _disk(graph, roots, checkouts)
    named = _named_file(graph, query)
    if named is not None:
        return _file_answer(graph, *named, disk, total, map_tokens)
    plan = ask_mod.route(graph, query, explore=True)
    doc_text = ""  # the doc sections that match the question's words best
    if _about_words(graph, plan):
        words = _words(query)
        docs = _docs(graph, words)
        doc_text = _doc_lines(docs, words, int(total * _TEXT_SHARE))
        matched = _lexical(graph, query, plan.sym, docs=docs)
        if matched:
            return _word_match_answer(matched, words, doc_text, disk, total, map_tokens)
    return _plan_answer(graph, plan, doc_text, disk, total, map_tokens)


def _about_words(graph, plan: ask_mod.Plan) -> bool:
    """Whether the question is about its words more than about one symbol: nothing it names is in
    the graph, or only outside it, or a plain word named the symbol or an ambiguous name in a longer
    question (see _loosely_named, _loosely_ambiguous)."""
    return (plan.kind == "none" or (plan.sym is not None and plan.sym.external)
            or (plan.kind in ("neighbourhood", "trace") and _loosely_named(plan))
            or (plan.kind == "ambiguous" and _loosely_ambiguous(graph, plan)))


def _word_match_answer(matched: list[tuple[cx.Hit, str]], words: list[str], doc_text: str, disk: Disk,
                       total: int, map_tokens: int) -> str:
    """The answer to a question about words: the symbols that match them best (see _lexical) as the
    map, the doc sections that match, then each symbol's source with why it matched."""
    head = cx.render([f"no symbol named exactly; best matches for {', '.join(words)}:"],
                     [h for h, _why in matched], budget=map_tokens, show_label=True, narrow="name one of them")
    if doc_text:
        head += "\n\n" + doc_text
    pieces = [Piece(h, f"{why}, {_span_note(h)}") for h, why in matched]
    body = render_source(pieces, disk, total - len(head) - 2)
    return head + "\n\n" + body if body else head


def _plan_answer(graph, plan: ask_mod.Plan, doc_text: str, disk: Disk, total: int, map_tokens: int) -> str:
    """The answer to a question about a symbol: `ask`'s compact map for the plan, the doc sections
    about it, then the source of what the map names (see _pieces). A file's module named alone gets
    the file."""
    if plan.kind == "neighbourhood" and plan.sym.label in _FILE_LABELS and plan.sym.path:
        return _file_answer(graph, plan.sym.path, plan.sym.id, disk, total, map_tokens)
    if plan.kind in _LIST_KINDS:
        # Who calls X / what reaches X: the complete list IS the answer, so the map gets the room it
        # needs (up to _LIST_SHARE of the budget) before any source. At a quarter of the default
        # budget a long list is cut short, and an agent given part of a list re-asks and greps.
        map_tokens = max(map_tokens, int(total * _LIST_SHARE) // cx.CHARS_PER_TOKEN)
    head = ask_mod.answer(graph, plan, map_tokens)
    if not doc_text and plan.kind in _DOC_KINDS and plan.sym is not None and not plan.sym.external:
        doc_text = _symbol_doc_lines(graph, plan.sym, plan.query, int(total * _TEXT_SHARE))
    if doc_text:
        head += "\n\n" + doc_text
    pieces = _pieces(graph, plan)
    body = render_source(pieces, disk, total - len(head) - 2) if pieces else ""
    return head + "\n\n" + body if body else head


def _file_answer(graph, path: str, owner: str | None, disk: Disk, total: int, map_tokens: int) -> str:
    """The answer to a question naming a file: what the graph holds for it, then its current source, read
    under the roots of `owner` (its project, or a node of it; see Disk.roots_of)."""
    hits = _file_hits(graph, path)
    head = _file_map(path, hits, map_tokens)
    return head + "\n\n" + _file_source(path, owner, hits, disk, total - len(head) - 2)


# -- what to show --------------------------------------------------------------------------------


def _pieces(graph, plan: ask_mod.Plan) -> list[Piece]:
    kind, sym = plan.kind, plan.sym
    if kind == "none":
        return []  # nothing matched the question: the answer is ask's "no symbol" note alone
    if kind == "route":
        return _trace_pieces(graph, plan.endpoint_id)
    if kind == "path" and plan.edge_types:
        return _chain_pieces(graph, sym, plan.other, plan.edge_types)
    if kind == "path":
        return _path_pieces(graph, sym, plan.other)
    if kind == "ambiguous":
        return _ambiguous_pieces(graph, plan.cands)
    if kind in ("subtypes", "supertypes", "hierarchy"):
        types = [sym] if plan.other is None else [sym, plan.other]  # "the subclasses of A and B"
        return [piece for t in types
                for piece in (Piece(t, _span_note(t), cap=_OUTLINE_LINES), *_type_pieces(graph, t, kind, plan.depth))]
    if kind == "common":
        return _common_pieces(graph, sym, plan.other)
    if kind == "most":
        return _most_pieces(graph, plan)
    if kind in ("callers", "callees") and plan.other is not None:  # "who calls A and B": each in turn
        return [p for t in (sym, plan.other) for p in _pieces(graph, replace(plan, sym=t, other=None))]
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
    n = len(_split_lines(str(h.props.get("source") or "")))
    return f"L{h.line}-{h.line + n - 1}" if h.line is not None and n else h.location()


def _own_code(hits: list[cx.Hit]) -> list[cx.Hit]:
    """The hits that are the project's own code: in a file, not a test, not outside the graph."""
    return [h for h in hits if not h.external and not h.test and h.path]


def _caller_pieces(graph, sym: cx.Hit) -> list[Piece]:
    walk = gq.walk_levels(graph, sym.id, "upstream", 1, ("CALLS",), limit=gq.DEFAULT_TRAVERSAL_LIMIT)
    lines_by_caller: dict[str, list[int]] = {}
    for e in walk["edges"]:
        if e["to"] == sym.id:
            ls = (e.get("properties") or {}).get("lines") or []
            lines_by_caller.setdefault(e["from"], []).extend(x for x in ls if isinstance(x, int))
    out = []
    for h in sorted(_own_code(cx.hits_from_walk(graph, walk)), key=cx._rank_key):
        calls = sorted(set(lines_by_caller.get(h.id, [])))
        note = ("calls it at " + ", ".join(f"L{x}" for x in calls[:_MAX_CALL_SITES])
                + (f" (+{len(calls) - _MAX_CALL_SITES} more)" if len(calls) > _MAX_CALL_SITES else "")
                if calls else "calls it (no call line stored)")
        out.append(Piece(h, note, cap=_CALLER_LINES, calls=calls[:_MAX_CALL_SITES]))
    return out


_NO_CALL_LINE = 1 << 30  # sorts a callee whose call lines aren't stored after the others


def _callee_pieces(graph, sym: cx.Hit, depth: int) -> list[Piece]:
    """The project functions `sym` calls, in call order (first call line), hop 1 before hop 2."""
    walk = gq.walk_levels(graph, sym.id, "downstream", depth, ("CALLS",), limit=gq.DEFAULT_TRAVERSAL_LIMIT)
    first_call: dict[str, int] = {}
    for e in walk["edges"]:
        ls = [x for x in (e.get("properties") or {}).get("lines") or [] if isinstance(x, int)]
        if ls:
            first_call[e["to"]] = min(first_call.get(e["to"], _NO_CALL_LINE), min(ls))
    hits = [h for h in _own_code(cx.hits_from_walk(graph, walk)) if h.label in gq.CALLABLE_LABELS]
    hits.sort(key=lambda h: (h.depth, h.inferred, first_call.get(h.id, _NO_CALL_LINE), h.path or "", h.line or 0))
    out = []
    for h in hits:
        if h.depth != 1:
            note = f"{h.depth} hops in"
        else:
            note = f"called at L{first_call[h.id]}" if h.id in first_call else "called (no call line stored)"
        out.append(Piece(h, f"{note}, {_span_note(h)}"))
    return out


def _trace_pieces(graph, entry_id: str) -> list[Piece]:
    hits = cx.hits_by_id(graph, [entry_id])
    if not hits:
        return []
    entry = hits[0]
    if entry.label in gq.CALLABLE_LABELS:
        return [Piece(entry, _span_note(entry), cap=_CENTER_LINES, grow=True), *_callee_pieces(graph, entry, depth=2)]
    # An endpoint: its handler(s) carry the code.
    handlers = gq._endpoint_handlers(graph, entry_id)[:_MAX_HANDLERS]
    out: list[Piece] = []
    for h in cx.make_hits(graph, [(n, {}) for n in handlers]):
        out += [Piece(h, f"handles {entry.props.get('name') or entry.id}, {_span_note(h)}", cap=_CENTER_LINES),
                *_callee_pieces(graph, h, depth=1)]
    return out


def _path_pieces(graph, a: cx.Hit, b: cx.Hit) -> list[Piece]:
    found, _stopped = ask_mod._find_path(graph, a, b)
    if found is None:
        return [Piece(a, _span_note(a)), Piece(b, _span_note(b))]
    res = found[0]
    ids = [n["id"] for n in res["nodes"]]
    by_id = {h.id: h for h in cx.hits_by_id(graph, ids)}
    out = []
    for i, nid in enumerate(ids):
        h = by_id.get(nid)
        if h is None:
            continue
        nxt = res["edges"][i] if i < len(res["edges"]) else None
        calls = [x for x in ((nxt or {}).get("properties") or {}).get("lines") or [] if isinstance(x, int)]
        if nxt is not None and nxt["from"] == nid and calls:
            out.append(Piece(h, f"step {i + 1}: calls the next at L{calls[0]}", calls=calls[:1], cap=_CALLER_LINES))
        else:
            out.append(Piece(h, f"step {i + 1}, {_span_note(h)}"))
    return out


def _type_pieces(graph, sym: cx.Hit, kind: str, depth: int) -> list[Piece]:
    """The declaration of each subtype / supertype the map lists, nearest first."""
    out = []
    for direction in {"subtypes": ("upstream",), "supertypes": ("downstream",)}.get(kind, ("downstream", "upstream")):
        walk = ask_mod._hier_walk(graph, sym, direction, depth)
        noun = "subtype" if direction == "upstream" else "supertype"
        for h in sorted(_own_code(cx.hits_from_walk(graph, walk)), key=cx._rank_key)[:_MAX_HEADS]:
            out.append(Piece(h, f"{noun}, hop {h.depth}" + (f" [{h.via}]" if h.via else ""), cap=_HEAD_LINES,
                             head=True))
    return out


def _chain_pieces(graph, a: cx.Hit, b: cx.Hit, edge_types) -> list[Piece]:
    """An inheritance chain: each type's declaration, subtype first; with no chain, the two types
    and the closest supertype they share."""
    res = ask_mod.inheritance_path(graph, a, b, edge_types)
    if res is None:
        return _common_pieces(graph, a, b)
    by_id = {h.id: h for h in cx.hits_by_id(graph, [n["id"] for n in res["nodes"]])}
    return [Piece(by_id[n["id"]], f"step {i + 1}", cap=_HEAD_LINES, head=True)
            for i, n in enumerate(res["nodes"]) if n["id"] in by_id]


def _common_pieces(graph, a: cx.Hit, b: cx.Hit) -> list[Piece]:
    shared = ask_mod._closest_common(graph, a, b)
    return [Piece(a, _span_note(a), cap=_HEAD_LINES, head=True), Piece(b, _span_note(b), cap=_HEAD_LINES, head=True),
            *(Piece(h, f"closest common supertype, {_span_note(h)}", cap=_OUTLINE_LINES) for h in shared)]


def _most_pieces(graph, plan: ask_mod.Plan) -> list[Piece]:
    """The top type as an outline (what its subtypes implement), the next ones' declarations."""
    top = ask_mod.most_types(graph, plan)[:_MAX_MOST]
    hits = {h.id: h for h in cx.hits_by_id(graph, [t for t, _all, _direct in top])}
    out = []
    for i, (t, n_all, n_direct) in enumerate(top):
        if t in hits:
            note = f"{'supertypes' if plan.up else 'subtypes'}: {n_all} in all, {n_direct} direct"
            out.append(Piece(hits[t], note, cap=_OUTLINE_LINES) if i == 0 else
                       Piece(hits[t], note, cap=_HEAD_LINES, head=True))
    return out


def _ambiguous_pieces(graph, cands: list[str]) -> list[Piece]:
    c, pool = _ambiguous_name(graph, cands)
    return [Piece(h, f"one of {len(pool)} named {c!r}, {_span_note(h)}") for h in _own_code(pool)[:_MAX_NAMED]]


def _ambiguous_name(graph, cands: list[str]) -> tuple[str | None, list[cx.Hit]]:
    """The first candidate name with more than one definition, and its definitions."""
    for c in cands:
        try:
            pool, _total = cx.resolve_hits(graph, c)
        except cx.SymbolNotFound:
            continue
        if len(pool) > 1:
            return c, pool
    return None, []


_STOP = frozenset("""
during using into about across inside within through without whether their there them they when
where while also only just work works working done make makes made like have has should code
""".split())
_SUFFIX = re.compile(r"(ations?|ing|ed|es|s)$")


def _words(query: str) -> list[str]:
    """The question's content words, crudely stemmed (`generated` -> `generat`), identifiers split
    at `_` and camel humps, grammar and question words dropped. A number is a word when it can only
    name one thing -- three digits or more, or a leading zero (`ADR 0003`, `0012`); `12` would match
    any text holding it."""
    out = []
    for word in re.findall(r"[A-Za-z][A-Za-z0-9]+|\d+", query):
        if word.isdigit():
            if len(word) >= 3 or (len(word) >= 2 and word[0] == "0"):
                out.append(word)
            continue
        for part in re.split(r"_|(?<=[a-z])(?=[A-Z])", word):
            low = part.lower()
            if len(low) < 4 or low in ask_mod._GRAMMAR or low in ask_mod._DOMAIN or low in _STOP:
                continue
            root = _SUFFIX.sub("", low)
            out.append(root if len(root) >= 4 else low)
    return list(dict.fromkeys(out))


def _loosely_named(plan: ask_mod.Plan, named: str | None = None, hits: list[cx.Hit] | None = None) -> bool:
    """Whether the symbol (or, for an ambiguous plan, the name with several definitions: `named`, with
    `hits`) came from a plain word (`cypher`), not a code-like name, in a question with other content
    words -- "how is the cypher query generated" is about generating queries, not `cypher`. A name
    written alone that only fields, properties or enum members have is a word too, as the docs layer
    reads it, once the question has one other content word: "does Keel create each KubeBlocks Cluster"
    is not about a struct's `KubeBlocks` field, nor "which functions does ADR 0012 name" about `name`."""
    named = named or plan.named or ""
    if f"`{named}`" in plan.query:
        return False
    others = len([w for w in _words(plan.query) if w not in named.lower()])
    hits = hits if hits is not None else [plan.sym] if plan.sym is not None else []
    if hits and "." not in named and all(h.label in MEMBER_LABELS for h in hits):
        return others >= 1
    acronym = named.isalpha() and named.isupper() and len(named) <= 5  # SQL, UI, API
    if ask_mod._CODE_NAME.search(named) and not acronym:
        return False
    return others >= 2


def _loosely_ambiguous(graph, plan: ask_mod.Plan) -> bool:
    """Whether the question names an ambiguous plain word (`user`, defined five times) among other
    content words: the question is about those words, not about choosing one `user`."""
    named, pool = _ambiguous_name(graph, plan.cands)
    return named is not None and _loosely_named(plan, named, pool)


_POOL_PER_SEARCH = 40  # symbols the full-text search and each name search add to the pool
_NAME_SEARCHES = 6  # question words searched by name
_DOC_CHARS = 300  # of a symbol's doc searched for the question's words


class _Score(NamedTuple):
    """How a symbol matches the question's words (see _score)."""

    key: tuple  # the sort key, best first
    in_name: int  # question words in its qualified name or file path
    in_comment: int  # question words in its best explaining comment
    in_doc: int  # question words in the doc section that names it
    why: str  # the comment or doc section it matched, else "matches the question"


def _score(h: cx.Hit, words: list[str], enough: int, owned: dict[str, list[comments.Block]],
           about: dict[str, Doc]) -> _Score:
    """The match of `h` to `words`: by its name and path, then its doc and its explaining comment
    (from `owned`; one sharing fewer than `enough` words doesn't count), then the doc section naming
    it (from `about`)."""
    hay = f"{h.qualified} {h.path or ''}".lower()
    doc = str(h.props.get("doc") or "")[:_DOC_CHARS].lower()
    rest = [w for w in words if w not in hay]
    block, said = comments.best(owned.get(h.id, []), words)
    if len(said) < enough:
        block, said = None, []
    section = about.get(h.id)
    told = section.said if section is not None else ()
    in_name = len(words) - len(rest)
    in_text = sum(1 for w in rest if w in doc or w in said)  # a word the name has counts once
    if block is not None:  # the comment, inside the code, before a doc section about it
        why = comments.quote(block, h.line)
    else:
        why = section.note() if section is not None else "matches the question"
    key = (-(2 * in_name + in_text), in_name == 0, -len(told), h.label not in gq.CALLABLE_LABELS,
           len(h.qualified))
    return _Score(key, in_name, len(said), len(told), why)


def _lexical(graph, query: str, also: cx.Hit | None = None, limit: int = 4,
             docs: list[Doc] | tuple = ()) -> list[tuple[cx.Hit, str]]:
    """The project symbols whose qualified name, file path, doc and explaining comments share the most
    of the question's words -- from the full-text index (names, docs), a name search per word, a
    scan of function bodies for comments (core/comments.py) and the code the matching doc sections
    name (`docs`, from _docs) -- each with why it matched: the comment or doc section it matched
    (`comment L535: Facilitate relative 'Location' headers, ...`, `docs: "Redirects"
    (docs/compatibility.md:8)`) or `matches the question`. A comment counts when it shares at least a
    third of the question's words (_gates). A symbol needs a question word in its name, or a comment or
    doc section naming it that shares two or more. A doc section's words only break ties: code that only
    a section names fills the places the question's own matches leave empty, never pushes them out."""
    words = _words(query)
    if not words:
        return []
    pool: dict[str, cx.Hit] = {}
    # GraphWriter.fulltext_search gives [] without a full-text index: the name search still runs.
    found = GraphWriter(graph).fulltext_search(query, _POOL_PER_SEARCH)
    for h in cx.hits_by_id(graph, [f["id"] for f in found if f.get("id")]):
        pool[h.id] = h
    for w in words[:_NAME_SEARCHES]:
        for h in cx.make_hits(graph, [(n, {}) for n, _key in gq.name_search(graph, w, None, limit=_POOL_PER_SEARCH)]):
            pool.setdefault(h.id, h)
    enough, need = _gates(words)
    for h in _comment_candidates(graph, words, need):
        pool.setdefault(h.id, h)
    about: dict[str, Doc] = {}  # code id -> the doc section naming it that shares the most words
    for d in docs:
        for cid in d.code:
            if cid not in about or len(d.said) > len(about[cid].said):
                about[cid] = d
    for h in cx.hits_by_id(graph, [cid for cid in about if cid not in pool]):
        pool.setdefault(h.id, h)
    if also is not None:
        pool.setdefault(also.id, also)
    hits = [h for h in _own_code(list(pool.values()))
            if h.label not in ("Parameter", "Attribute") and h.props.get("source")]
    owned = _owned_comments(hits)
    ranked = []
    for h in hits:
        s = _score(h, words, enough, owned, about)
        if s.in_name or s.in_comment >= need or s.in_doc >= need:
            ranked.append((s.key, h, s.why))
    ranked.sort(key=lambda khw: khw[0])
    return [(h, why) for _key, h, why in ranked[:limit]]


_SCAN_LIMIT = 300  # function bodies read for comments, most question words first


def _comment_candidates(graph, words: list[str], need: int) -> list[cx.Hit]:
    """The functions whose body holds at least `need` of the question's words: no index covers the
    comments inside a body, so the bodies are scanned and comments/blocks reads the comments out."""
    labels = " OR ".join(f"n:{label}" for label in gq.CALLABLE_LABELS)
    try:
        rows = graph.ro_query(
            f"MATCH (n:Entity) WHERE ({labels}) AND n.source IS NOT NULL "
            "WITH n, toLower(n.source) AS s WITH n, size([w IN $words WHERE s CONTAINS w]) AS k "
            "WHERE k >= $need RETURN n ORDER BY k DESC LIMIT $limit",
            {"words": words, "need": need, "limit": _SCAN_LIMIT}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:
        return []  # a timeout on a huge graph: the name and full-text matches still stand
    return cx.make_hits(graph, [(r[0], {}) for r in rows])


def _owned_comments(hits: list[cx.Hit]) -> dict[str, list[comments.Block]]:
    """Each function's explaining comments, a comment going to the innermost function that holds it
    (a nested function's comment is its own, not its outer function's too)."""
    found: dict[str, list[tuple[tuple[str, int], comments.Block]]] = {}
    owner: dict[tuple[str, int], tuple[int, str]] = {}  # (file, line) -> (body length, function id)
    for h in hits:
        if h.label not in gq.CALLABLE_LABELS or h.line is None:
            continue
        src = str(h.props.get("source") or "")
        size = src.count("\n")
        found[h.id] = [((h.path or "", h.line + b.offset), b) for b in comments.blocks(src, h.path)]
        for where, _b in found[h.id]:
            if where not in owner or size < owner[where][0]:
                owner[where] = (size, h.id)
    return {hid: [b for where, b in blocks if owner[where][1] == hid] for hid, blocks in found.items()}


# -- doc sections (the docs layer: `Section` nodes, ADR 0009) --------------------------------------

_DOC_SCAN = 30  # doc sections read per question, best match first
_DOC_NAMING = 300  # doc sections and documents naming a symbol read per question
_DOC_TARGETS = 3  # code one section brings in
_DOC_LINES = 2  # the best matching sections, shown with their best line
_DOC_CITES = 3  # the next ones, cited on one line
# questions about how a symbol works or who uses it: they get the doc sections that name it
_DOC_KINDS = ("neighbourhood", "trace", "callees", "callers")
_DOC_LINE = 160  # characters of a section's line
_DOC_HEADING = 60  # characters of a section's heading
_DOC_LENGTH_OFFSET = 50  # added to a section's length before its log, so a short one isn't over-rewarded
_TEXT_SHARE = 0.15  # of the answer that doc text may take
_HEADING = re.compile(r"\s*#{1,6}\s")


@dataclass(frozen=True)
class Doc:
    """A doc section that shares question words, with the project code it names (`MENTIONS`; names
    the docs stitch could not resolve are left out)."""

    heading: str
    path: str
    line: int
    text: str
    said: tuple[str, ...]  # the question's words its heading and text hold
    code: tuple[str, ...] = ()  # ids of the code it names
    names: tuple[str, ...] = ()  # ... and their names

    def cite(self) -> str:
        heading = self.heading if len(self.heading) <= _DOC_HEADING else self.heading[:_DOC_HEADING - 1] + "…"
        return f'"{heading}" ({self.path}:{self.line})'

    def note(self) -> str:
        return f"docs: {self.cite()}"

    def quote(self, words: list[str]) -> str:
        """The section's line holding the most of `words` (its first line on a tie), clipped. A heading
        line says no more than the heading already cited."""
        lines = [ln.strip() for ln in self.text.splitlines() if ln.strip() and not _HEADING.match(ln)] or [""]
        best = max(lines, key=lambda ln: sum(1 for w in words if w in ln.lower()))
        return best if len(best) <= _DOC_LINE else best[:_DOC_LINE - 1] + "…"


def _gates(words: list[str]) -> tuple[int, int]:
    """The question words a comment or doc section must share to count (`enough`: a third of them,
    since a long question shares a few common words such as `user` or `before` with some text
    anywhere), and to bring in code no word of the question names (`need`: two, or all of a one-word
    question), as (enough, need)."""
    enough = max(1, -(-len(words) // 3))
    return enough, max(min(2, len(words)), enough)


def _docs(graph, words: list[str]) -> list[Doc]:
    """The doc sections sharing at least a third of the question's words in their heading, text or file
    path, best first, each with the code it names. The text before a document's first heading (all of a
    README with no heading) is kept on its Document and counts as one more section, cited by file name.
    Best = most question words for its length (shared words / log(length)): a long section holds many
    words by chance. The sections are scanned for the words as _comment_candidates scans bodies, not
    looked up in the full-text index: that index keeps `annotationPrefix` as one token and scores long
    sections high. Empty when the graph holds no docs."""
    if not words:
        return []
    enough, _need = _gates(words)
    rows = []
    for match in ("MATCH (s:Section)", "MATCH (s:Document) WHERE s.doc <> ''"):  # each by its label's index
        try:
            rows += graph.ro_query(
                match + " WITH s, toLower(coalesce(s.name, '') + ' ' + coalesce(s.path, '') + ' ' "
                "+ coalesce(s.doc, '')) AS t WITH s, t, size([w IN $words WHERE t CONTAINS w]) AS k WHERE k >= $enough "
                "WITH s, toFloat(k) / log($offset + size(t)) AS score "
                "RETURN s.id, s.name, s.path, coalesce(s.line_start, s.doc_line), s.doc, score ORDER BY score DESC "
                "LIMIT $limit",
                {"words": words, "enough": enough, "offset": float(_DOC_LENGTH_OFFSET), "limit": _DOC_SCAN},
                timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
        except Exception:
            continue  # no docs, or a timeout on a huge doc set: the other query's matches and the code's still stand
    rows = sorted(rows, key=lambda r: -r[5])[:_DOC_SCAN]
    found: dict[str, Doc] = {}
    for sid, heading, path, line, text, _score in rows:
        said = tuple(w for w in words if w in f"{heading or ''} {path or ''} {text or ''}".lower())
        if path and len(said) >= enough:
            found[sid] = Doc(str(heading or ""), str(path), int(line or 1), str(text or ""), said)
    if not found:
        return []
    named: dict[str, list[tuple[str, str]]] = {}
    try:
        rows = graph.ro_query(
            "UNWIND $ids AS sid MATCH (s:Entity {id: sid})-[m:MENTIONS]->(c:Entity) WHERE NOT c:CodeRef "
            "RETURN sid, c.id, c.name, m.resolution = 'several' AS guess ORDER BY guess",
            {"ids": list(found)}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:
        rows = []  # the sections still show, without the code they name
    for sid, cid, name, _guess in rows:  # an exact link before one of several same-named candidates
        targets = named.setdefault(sid, [])
        if all(cid != t for t, _n in targets) and len(targets) < _DOC_TARGETS:
            targets.append((cid, str(name or "")))
    return [replace(d, code=tuple(c for c, _n in named.get(sid, ())),
                    names=tuple(n for _c, n in named.get(sid, ()) if n)) for sid, d in found.items()]


def _doc_lines(docs: list[Doc], words: list[str], room: int, about: str = "match best",
               need: int | None = None) -> str:
    """The best sections (sharing `need` or more of the question's words; by default two, or all of a
    one-word question): the first _DOC_LINES with the code they name and their line holding the most
    question words, the next _DOC_CITES cited on one line. The reason may be in a section whose code the
    answer does not show. At most `room` characters: doc text never crowds out the code."""
    if need is None:
        _enough, need = _gates(words)
    shown = [d for d in docs if len(d.said) >= need][:_DOC_LINES + _DOC_CITES]
    lines = []
    for d in shown[:_DOC_LINES]:
        names = f", names {', '.join(d.names)}" if d.names else ""
        lines.append(f"  {d.cite()}{names}: {d.quote(words)}")
    if shown[_DOC_LINES:]:
        lines.append("  also: " + ", ".join(d.cite() for d in shown[_DOC_LINES:]))
    while lines and sum(len(x) + 1 for x in lines) > room:
        lines.pop()
    return f"docs -- the sections that {about}; Read the rest there:\n" + "\n".join(lines) if lines else ""


def _symbol_doc_lines(graph, sym: cx.Hit, query: str, room: int) -> str:
    """The docs for a question about how `sym` works: the doc sections that name it (the docs stitch's
    MENTIONS), those holding most of the question's other words for their length first. When none names
    it, the sections the question's other words find -- if it has two or more: a bare name alone would
    bring every section that uses the word."""
    words = [w for w in _words(query) if w not in sym.qualified.lower()]
    docs = _naming(graph, sym, words)
    if docs:  # each quoted at its line naming the symbol, the question's other words breaking ties
        name = str(sym.props.get("name") or sym.short()).lower()
        return _doc_lines(docs, [name, *words], room, about=f"name {sym.short()}", need=0)
    return _doc_lines(_docs(graph, words), words, room) if len(words) >= 2 else ""


def _naming(graph, sym: cx.Hit, words: list[str]) -> list[Doc]:
    """The doc sections (and documents, by their intro) that name `sym`, best first."""
    try:
        rows = graph.ro_query(
            "MATCH (c:Entity {id: $id})<-[:MENTIONS]-(s) WHERE s:Section OR s:Document "
            "RETURN CASE WHEN s:Section THEN s.name ELSE coalesce(s.title, s.name) END, s.path, "
            "coalesce(s.line_start, s.doc_line), s.doc LIMIT $limit",
            {"id": sym.id, "limit": _DOC_NAMING}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    except Exception:
        return []  # no docs layer in this graph
    docs = []
    for heading, path, line, text in rows:
        if path:
            said = tuple(w for w in words if w in f"{heading or ''} {path} {text or ''}".lower())
            docs.append(Doc(str(heading or ""), str(path), int(line or 1), str(text or ""), said))
    return sorted(docs, key=lambda d: (-len(d.said) / math.log(_DOC_LENGTH_OFFSET + len(d.text)), len(d.text),
                                       d.path, d.line))


def _other_named(graph, plan: ask_mod.Plan, sym: cx.Hit) -> list[cx.Hit]:
    """Other symbols the question names exactly (`how does mutate_element reach render_scene`)."""
    ticked = set(re.findall(r"`([^`]+)`", plan.query))
    code = [c for c in plan.cands if c in ticked or ask_mod._CODE_NAME.search(c)]  # not plain words (`strategy`)
    found, _ = ask_mod._resolve_first(graph, code, _MAX_NAMED, skip_external=True)
    return [h for h, _named in found if h.id != sym.id and not h.test]


# -- a file named in the question ---------------------------------------------------------------


@functools.cache
def _source_suffixes() -> tuple[str, ...]:
    """The file suffixes the installed language plugins index (`.py`, `.go`, ...); none when the
    plugins can't be listed."""
    try:
        return tuple(sorted({s.lower() for lang in discover_git_languages().values() for s in lang.file_suffixes}))
    except Exception:
        return ()


def _is_path(tok: str) -> bool:
    """Whether a word of a question names a file: `name.ext` with a `/` in it or a suffix a language
    plugin indexes -- not a dotted name (`Store.save`) or an abbreviation (`e.g`)."""
    return bool(_PATHISH.search(tok)) and ("/" in tok or tok.lower().endswith(_source_suffixes()))


def _named_file(graph, query: str) -> tuple[str, str | None] | None:
    """The indexed file a question names (`pkg/core/tables.py`, or a unique `tables.py`), with its
    project's id, when it names no code-like symbol besides -- "who calls save in svc.py" is about
    `save`. A path two projects of a shared graph both have (`src/main.py`) names no one file: the
    question is then answered by symbol, each piece checked against the disk."""
    for m in re.finditer(r"[\w./-]+", query):
        tok = m.group(0).strip("./")
        if not _is_path(tok):
            continue
        try:
            # A symbol's `file_path`, or the `path` of a File node (Java, Go and Rust keep it there), with
            # its project: the longest Project id its own id continues at a `/` or `.` (`python://demo`, and for
            # C# `csharp://<solution>/<project>`, whose file paths are each relative to their project).
            rows = graph.ro_query(
                "MATCH (p:Project) WITH collect(p.id) AS projects "
                "MATCH (n:Entity) WITH projects, n, coalesce(n.file_path, CASE WHEN n:File THEN n.path END) AS fp "
                "WHERE fp = $p OR fp ENDS WITH $tail "
                "RETURN DISTINCT fp, reduce(own = '', x IN projects | "
                "CASE WHEN (n.id STARTS WITH x + '/' OR n.id STARTS WITH x + '.') AND size(x) > size(own) "
                "THEN x ELSE own END) LIMIT 2",
                {"p": tok, "tail": "/" + tok}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
            ).result_set
        except Exception:
            continue  # a timeout on a huge graph: the question is answered as one about symbols
        if len(rows) != 1:
            continue
        rest = query[: m.start()] + " " + query[m.end():]
        low = rest.lower()
        if any(ask_mod._CODE_NAME.search(c) for c in ask_mod._candidates(rest)) or any(
            p.search(low) for p in (ask_mod._CALLERS, ask_mod._CALLEES, ask_mod._IMPACT, ask_mod._ENDPOINTS,
                                    ask_mod._TRACE, ask_mod._PATH)):
            return None
        return rows[0][0], rows[0][1] or None
    return None


def _file_hits(graph, path: str) -> list[cx.Hit]:
    """The symbols the graph holds for a file."""
    types = gq._containment_types(graph)
    nodes = []
    if types:
        rows = graph.ro_query(
            "MATCH (f:Entity) WHERE f.file_path = $p OR (f:File AND f.path = $p) "
            f"MATCH walk = (f)-[:{types}*1..2]->(n) "
            # A File reaches its own symbols directly; through a package or module it shares with other
            # files (Go, Java, Rust, C++) it would reach theirs too, and through a type the methods
            # another file declares on it (Go): a symbol another File DEFINES is that file's.
            "WHERE NOT f:File OR (none(x IN nodes(walk)[1..] WHERE x:Package OR x:Module OR x:Crate OR x:Namespace) "
            "AND ((f)-[:DEFINES]->(n) OR NOT (:File)-[:DEFINES]->(n))) "
            "RETURN DISTINCT n LIMIT $limit",
            {"p": path, "limit": _FILE_SYMBOLS}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
        ).result_set
        nodes = [r[0] for r in rows]
    hits = [h for h in cx.make_hits(graph, [(n, {}) for n in nodes]) if h.label not in ("Parameter", "Attribute")]
    for h in hits:
        h.path = h.path or path
    return hits


def _file_map(path: str, hits: list[cx.Hit], budget: int) -> str:
    """The symbols the graph holds for a file, one line each, by line."""
    head = [f"file {path}: {len(hits)} symbol(s) in the graph"]
    return cx.render(head, hits, budget=budget, show_label=True, narrow="ask about one symbol")


def _graph_copy(path: str, hits: list[cx.Hit], copies: list[list[str]], several: bool) -> list[str] | None:
    """The copy of `path` on disk that is the graph's file. With one root to read it under (`several`
    false: one checkout here, or the file's own project's) its copy is, edited or not. With several whose
    projects are unknown, two repos of one graph can share a path whose file the graph holds from one
    only, so a copy is the graph's only when it holds every symbol the graph keeps for the file, line for
    line at its lines. None when no copy does, or two different copies do: another checkout's file is
    never shown as this one."""
    if not several:
        return copies[0] if copies else None
    stored = [s for s in map(_stored, hits) if s is not None]

    def holds(copy: list[str]) -> bool:
        return all(0 < start and start + len(lines) - 1 <= len(copy) and all(
            _same_line(line, copy[start - 1 + i], i == 0, i == len(lines) - 1, path) for i, line in enumerate(lines))
            for lines, start in stored)

    matching = [c for c in copies if holds(c)] if stored else []
    return matching[0] if matching and all(c == matching[0] for c in matching) else None


def _file_source(path: str, owner: str | None, hits: list[cx.Hit], disk: Disk, room: int) -> str:
    """The file's current source, numbered as Read numbers it, cut to the room."""
    copies = disk.copies(path, owner)
    if not copies:
        if owner is not None and not disk.holds(owner):
            return f"source: {path} is in {owner}, whose checkout is not known here -- Read it where it lives"
        return f"source: {path} is in the graph but not on disk here -- Read it where it lives"
    lines = _graph_copy(path, hits, copies, len(disk.roots_of(owner)) > 1)
    if lines is None:
        return (f"source: {path} is not shown: no single copy on disk here holds its symbols as the graph has "
                "them (another repo's file of that path, or one edited since the last sync) -- Read it where it lives")
    out = [f"source -- {path}, current on disk, line-numbered like Read:"]
    used = len(out[0]) + 1
    for i, code in enumerate(lines, 1):
        text = f"{i}\t{_shown(code)}"
        if used + len(text) + 1 > room - _TAIL_RESERVE:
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
    return _split_lines(src), start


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


# The first line of a member, by language: a Python `def`; a modifier or `func`/`fn`/`function` (Java,
# C#, Go, Swift, PHP, JS); a Kotlin `fun` after its modifiers; a Rust `pub`/`async`/`const`/`unsafe fn`;
# a TypeScript/JavaScript method named without a modifier (`save(x: number) {`, `async load() {`).
_MEMBER = re.compile(
    r"(async\s+)?def\s"
    r"|(public|private|protected|internal|static|func|fn|function)\b"
    r"|((override|open|abstract|final|suspend|inline|operator|infix|tailrec)\s+)*fun\b"
    r"|(pub(\([^)]*\))?\s+)?((async|const|unsafe)\s+)*fn\b"
    r"|(?!(if|for|while|switch|catch|with|return|else|do|new)\b)((async|get|set|static)\s+)*\*?[A-Za-z_$][\w$]*"
    r"\s*(<[^()]*>)?\s*\(.*\)[^;=]*\{\s*$"
)


def _container_outline(lines: list[str], start: int, cap: int) -> tuple[list[int | None], bool]:
    """The line numbers of a type too long to show whole: its first lines, then each member's first
    line (the least-indented lines _MEMBER matches), so the agent sees what to ask about next; and
    whether any member was found (without one, only the first lines)."""
    head = list(range(start, start + min(_OUTLINE_HEAD, len(lines))))
    members = [(i, len(code) - len(code.lstrip()))
               for i, code in enumerate(lines[_OUTLINE_HEAD:], start + _OUTLINE_HEAD) if _MEMBER.match(code.lstrip())]
    if not members:
        return head, False
    indent = min(d for _, d in members)
    picks = [i for i, d in members if d == indent][: max(0, cap - len(head))]
    return head + [None] + picks, True


def _declaration_lines(lines: list[str], cap: int) -> int:
    """The number of a type's first lines that make up its declaration: through the line that opens
    the body (ends with `{` or `:`), at most `cap`."""
    for i, code in enumerate(lines[:cap], 1):
        if re.search(r"[{:]\s*(//.*|#.*)?$", code.rstrip()):
            return i
    return min(cap, len(lines))


# A comment opening before a stored line on its disk line: `#` (not a Rust `#[attribute]`), `//`, `/*`, a
# `--` that starts a word (SQL, Lua, Haskell; not a C decrement `i--`), `<!--`.
_COMMENT_OPEN = re.compile(r"#(?!\[)|//|/\*|(^|\s)--|<!--")


_WORD = re.compile(r"\w")
_BARE_TRAILER = re.compile(r"[\s;]*$")


def _opens_comment(text: str, path: str | None) -> bool:
    """Whether `text` opens a comment in the file's language. A language whose syntax is not known is
    judged by every common comment token, so `//` (floor division in Python) counts only where it is one."""
    syntax = comments.comment_markers(path)
    if syntax is None:
        return _COMMENT_OPEN.search(text) is not None
    markers, block = syntax
    tokens = markers + (("/*",) if block else ())
    return re.search("|".join(map(re.escape, tokens)), text) is not None


def _trailer(path: str | None) -> re.Pattern[str]:
    """What may follow a stored whole line on its disk line: spacing and an optional statement end `;`, then,
    in a language with line comments, a comment after whitespace (`# note`). Anything else (a `,` that
    makes a tuple, a `/* */` that may hide code after it, `42 // 2` division) is a change."""
    syntax = comments.comment_markers(path)
    if syntax is None:
        return _BARE_TRAILER
    markers, _block = syntax
    return re.compile(r"(?:[\s;]*$)|(?:\s+(?:" + "|".join(map(re.escape, markers)) + r").*$)")


def _whole_line_in(a: str, b: str, path: str | None) -> bool:
    """Whether the stored line `a` is the disk line `b` bar its spacing, statement end or a trailing comment:
    a stored `return 42` is no part of `return 420`, and no word part of `ax = 1` is `x = 1`."""
    trailer = _trailer(path)
    at = b.find(a)
    while at >= 0:
        end = at + len(a)
        starts_word = at > 0 and _WORD.match(b[at - 1]) is not None
        if (not _opens_comment(b[:at], path) and not (starts_word and _WORD.match(a[0]))
                and trailer.match(b[end:])):
            return True
        at = b.find(a, at + 1)
    return False


def _same_line(mine: str, theirs: str, first: bool, last: bool, path: str | None = None) -> bool:
    """Whether a stored source line is still the disk's line. An ingestor stores a definition from
    its first token to its last, so the stored first line can be the END of the disk's line
    (`({` of `const ChatInterface = ({`, an unindented `def`) and the last line its START (`}` of
    `};`); what's shown is always the disk's whole line. What comes before the stored text must be
    code: a definition commented out (`# def f(): 1`) is no longer the definition."""
    a, b = mine.strip(), theirs.strip()
    if a == b:
        return True
    if not a:
        return False
    if first and last:
        return _whole_line_in(a, b, path)
    if first:
        return b.endswith(a) and not _opens_comment(b[: -len(a)], path)
    return last and b.startswith(a)


class _Rendered(NamedTuple):
    """One piece as shown (see _render_piece)."""

    text: str
    status: str | None  # None (fine), "graph" (no file on disk here) or "stale" (the file changed)
    cut: bool = False  # lines were left out, and a "not shown" line says which: a bigger cap shows more
    outlined: bool = False  # a long type shown as an outline of its members
    partial: bool = False  # the lines shown match, but a line of the symbol left out changed


def _render_piece(piece: Piece, disk: Disk, cap: int) -> _Rendered:
    """The text of one piece at `cap` lines, from the disk's lines once they match the stored ones,
    and how it came out: whole, cut, outlined, from the graph's copy, or stale (title only)."""
    h = piece.hit
    stored = _stored(h)
    title = f"-- {h.short()}  {piece.note}"
    if stored is None:
        return _Rendered("", None)
    lines, start = stored
    copies = disk.copies(h.path, h.id) if h.path else []
    outline = not piece.calls and not piece.head and h.label in _OUTLINED_LABELS and len(lines) > cap
    if piece.head:
        n = _declaration_lines(lines, cap)
        nums, left_out = list(range(start, start + n)), len(lines) - n
    elif outline:
        nums, outline = _container_outline(lines, start, cap)
        left_out = 0 if outline else len(lines) - len(nums)  # no member found: a plain cut
    else:
        nums, left_out = _numbers(piece, len(lines), start, cap)
    def matches(copy: list[str], n: int) -> bool:
        i = n - start
        mine = lines[i] if 0 <= i < len(lines) else None
        theirs = copy[n - 1] if 0 <= n - 1 < len(copy) else None
        return mine is not None and theirs is not None and _same_line(
            mine, theirs, i == 0, i == len(lines) - 1, h.path)

    shown = {x for x in nums if x is not None}
    left = [n for n in range(start, start + len(lines)) if n not in shown]

    def fit(copy: list[str]) -> tuple[bool, bool]:
        verified = all(matches(copy, n) for n in shown)
        # The lines left out are checked too: their change is the agent's to know (render_source warns).
        return verified, verified and all(matches(copy, n) for n in left)

    # Two repos in one graph can share the path: with no owner to go by, the first copy that matches best
    # is this symbol's file.
    on_disk = max(copies, key=fit, default=None)
    partial = False
    if on_disk is not None:
        verified, whole = fit(on_disk)
        if not verified:
            return _Rendered(title, "stale")
        partial = not whole
    status = None if on_disk is not None else "graph"
    out = [title + ("  (graph copy: file not on disk here)" if status else "")]
    for n in nums:
        if n is None:
            out.append("…")
            continue
        code = on_disk[n - 1] if on_disk is not None else lines[n - start]
        out.append(f"{n}\t{_shown(code)}")
    if piece.head:
        if left_out:
            out.append(f"… declaration only; body to L{start + len(lines) - 1}")
    elif outline:
        out.append(f"… outline of L{start}-{start + len(lines) - 1}: first lines and each member's first "
                   "line; ask about a member for its body")
    elif left_out:
        first = start + len(lines) - left_out
        out.append(f"… L{first}-{start + len(lines) - 1} not shown ({left_out} lines): "
                   f"ask(\"{h.short()}\") with budget=<more>, or Read those lines")
    return _Rendered("\n".join(out), status, cut=not piece.head and not outline and bool(left_out),
                     outlined=outline, partial=partial)


def render_source(pieces: list[Piece], disk: Disk, room: int) -> str:
    """The pieces grouped by file (files in first-appearance order, pieces by line), most relevant
    kept first when the room runs out."""
    header = "source -- verbatim, line-numbered like Read, checked against the files on disk:"
    used = len(header) + 1 + _TAIL_RESERVE
    seen: set[str] = set()
    kept: list[tuple[Piece, _Rendered]] = []
    stale: list[str] = []
    dropped: list[Piece] = []
    for piece in pieces:
        h = piece.hit
        if h.id in seen or not h.path:
            continue
        seen.add(h.id)
        shown = _render_piece(piece, disk, piece.cap)
        if piece.grow and shown.status is None and shown.cut:
            whole = _render_piece(piece, disk, _WHOLE)
            if whole.status is None and used + len(whole.text) <= room // 2:
                shown = whole
        if shown.status == "stale":  # this piece only: another piece of the file is checked on its own
            if h.path not in stale:
                stale.append(h.path)
            continue
        if not shown.text:
            continue
        cost = len(shown.text) + 1 + len(h.path) + 4
        if used + cost > room and not piece.calls:
            # Cut the body to what fits, if that still says something.
            fit = (room - used - len(h.path) - _CUT_OVERHEAD) // _CUT_LINE_CHARS
            if fit >= _MIN_CUT_LINES:
                shown = _render_piece(piece, disk, min(piece.cap, fit))
                cost = len(shown.text) + 1 + len(h.path) + 4
        if used + cost > room:
            dropped.append(piece)
            continue
        used += cost
        kept.append((piece, shown))
        if shown.partial and h.path not in stale:  # its lines left out changed: warn as for a stale piece
            stale.append(h.path)
    # The caps keep one long body from crowding out the rest; with room left over, the cut bodies
    # come back whole, most relevant first (agents otherwise Read exactly the lines left out).
    for i, (piece, shown) in enumerate(kept):
        if piece.head or not (shown.cut or shown.outlined):
            continue
        whole = _render_piece(piece, disk, _WHOLE)
        if whole.status is None and used + len(whole.text) - len(shown.text) <= room:
            used += len(whole.text) - len(shown.text)
            kept[i] = (piece, whole)
    if not kept and not stale and not dropped:
        return ""
    out = [header]
    files: dict[str, list[tuple[Piece, str]]] = {}
    for piece, shown in kept:
        files.setdefault(piece.hit.path, []).append((piece, shown.text))
    for path, group in files.items():
        out.append(f"== {path}")
        out.extend(text for _p, text in sorted(group, key=lambda pt: pt[0].hit.line or 0))
    for path in stale:
        if path in files:  # pieces checked before the stale one: those lines still match the file
            out.append(f"⚠ {path} changed since the last sync: only the lines shown above still match it, "
                       "the rest of its source is left out -- Read it for the current code")
        else:
            out.append(f"⚠ {path} changed since the last sync: its source is left out -- Read it for the current code")
    if dropped:
        names = ", ".join(f"{p.hit.short()} {p.hit.location()}" for p in dropped[:_DROPPED_NAMED])
        out.append(f"+{len(dropped)} more not shown ({names}{', ...' if len(dropped) > _DROPPED_NAMED else ''}) "
                   "-- ask about one of them, or budget=<more>")
    return "\n".join(out)
