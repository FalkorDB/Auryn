"""`ask`: one call for a structural question in plain words.

The agent passes the question as it would phrase it ("who calls sanitize_cypher_label",
"which endpoints reach run_completion", "what breaks if GraphRAG.completion changes", or just a
symbol name). We pick the traversal from the wording, resolve the symbol(s) in it against the
graph, and answer in the compact, budgeted format of core/compact.py -- so the usual
`auryn_status` -> `locate` -> copy an id -> `who_calls` sequence becomes a single call.

Intent detection is deliberately simple keyword matching; when it can't tell, a bare symbol gets
its budgeted neighbourhood (callers + callees), which answers most "what is X" questions anyway.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import NamedTuple

from auryn.core import compact as cx
from auryn.core import graph_queries as gq
from auryn.core import text_search
from auryn.core.embeddings.documents import TYPE_LABELS
from auryn.core.graph_client import first_semantic_label

# Words that are never a symbol name in a question ...
_GRAMMAR = frozenset("""
a an the of to in on for from by with and or not is are was were be been does do did can could would
should will who whom what which where when how why that this these those it its into onto about all
any every each me show find list tell give between there here if then than my our we i you way ways
place places get gets go goes lead leads happen happens upstream downstream direct directly indirect
indirectly transitive transitively recursively safe calls called calling caller callers callee
callees uses used using invoke invokes invoked reach reaches reached reaching affect affects affected
break breaks broken breaking depend depends dependent dependents depending blast radius
""".split())
# ... and words that usually describe the question but can also be a real name (`route`, `trace`),
# so they're tried as symbols only after everything else.
_DOMAIN = frozenset("""
call use usage usages path paths route routes endpoint endpoints entry entrypoint entrypoints point
points handler handlers api apis url urls impact impacted impacts change changes changed changing
modify modified trace tracing traces flow flows walk through end step steps function functions method
methods class classes symbol symbols code reference references referenced request requests
""".split())

_ROUTE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^\s,;?]*)", re.I)
_TICK = re.compile(r"`([^`]+)`")
_SCHEME = re.compile(r"(?<![\w/])[a-z][a-z0-9+-]*://")
_OPEN, _CLOSE = "([<", ")]>"


def _node_ids(text: str) -> list[tuple[int, int]]:
    """Spans of node ids written out in a question (`rust://p/..method.fetch(nodeid,&dyn sink)`):
    from the scheme to the first whitespace outside brackets, so a parameter list -- which can hold
    spaces -- stays part of the id. `->` inside a fn-pointer type is not a closing bracket. These are
    the ids `locate`/`ask` themselves print, and they must resolve as a whole: split on `(`, the
    tokenizer would hand `ask` a word from the parameter list (`nodeid` -> struct `NodeId`). A quote
    or backtick just before the scheme also trims a matching one from the end of the id."""
    spans = []
    for m in _SCHEME.finditer(text):
        if spans and m.start() < spans[-1][1]:
            continue  # a scheme inside the previous id
        depth, i = 0, m.end()
        while i < len(text):
            ch = text[i]
            if ch in _OPEN:
                depth += 1
            elif ch in _CLOSE and not (ch == ">" and text[i - 1] == "-"):
                if depth == 0:
                    break  # an unmatched closer ends the id -- a valid id's brackets balance, so this
                    # is a wrapper like `(rust://...method.use_a())` and the `)` isn't part of it
                depth -= 1
            elif depth == 0 and ch.isspace():
                break
            i += 1
        end = i
        quote = text[m.start() - 1] if m.start() and text[m.start() - 1] in "`'\"" else ""
        while end > m.end() and depth == 0 and text[end - 1] in ".,;:?!" + quote:
            end -= 1  # sentence punctuation, or the quote the id was wrapped in
        spans.append((m.start(), end))
    return spans
_TOKEN = re.compile(r"[A-Za-z_][\w.:/\\]*\w|[A-Za-z_]")

_PATH = re.compile(r"\bpath\b|\bchain\b|->|\bbetween\b|\bfrom\b.+\bto\b|\bhow (does|do|can)\b.+\b(reach|get to|call)\b")
# "does A reach B" asks for a path too, except in a question about a change ("if X changes, does
# that reach the admin?"): there it asks how far the change spreads
_DOES_REACH = re.compile(r"\bdoes\b.+\b(reach|call|lead to)\b")
# "every function X reaches" / "what can reach X": callees or callers, by which side of the verb X is on
_REACHES = re.compile(r"\b(reach(es)?|reachable from|reached (by|from))\b")
_EP_WORDS = r"(endpoints?|routes?|entry[ -]?points?|handlers?|apis?|urls?|requests?)"
_ENDPOINTS = re.compile(
    rf"\b{_EP_WORDS}\b[\w\s]*\b(reach|reaches|call|calls|hit|hits|use|uses|lead|leads|trigger|triggers"
    rf"|invoke|invokes|end up|get to|touch|touches|run|runs)\b|\b(which|what|list|all)\s+{_EP_WORDS}\b")
_TRACE = re.compile(r"\b(trace|walk[- ]?through|walk (me|us) through|end[- ]to[- ]end|what happens|step by step|flow)\b")
# "call signature" is about the symbol's own parameters, not its calls
_CALLEES = re.compile(r"\bwhat (does|do|is)\b.+\b(call|calls|use|uses|invoke|invokes|depend on|called by)\b(?![ -]?signatures?\b)"
                      r"|\bcallees\b|\bcalled (by|from) inside\b|\bdepends? on what\b")
_CALLERS = re.compile(r"\b(who|what|which)\b[\w\s]*\b(calls?|uses?|invokes?|references?)\b(?![ -]?signatures?\b)|\bcallers?\b"
                      r"|\bwhere\b.+\b(called|used|invoked|referenced)\b|\busages?\b|\buses of\b|\bcalled from\b")
_IMPACT = re.compile(r"\b(impact|blast radius|breaks?|breaking|affect(s|ed)?|ripple|depends? on|dependents"
                     r"|safe to (change|modify|remove|delete)|if\b.+\b(changes?|changed|modified|removed))\b")
_DEEP = re.compile(r"\b(transitive(ly)?|indirect(ly)?|recursive(ly)?|all the way|whole chain|full chain)\b")
# ... and the whole of it, as deep as the graph goes ("its entire call closure", "the full call tree")
_FULL = re.compile(r"\bclosure\b|\ball the way\b|\b(entire|full|whole|complete)\b[\w\s-]*\b(chain|tree|call graph)\b")
_WALK_LIMIT = 3000  # nodes a callers/callees/impact walk may reach before it stops (the answer still fits `budget`)

# Type-hierarchy questions: subtypes / supertypes of one type, how one type reaches another, the
# closest supertype two types share, and which type has the most subtypes. "§" stands for the type
# the question names, so the verb's side tells the direction ("which classes extend §" vs "what
# does § extend"). A hierarchy question is about one of documents.TYPE_LABELS.
_INHERIT = ("EXTENDS", "IMPLEMENTS")
_ABSTRACT_LABELS = frozenset({"Interface", "Trait", "Protocol"})
_HIER = re.compile(r"\b(sub|super)[ -]?(class|type)(es|s)?\b|\bbase[ -]?(class|type)(es|s)?\b|\bbases\b|\binherit"
                   r"|\bextend(s|ed|ing)?\b|\bimplement(s|ed|ing|ers?|ations)?\b|\bderive[sd]?\b|\bdescendants?\b"
                   r"|\bancest(or|ors|ry)\b|\bmro\b|\bmethod resolution order\b|\bparent (class|type)|\bhierarch")
_UP = re.compile(r"\b(super[ -]?(class|type)|base[ -]?(class|type)|bases\b|parent (class|type)|ancest|mro\b"
                 r"|method resolution order)|§\s+(inherits?|extends?|implements?|derives?|is derived)\b"
                 r"|\b(does|do|did)\s+§\s+(\w+\s+)?(inherit|extend|implement|derive)")
_DOWN = re.compile(r"\b(sub[ -]?(class|type)|implementers?\b|implementations\b|implementing (class|type)|descendants?"
                   r"|derived (class|type)|child (class|type)|children)"
                   r"|\b(inherits?|inheriting|extends?|extending|implements?|implementing|derives?|derive)\s+"
                   r"(from\s+)?(the\s+)?§")
_COMMON = re.compile(r"\b(common|shared?|both)\b.*\b(super[ -]?(class|type)|base|ancest\w*|parent|type|interface"
                     r"|class)|\blowest common\b|\blca\b")
_MOST = re.compile(r"\b(most|largest|biggest|widest)\b[\w\s-]*\b(implement\w*|subclass\w*|sub[ -]?types?|inherit\w*"
                   r"|extend\w*|derived|descendants?)|\b(implement\w*|subclass\w*|extend\w*|inherit\w*)\b[\w\s-]*\bmost\b")
# "which class implements the most interfaces": the type asked about is the one implementing, so it is
# ranked by the types above it, not below
_MOST_UP = re.compile(r"\b(implements?|implementing|extends?|extending|inherits?|inheriting|derives?|deriving)"
                      r"\s+(from\s+)?(the\s+)?most\b")
# A code-like name: snake_case, dotted, `a::b`, `A\B` or camelCase -- not a plain word.
_CODE_NAME = re.compile(r"[_.:\\]|[a-z][A-Z]")

# "where are inputs parsed", "how is the comment option handled": a question about where something
# is done. When it names no symbol, its plain words are not names to look up (`inputs` matching four
# properties is no answer): the code that mentions them is.
_WHERE = re.compile(
    r"^\s*(where|how)\b|\bwhere (is|are|do|does|did)\b"
    r"|\b(which|what) (code|function|functions|method|methods|file|files|place)\b")
# words a where-question uses that say nothing about the code
_FILLER = frozenset("""
like such etc also done handle handles handled handling work works working happen implemented
defined logic stuff thing things part parts
""".split())


def _named(query: str) -> list[str]:
    """The strings in the question that name code: `backticked` ones and code-shaped identifiers."""
    return _candidate_groups(query)[0]


def _candidates(query: str) -> list[str]:
    """Symbol-like strings in the question, most likely first: `backticked`, then identifiers
    that look like code (snake_case, dotted, CamelCase), then other words, then words that
    usually describe the question but may also be a name (`route`, `trace`)."""
    named, weak, last = _candidate_groups(query)
    return list(dict.fromkeys(named + weak + last))


def _candidate_groups(query: str) -> tuple[list[str], list[str], list[str]]:
    """The question's candidates in three groups (see _candidates): the code names, the other words,
    and the words that usually describe the question."""
    # Node ids first: a generic type's id holds a backtick (`pagetree`1`), which the backtick
    # pass below would otherwise split on.
    text = query
    spans = _node_ids(text)
    ids = [text[a:b] for a, b in spans]
    for a, b in reversed(spans):
        text = text[:a] + " " + text[b:]
    out: list[str] = ids + [m.group(1).strip() for m in _TICK.finditer(text)]
    text = _TICK.sub(" ", text)
    strong, weak, last = [], [], []
    for m in _TOKEN.finditer(text):
        tok = m.group(0).rstrip(".:/")
        if tok.endswith("()"):
            tok = tok[:-2]
        low = tok.lower()
        if not tok:
            continue
        if _CODE_NAME.search(tok) or (
            tok[0].isupper() and m.start() > 0 and low not in _GRAMMAR and low not in _DOMAIN
        ):
            strong.append(tok)
        elif low in _GRAMMAR:
            continue
        elif low in _DOMAIN:
            last.append(tok)
        elif len(tok) >= 3:
            weak.append(tok)
    return list(dict.fromkeys(out + strong)), weak, last


# Words that exclude a place or offer several ("excluding nova", "not in nova", "oslo.utils or
# nova"): a place named right after one of them, past only place/article words, must not narrow
# an ambiguous subject to one symbol.
_NO_NARROWING = re.compile(r"\b(?:not|no|excluding|exclude|except|outside|besides|without|ignoring|ignore|skip"
                           r"|skipping|apart from|other than|instead of|rather than|and|or|vs|versus|nor)"
                           r"(?:\W+(?:in|under|inside|within|from|of|the|a|an|any|anything))*\W*$", re.I)
# A plain word qualifies only where the question says it is a place: "in images", "(fileutils)".
# ("from" is left out: "who calls X from nova" asks for callers *in* nova.)
_PLACE_CUE = r"\b(?:in|under|inside|within)\s+"
# The end of a whole name: `images` in "in images." but not in "in images.py".
_WORD_END = r"(?!\w|\.\w)"
_OPEN_QUOTE = r"[`'\"(\[]?"  # "in `oslo_utils.fileutils`", "in (nova)"


def _without_ids(query: str) -> str:
    """The question with written-out node ids blanked (same length): an id's words are not places."""
    for start, end in reversed(_node_ids(query)):
        query = query[:start] + " " * (end - start) + query[end:]
    return query


def _cued(word: str, query: str, *, every: bool = False) -> bool:
    """True when the question writes `word` as a place: after "in/under/inside/within" (quoted or
    not) or inside parentheses that hold no list -- at any mention, or with `every`, at all of them."""
    query = _without_ids(query)
    # "(A, B, C)" lists subjects; "(oslo.utils)" or "(nova fileutils)" says where one is
    spans = [(m.start(), m.end()) for m in re.finditer(r"\([^)]*\)", query)
             if not re.search(r",|\b(?:and|or)\b", m.group(0))]
    hits = list(re.finditer(r"(?<![\w.])" + re.escape(word) + _WORD_END, query))

    def placed(m) -> bool:
        return bool(re.search(_PLACE_CUE + _OPEN_QUOTE + r"$", query[: m.start()], re.I)
                    or any(a < m.start() < b for a, b in spans))

    return bool(hits) and (all if every else any)(placed(m) for m in hits)


# Containers: named in passing they say where a symbol lives, they are not its subject. None of
# them has CALLS edges: C# `Solution` holds Projects, Oracle `Schema` holds procedures and tables,
# an Oracle `Database` holds Schemas, and a type holds its methods (calls go to the methods; an
# instantiation goes to the constructor).
_CONTAINER_LABELS = frozenset({"Solution", "Project", "Module", "Package", "File", "Namespace", "Crate",
                               "Schema", "Database",
                               "Class", "Interface", "Struct", "Trait", "Enum", "Record", "Protocol", "Object",
                               "Union"})


def _is_strong(c: str, query: str) -> bool:
    """A candidate that is unmistakably a code name: an id, `backticked`, dotted, snake_case, CamelCase."""
    return ("://" in c or f"`{c}`" in query or bool(re.search(r"[_.:\\]|[a-z][A-Z]", c))
            or (c[:1].isupper() and c.lower() not in _GRAMMAR and c.lower() not in _DOMAIN))


def _negated(q: str, query: str) -> bool:
    """True when `q` comes right after an excluding or alternative word (within three words)."""
    query = _without_ids(query)
    for m in re.finditer(r"(?<![\w.])" + re.escape(q) + r"(?![\w.])", query):
        before = " ".join(re.findall(r"[\w']+", query[: m.start()])[-3:])
        if _NO_NARROWING.search(before):
            return True
    return False


def _caller_place(q: str, query: str) -> bool:
    """True when every mention of `q` follows "from" (bare, quoted, backticked or in brackets):
    "who calls f from nova.utils" says where the callers sit, not which `f` is meant."""
    query = _without_ids(query)
    hits = list(re.finditer(r"(?<![\w.])" + re.escape(q) + _WORD_END, query))
    return bool(hits) and all(re.search(r"\bfrom\s+[`'\"(\[]*$", query[: m.start()], re.I) for m in hits)


def _qualifiers(c: str, cands: list[str], query: str) -> list[str]:
    """The other candidates that can say where `c` lives: code-like names, or plain words placed by
    "in/under ..." or inside parentheses. Domain words (`method`, `request`) never qualify."""
    out = []
    for q in cands:
        if q == c or q.lower() in _DOMAIN or "://" in q:  # an id names a node, not a place
            continue
        if _caller_place(q, query):
            continue
        if _is_strong(q, query) or _cued(q, query):
            out.append(q)
    return out


def _places(q: str, h: cx.Hit) -> bool:
    """True when `q` names whole segments of the hit's qualified name or file path: `oslo.utils` and
    `fileutils` match `oslo_utils.fileutils.delete_if_exists`, but `file` does not. Ids are not
    searched: they hold parameter names and kind words, not locations."""
    q = q.lower().strip("()")
    hay = " ".join(filter(None, (str(h.props.get("qualified_name") or ""), h.path or ""))).lower()
    # segment separators: . / (Python, paths), :: : (C++, Rust, file-local C), # (Java), \ (PHP)
    return any(re.search(r"(?:^|[\s./:#\\])" + re.escape(f) + r"(?:$|[\s./:#\\])", hay)
               for f in {q, q.replace(".", "_"), q.replace(".", "/"), q.replace("-", "_")})


def _narrow(pool: list[cx.Hit], c: str, cands: list[str], query: str) -> list[cx.Hit] | None:
    """The one hit (as a list) the question's places point at, or None. It doesn't narrow when a
    place is excluded or one of several ("excluding nova", "oslo.utils or nova"), when a place
    matches none of the hits ("(oslo utils)": `oslo` alone names nothing), or when two places
    point at different hits. A code-like name the question doesn't write as a place and that
    places none of the hits is no location at all (the other end of a path), so it is skipped --
    unless it is excluded or offered as an alternative ("in oslo.utils or other.module")."""
    if any(_negated(o, query) for o in cands if o != c and any(_places(o, h) for h in pool)):
        return None
    narrowed = pool
    for q in _qualifiers(c, cands, query):
        keep = [h for h in pool if _places(q, h)]
        if not keep and not _cued(q, query) and not _negated(q, query):
            continue  # a code name that is no location here (another path end), not an alternative
        if not keep or not any(h in narrowed for h in keep):
            return None
        narrowed = [h for h in narrowed if h in keep]
    return narrowed if len(narrowed) == 1 else None


def _resolve_first(graph, cands: list[str], n: int = 1, *, prefer_callable: bool = True, query: str = "",
                   skip_external: bool = False, accept=None, stop_on=frozenset()):
    """The first `n` candidates that resolve to exactly one symbol, as (hit, the text that named
    it), plus the first ambiguity seen. Other names in the question may narrow an ambiguous
    candidate. A container (Project/Module/Namespace/Crate/...) that resolves uniquely is passed over
    when it is really a hint about a callable the question names (and doesn't exclude): in a
    one-subject question when the question writes it as a place ("in X", "(X)") or it places a
    callable written as code; in a path question only when it is written as a place and places
    the callable, since it may be an end. `skip_external` passes over names that resolve only to a
    symbol outside the graph (`SQL` -> psycopg2.sql.SQL); `accept(hit, text)` passes over others.
    A name in `stop_on` (one the question `ticked`) that is ambiguous ends the search before any
    weaker word is tried: the question is about that name. After a ticked code name that isn't in
    the graph (`Gson.toJson`), plain words are passed over: one later in the question ("object") is
    not what it asks, while another code name (`delete_if_exists`) still is. The ambiguity is
    (the text, its candidates, the lookup's total)."""
    cache: dict[str, tuple[list[cx.Hit], int] | None] = {}

    def lookup(c: str):
        if c not in cache:
            try:
                cache[c] = cx.resolve_hits(graph, c, prefer_callable=prefer_callable)
            except cx.SymbolNotFound:
                cache[c] = None
        return cache[c]

    def is_hint(container: str) -> bool:
        for o in cands:
            if o == container or _negated(o, query) or (r := lookup(o)) is None:
                continue
            callables = [h for h in r[0] if h.label in gq.CALLABLE_LABELS]
            if not callables:
                continue
            # One subject: X is a hint when the question writes it as a place ("who calls f in
            # images", even if images holds neither f), or when it places a callable named as code.
            # A plain word placed by X ("show usage of oslo_utils.fileutils", where fileutils has a
            # usage()) may just be the question's verb, so X stays the subject.
            if n == 1 and (_cued(container, query)
                           or (_is_strong(o, query) and any(_places(container, h) for h in callables))):
                return True
            # A path question names two ends, and the other end may well hold the callable
            # ("path from fetch_image to images"): X is a hint there only when every mention of it
            # is a place ("in X" / "(X)"), so "from f in images to images" keeps images as an end.
            if n > 1 and _cued(container, query, every=True) and any(_places(container, h) for h in callables):
                return True
        return False

    found: list[tuple[cx.Hit, str]] = []
    ambiguous = None
    missed = False
    for c in cands:
        if missed and not found and c not in stop_on and not _CODE_NAME.search(c):
            continue
        r = lookup(c)
        if r is None:
            missed = missed or (c in stop_on and bool(_CODE_NAME.search(c)))
            continue
        pool, total = r
        # A lookup that filled its row cap may have left a same-named symbol out: then neither
        # one match for the place, nor the one callable among the rows returned, is the only one.
        capped = gq.lookup_truncated(total)
        if len(pool) > 1 and not capped:  # "in oslo.utils", "(oslo.utils fileutils)" may pick one
            pool = _narrow(pool, c, cands, query) or pool
        hit = pool[0] if len(pool) == 1 and not capped else None
        if hit is not None and hit.label in _CONTAINER_LABELS and is_hint(c):
            continue
        if hit is not None and skip_external and hit.external:
            continue
        if hit is not None and accept is not None and not accept(hit, c):
            continue
        if hit is None and c in stop_on and not found:
            return found, (c, pool, total)
        if hit is not None:
            if all(h.id != hit.id for h, _ in found):
                found.append((hit, c))
            if len(found) >= n:
                break
        elif ambiguous is None:
            ambiguous = (c, pool, total)
    return found, ambiguous


@dataclass
class Plan:
    """What a question asks for, read from its wording: the traversal (`kind`) and the symbols it
    names. `ask` renders it as the compact map; core/explore.py also returns the source of the
    symbols it names. `kind` is one of route, path, ambiguous, none, endpoints, trace, callees,
    callers, impact, neighbourhood, and for type hierarchies subtypes, supertypes, hierarchy (both),
    common (the closest supertype of `sym` and `other`) and most (the types with the most subtypes)."""
    kind: str
    query: str
    cands: list[str] = field(default_factory=list)
    sym: cx.Hit | None = None
    other: cx.Hit | None = None  # the second end of a path
    endpoint_id: str | None = None  # an endpoint named by its route ("POST /graphs/{id}")
    depth: int = 1
    direction: str = "upstream"  # impact only
    text: str | None = None  # the candidate list of an ambiguous name
    tie: tuple | None = field(default=None, repr=False, compare=False)  # ambiguous: (name, candidates, total)
    named: str | None = None  # the text in the question that named `sym`
    edge_types: tuple[str, ...] | None = None  # a path over these edges only (inheritance chains)
    labels: frozenset[str] | None = None  # most: the kinds of type ranked
    count_classes: bool = False  # most: rank by the classes below, not every subtype
    up: bool = False  # most: rank by the types above (supertypes), not those below
    count_kinds: frozenset[str] | None = None  # most, up: count only the supertypes of these kinds
    scores: tuple | None = field(default=None, repr=False, compare=False)  # most: the ranking, once computed


def route(graph, query: str, *, explore: bool = False) -> Plan:
    """The traversal a question asks for and the symbol(s) it names (no rendering). `explore`
    (core/explore.py) tries code-like names (`run_confirmed`, `Store.save`, `streamQuery`) before
    capitalised words (`SQL`, `Flow`) and skips names found only outside the graph."""
    q = (query or "").strip()
    if not q:
        raise ValueError("ask needs a question or a symbol name")
    low = q.lower()

    route_m = _ROUTE.search(q)
    if route_m:
        ep = _endpoint_by_route(graph, route_m.group(1).upper(), route_m.group(2))
        if ep is not None:
            return Plan("route", q, endpoint_id=ep)

    cands = _candidates(q)
    ticked = frozenset(m.group(1).strip() for m in _TICK.finditer(q))
    if explore:
        cands.sort(key=lambda c: 0 if c in ticked else 1 if _CODE_NAME.search(c) else 2)
    if _HIER.search(low):
        plan = _hierarchy_plan(graph, q, low, cands, ticked)
        if plan is not None:
            return plan
    if _PATH.search(low) or (_DOES_REACH.search(low) and not _IMPACT.search(low)):
        found, _ = _resolve_first(graph, cands, 2, query=q, skip_external=explore,
                                  accept=lambda hit, named: _path_end(hit, named, ticked, low))
        if len(found) == 2:  # "from A to B": order by where each name appears in the question
            found.sort(key=lambda pair: low.find(pair[1].lower()))
            return Plan("path", q, cands, sym=found[0][0], other=found[1][0])

    found, ambiguous = _resolve_first(graph, cands, 1, query=q, skip_external=explore, stop_on=ticked)
    if not found:
        if ambiguous:
            return Plan("ambiguous", q, cands, text=cx.ambiguous_text(*ambiguous), tie=ambiguous)
        return Plan("none", q, cands)
    sym, named = found[0]
    return _symbol_plan(q, cands, sym, named)


def _symbol_plan(q: str, cands: list[str], sym: cx.Hit, named: str) -> Plan:
    """The plan for a question about one symbol, `sym`, which the question names as `named`: the
    traversal the rest of its wording asks for."""
    low = q.lower()
    at = low.find(named.lower())
    # Read the intent from the question minus the symbol, so `who calls route` isn't taken as an
    # endpoint question and `trace_request` isn't a trace.
    low = re.sub(rf"(?<![\w.]){re.escape(named.lower())}(?![\w])", " ", low)
    # "directly or transitively" / "indirectly" asks for every level, as does "the whole closure"
    deep = bool(_FULL.search(low) or _DEEP.search(low))
    depth = gq.MAX_ALLOWED_DEPTH if deep else 1

    if _ENDPOINTS.search(low) and not _TRACE.search(low):
        return Plan("endpoints", q, cands, sym=sym, named=named)
    if _TRACE.search(low):
        return Plan("trace", q, cands, sym=sym, named=named)
    if _CALLEES.search(low):
        return Plan("callees", q, cands, sym=sym, depth=depth, named=named)
    if _CALLERS.search(low):
        return Plan("callers", q, cands, sym=sym, depth=depth, named=named)
    if _IMPACT.search(low):
        # an impact walk already goes a few hops; "transitively affected" asks for all of them
        return Plan("impact", q, cands, sym=sym, named=named,
                    depth=gq.MAX_ALLOWED_DEPTH if deep else gq.DEFAULT_MAX_DEPTH,
                    direction="downstream" if "downstream" in low else "upstream")
    reach = _REACHES.search(low)
    if reach:  # X reaches / reachable from X -> what X calls; reaches X -> who calls X (both transitive)
        down = (at < reach.start()) != (" " in reach.group(1))  # "reached by X": X is after the verb
        return Plan("callees" if down else "callers", q, cands, sym=sym, depth=max(depth, 3), named=named)
    return Plan("neighbourhood", q, cands, sym=sym, named=named)


_DOC_LABELS = frozenset({"Document", "Section"})  # the docs layer's nodes (ingestors/docs/schema.py)

_PATH_SLOTS = (
    # an end may be placed ("from fetch_image in images to images")
    re.compile(r"\bfrom\s+(\S+)(?:\s+in\s+\S+)?\s+to\s+(\S+)"),
    re.compile(r"\bbetween\s+(\S+)(?:\s+in\s+\S+)?\s+and\s+(\S+)"),
    re.compile(r"(\S+)\s*->\s*(\S+)"),
    re.compile(r"\b(?:does|do|can)\s+(\S+)\s+(?:reach|call|get to|lead to)\s+(\S+)"),
)


def _path_end(hit: cx.Hit, named: str, ticked: frozenset[str], low: str) -> bool:
    """Whether `named` can be one end of a path: it is `ticked` or code-shaped (snake_case, dotted,
    camelCase), or the symbol's exact name (same case) that is either Capitalised (`Store`) or sits
    in the path phrase itself ("path from route to sanitize"). A word that matches a symbol only in
    another case ("Django" -> a method `django`) or a plain word elsewhere in a long question ("they
    call it", "the retrieval strategy") is prose, not the second end of a path. Nor is a document or
    one of its sections, which the docs layer names after its heading ("Django"): a path is between code."""
    if hit.label in _DOC_LABELS:
        return False
    if named in ticked or _CODE_NAME.search(named):
        return True
    if str(hit.props.get("name") or "") != named:
        return False
    if named[:1].isupper():
        return True
    slots = {w.strip("`'\"()[],.;:?!") for p in _PATH_SLOTS for m in p.finditer(low) for w in m.groups()}
    return named.lower() in slots


def _resolve_types(graph, cands: list[str], n: int):
    """The types the candidates name, resolved as _resolve_first does: a Java class and its
    constructors share a name, and a hierarchy question is about the class."""
    found: list[tuple[cx.Hit, str]] = []
    ambiguous = None
    for c in cands:
        try:
            pool, _total = cx.resolve_hits(graph, c, prefer_callable=False)
        except cx.SymbolNotFound:
            continue
        types = [h for h in pool if h.label in TYPE_LABELS]
        if len(types) == 1:
            if all(h.id != types[0].id for h, _ in found):
                found.append((types[0], c))
            if len(found) >= n:
                break
        elif len(types) > 1 and ambiguous is None:
            ambiguous = cx.ambiguous_text(c, types, total=len(types))
    return found, ambiguous


def _hierarchy_plan(graph, q: str, low: str, cands: list[str], ticked: frozenset[str]) -> Plan | None:
    """The plan for a type-hierarchy question, or None when the question names no type, so it goes
    on to the other routes ("the implementation of save" is about a function). `ticked`: the names
    the question puts in backticks."""

    def code_like(named: str) -> bool:
        return named in ticked or bool(_CODE_NAME.search(named)) or named[:1].isupper()

    found, ambiguous = _resolve_types(graph, cands, 2)
    if _MOST.search(low) and not any(code_like(named) for _h, named in found):
        if _MOST_UP.search(low):
            subject = re.search(r"\b(?:which|what)\s+(?:\w+\s+)?(class|interface|trait|protocol)(?:es|s)?\b", low)
            counted = re.search(r"\bmost\s+(class|superclass|interface|trait|protocol)(?:es|s)?\b", low)
            return Plan("most", q, cands, labels=_type_kinds(subject), up=True, count_kinds=_type_kinds(counted))
        if re.search(r"\b(interface|trait|protocol)s?\b", low):
            labels = _ABSTRACT_LABELS
        elif re.search(r"\b(which|what)\s+(\w+\s+)?class\b|\b(base|super|parent)[ -]?class\b", low):
            labels = frozenset({"Class"})
        else:
            labels = None
        return Plan("most", q, cands, labels=labels,
                    count_classes=labels == _ABSTRACT_LABELS and bool(re.search(r"\bclasses\b", low)))
    named_types = [(h, named) for h, named in found if code_like(named)]
    if len(named_types) == 2:
        named_types.sort(key=lambda pair: low.find(pair[1].lower()))
        (a, named_a), (b, named_b) = named_types
        if _COMMON.search(low):
            return Plan("common", q, cands, sym=a, other=b)
        # "the subclasses of A and B" asks about each; "between A and B" asks for the chain joining them
        marked = _marked(low, named_a, named_b)
        hier = _hier_kind(marked, low)
        if hier and re.search(r"§\s*(,|\band\b|\bor\b|&)\s*§", marked) and not re.search(r"\bbetween\b", marked):
            return Plan(hier[0], q, cands, sym=a, other=b, named=named_a, depth=hier[1])
        return Plan("path", q, cands, sym=a, other=b, edge_types=_INHERIT)
    if not found:
        return Plan("ambiguous", q, cands, text=ambiguous) if ambiguous else None
    sym, named = found[0]
    hier = _hier_kind(_marked(low, named), low)
    if hier:
        return Plan(hier[0], q, cands, sym=sym, named=named, depth=hier[1])
    return None


def _marked(low: str, *names: str) -> str:
    """The question with each name written as "§", so the verb's side tells the direction."""
    for named in names:
        low = re.sub(rf"(?<![\w.]){re.escape(named.lower())}(?![\w])", "§", low.replace("`", ""))
    return low


def _hier_kind(marked: str, low: str) -> tuple[str, int] | None:
    """Subtypes, supertypes or both ("hierarchy") of the type(s) a `_marked` question names, and how
    deep; None when the wording asks for none of them."""
    up, down = bool(_UP.search(marked)), bool(_DOWN.search(marked))
    depth = 1 if re.search(r"\b(direct(ly)?|immediate)\b", marked) and not _DEEP.search(marked) else gq.MAX_ALLOWED_DEPTH
    if up != down:
        return ("supertypes" if up else "subtypes"), depth
    if re.search(r"\bhierarch|\binheritance (tree|graph)", low):
        return "hierarchy", depth
    return None


def _type_kinds(m: re.Match | None) -> frozenset[str] | None:
    """The type labels a matched noun names: an interface/trait/protocol the abstract ones, a class
    Class; None (every kind) when there is no noun."""
    if m is None:
        return None
    return _ABSTRACT_LABELS if m.group(1) in ("interface", "trait", "protocol") else frozenset({"Class"})


def answer(graph, plan: Plan, budget: int | None = None) -> str:
    """The compact text answer for a plan (what `ask` returns)."""
    kind, sym = plan.kind, plan.sym
    if kind == "route":
        return cx.trace(graph, plan.endpoint_id, budget=budget)
    if kind == "path":
        return path_answer(graph, sym, plan.other, budget, plan.edge_types)
    if kind in ("subtypes", "supertypes", "hierarchy"):
        if plan.other is None:
            return hierarchy_answer(graph, sym, kind, budget, plan.depth)
        half = ((budget or cx.DEFAULT_BUDGET) - 50) // 2  # two types named: each gets half
        return "\n".join(hierarchy_answer(graph, t, kind, half, plan.depth) for t in (sym, plan.other))
    if kind == "common":
        return common_answer(graph, sym, plan.other, budget)
    if kind == "most":
        return most_answer(graph, plan, budget)
    if kind == "ambiguous":
        return plan.text
    if kind == "none":
        return _no_symbol(graph, plan.query, plan.cands, budget)
    if kind == "endpoints":
        return endpoints_answer(graph, sym, budget)
    if kind == "trace":
        return cx.trace(graph, sym.id, budget=budget)
    if kind in ("callees", "callers"):
        return cx.calls(graph, sym.id, kind, plan.depth, budget=budget, limit=_WALK_LIMIT)
    if kind == "impact":
        # walk past the default 200 nodes: tests count toward the cap, and "how many" needs the count
        return cx.impact(graph, sym.id, plan.direction, max(plan.depth, 1), budget=budget, limit=_WALK_LIMIT)
    return neighbourhood(graph, sym, budget)


def ask(graph, query: str, budget: int | None = None) -> str:
    """The compact answer to a question. A code name the question writes that the graph has no
    symbol for is answered through its nearest existing name (`parseBool` for `parseBoolOrDefault`),
    and one with no near name gets a text search of the projects' files: the answer is never empty."""
    q = (query or "").strip()
    if not q:
        raise ValueError("ask needs a question or a symbol name")
    q, swaps, missing = _near_question(graph, q)
    cap = int(cx.budget_chars(budget) * ANSWER_CAP)
    terms = missing + [t for t in _DASHED.findall(q) if re.search(r"\d", t)]
    found_text = text_search.block(graph, terms) if terms else None
    if found_text:
        budget = max((budget or cx.DEFAULT_BUDGET) - len(found_text) // cx.CHARS_PER_TOKEN, cx.MIN_BUDGET)
    try:
        text = _graph_answer(graph, q, budget, missing)
    except Exception:  # a code scan that fails (a timeout on a huge graph): the plain answer stands
        text = answer(graph, route(graph, q), budget)
    if not found_text and missing and "no symbol is named" not in text:
        try:  # no project folder here: the graph's code
            found_text = _mentions_answer(graph, missing, budget)
        except Exception:  # a timeout on a huge graph
            found_text = None
    head = "".join(f"no symbol is named {a}; the nearest name in the graph is {b}:\n" for a, b in swaps)
    if text.startswith(_NOTHING) and found_text:
        return head + found_text
    # The follow-words block ends the graph's answer: the cut falls on the lists before it.
    follow_at = text.find("\n\n" + _FOLLOW_HEAD)
    body, follow = (text[:follow_at], text[follow_at:]) if follow_at >= 0 else (text, "")
    room = cap - len(head) - len(follow) - (len(found_text) + 2 if found_text else 0)
    return head + _clip(body, max(room, 800)) + follow + (f"\n\n{found_text}" if found_text else "")


_NOTHING = "no symbol in "
# `CVE-2023-25568`, `inputs_2-create`: an identifier joined by dashes, searched as text
_DASHED = re.compile(r"(?<![\w-])[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+(?![\w-])")


def _near_question(graph, q: str) -> tuple[str, list[tuple[str, str]], list[str]]:
    """The question with each code name the graph has no symbol for replaced by its nearest existing
    name, the (name, nearest) pairs, and the code names with no near name either."""
    swaps, missing = [], []
    for c in _named(q):
        if _tier(c, q) < 3 or "://" in c or not _not_a_symbol(graph, c):
            continue
        near = _near_name(graph, c)
        if near:
            swaps.append((c, near))
            # put in as written: a PHP name's backslashes are no escapes
            q = re.sub(r"(?<![\w.])" + re.escape(c) + r"(?![\w])", lambda _m, near=near: near, q)
        elif len(c) >= 4:
            missing.append(c)
    return q, swaps, missing


def _near_name(graph, c: str) -> str | None:
    """The nearest existing name for a code name the graph has no symbol for: a code-shaped part of a
    dotted name (`gitContext` of `Build.gitContext`, `outputSchema` of `outputSchema.parse`), else
    the longest leading part of its last segment that is itself code-shaped and a name (`parseBool`
    of `parseBoolOrDefault`, `metric_threshold` of `metric_threshold_rule`), else the shortest name
    that starts with it."""
    segs = [s for s in re.split(r"::|\\|\.|/|#", c) if s]
    last = segs[-1] if segs else c
    tries = [s for s in ([last] if len(segs) > 1 else []) + list(reversed(segs[:-1]))
             if len(s) >= 4 and re.search(r"_|[a-z0-9][A-Z]", s)]
    bounds = [m.start() for m in re.finditer(r"(?<=[a-z0-9])(?=[A-Z])|_", last)]
    tries += [last[:b] for b in reversed(bounds)
              if len(last[:b]) >= 5 and re.search(r"[a-z0-9]_[a-zA-Z0-9]|[a-z0-9][A-Z]", last[:b])]
    for t in tries:
        if not _not_a_symbol(graph, t):
            return t
    if len(last) >= 5:
        rows = graph.ro_query(
            "MATCH (n:Entity) WHERE n.name STARTS WITH $c AND size(n.name) > size($c) AND NOT n:Parameter "
            "AND NOT n:Section AND NOT n:Document "  # a docs-layer heading or file names no code
            "RETURN n.name ORDER BY size(n.name) LIMIT 1", {"c": last}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
        if rows:
            return str(rows[0][0])
    return None


def _graph_answer(graph, q: str, budget: int | None, missing: list[str]) -> str:
    """The graph's answer to `q`. `missing`: the code names of `q` with no symbol and no near name."""
    plan = route(graph, q)
    if plan.kind == "ambiguous" and plan.tie is None:  # a type-hierarchy question's type: its candidate list
        return answer(graph, plan, budget)
    # A where/how question that names no symbol the graph has (only words, or code names it lacks):
    # the code that mentions its words. A call question about a function it writes as a plain word
    # ("which functions call save", "where is render called") keeps its callers, callees or impact.
    traversal = plan.kind in _SYMBOL_KINDS - {"neighbourhood"} and plan.sym.label in gq.CALLABLE_LABELS
    if plan.kind in _ONE_SYMBOL_KINDS and not traversal and _WHERE.search(plan.query.lower()) and not [
            c for c in _named(plan.query) if c not in missing and not _not_a_symbol(graph, c)]:
        text = where_answer(graph, plan.query, budget)
        if text:
            return text
    if plan.kind in _ONE_SYMBOL_KINDS:
        better = _better_named(graph, plan.query, (plan.sym, plan.named) if plan.sym is not None else None, budget)
        if better:
            return better
    if plan.kind == "ambiguous" and plan.tie is not None:
        return _tie_with_follow(graph, plan.query, *plan.tie, budget)
    if plan.kind == "none":
        return _no_symbol_answer(graph, plan.query, plan.cands, budget)
    if plan.kind not in _SYMBOL_KINDS:
        return answer(graph, plan, budget)
    q, named = plan.query, plan.named
    others = _other_names(graph, q, named, plan.sym)
    shown, rest = others[:MORE_NAMES], others[MORE_NAMES:]
    answered = [plan.sym] + [h for _, h, _ in shown if h is not None]
    answered += [h for _, h, tie in shown if h is None for h in tie[0]]
    follow = follow_words(graph, q, answered, [named] + [n for n, _, _ in others])
    if follow:  # the block's share comes out of the budget, so the whole answer stays bounded
        budget = max((budget or cx.DEFAULT_BUDGET) - len(follow) // cx.CHARS_PER_TOKEN, cx.MIN_BUDGET)
    # A question naming several symbols gets each of them answered, in the order it names them, with
    # an equal share of the budget: a note naming the others was seldom acted on, so an answer about
    # the first name alone left the agent to grep for the rest.
    each = (budget or cx.DEFAULT_BUDGET) // (1 + len(shown)) if shown else budget
    text = _answer_for(graph, plan, each)
    for name, hit, tie in shown:
        text += "\n\n" + (_answer_for(graph, _symbol_plan(q, plan.cands, hit, name), each) if hit is not None
                          else _tie_answer(graph, q, name, *tie, each))
    if rest:
        text += ("\n\nalso named in the question (where each is; ask about one for its callers or uses, "
                 "several calls can run at the same time):")
        for name, hit, tie in rest:
            if hit is not None:
                text += f"\n  {name}: {hit.qualified}  {hit.label}  {hit.location() if hit.path else '(no file)'}"
            else:
                text += f"\n  {name}: names {len(tie[1])} symbols" + "".join(
                    f"\n    {h.qualified}  {h.label}  {h.location()}" for h in tie[1][:_TIE_SHOWN])
    if follow:
        text += "\n\n" + follow
    return text


# The plan kinds read from one name of the question (not a route, a path or a type hierarchy): a
# where/how question that names no code gets the code that mentions its words instead.
_ONE_SYMBOL_KINDS = frozenset({"none", "ambiguous", "endpoints", "trace", "callees", "callers", "impact",
                               "neighbourhood"})
# ... and of those, the ones that answer about one symbol
_SYMBOL_KINDS = _ONE_SYMBOL_KINDS - {"none", "ambiguous"}

# -- a name several symbols share ---------------------------------------------------------------

_TIE_SHOWN = 3    # candidates answered when the question does not tell them apart
_TIE_LISTED = 8   # other candidates named with their place
# Members a lookup sets aside for callables: a field of the same name may be the one meant.
_TIE_MEMBER_LABELS = ("Field", "Property", "Const", "Constant", "Variable", "EnumMember")
_MEMBER_EDGES = "HAS_METHOD|HAS_FIELD|HAS_PROPERTY|HAS_CONST|HAS_FUNCTION"


def _tie_pool(graph, c: str, pool: list, total: int) -> list:
    """The candidates of a name several symbols share: the lookup's pool plus the fields, properties
    and constants of the same name (in any case for a name of several words: `maxSize` for
    `MaxSize`), which a lookup that prefers callables sets aside. Tests and outside placeholders only
    when nothing else is left."""
    bare = re.split(r"::|\\|\.|#", c)[-1]
    where = " OR ".join(f"n:{lbl}" for lbl in _TIE_MEMBER_LABELS)
    # any case only for a name of several words: `maxItems` is `MaxItems`, but a field `node` is not `Node`
    same = "toLower(n.name) = toLower($n)" if len(_name_tokens(bare)) > 1 else "n.name = $n"
    rows = graph.ro_query(
        f"MATCH (n:Entity) WHERE {same} AND ({where}) RETURN n LIMIT 20",
        {"n": bare}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    seen = {h.id for h in pool}
    merged = list(pool) + [h for h in cx.make_hits(graph, [(r[0], {}) for r in rows]) if h.id not in seen]
    return [h for h in merged if not h.test and not h.external] or merged


def _tie_scores(graph, cands: list, c: str, q: str) -> dict[str, int]:
    """How strongly the rest of the question points at each candidate: one point per question word
    that names its project or a whole segment of its path or qualified name (a folder, a package:
    "server", "mfs"), two per other code name of the question that is its sibling (a member of the
    same type or package, or a symbol of the same file: `AppendAnnounce` next to the field
    `Announce`). Words that say where the callers are ("from nova") or describe the question
    (`request`, `method`) don't count, and none counts when the question excludes or offers several
    places ("excluding nova", "oslo.utils or nova")."""
    own = _name_tokens(c) | {c.lower()}
    words = [w for w in _candidates(q) if w != c and "://" not in w and len(w) >= 3
             and w.lower() not in own and w.lower() not in _GRAMMAR and w.lower() not in _DOMAIN
             and not _caller_place(w, q)]
    # Like `_narrow`: an excluded or alternative place, or a place the question writes that places
    # none of them ("(oslo utils)": `oslo` alone names nothing), leaves the choice open.
    placed = {w for w in words if any(_places(w, h) for h in cands)}
    if any(_negated(w, q) and (w in placed or _is_strong(w, q) or _cued(w, q)) for w in words) or any(
            _cued(w, q) and w not in placed for w in words if w.lower() not in _FILLER):
        return {h.id: 0 for h in cands}
    scores = {h.id: sum(1 for w in words if _places(w, h) or w.lower() == _project_name(h.id).lower())
              for h in cands}
    # siblings: the other code names, not those that already count as a place of a candidate
    named = set(_named(q))
    bare = list(dict.fromkeys(re.split(r"::|\\|\.|#", w)[-1] for w in words
                              if w in named and not any(_places(w, h) for h in cands)))
    if not bare:
        return scores
    siblings = dict(graph.ro_query(
        f"UNWIND $ids AS i MATCH (o)-[:{_MEMBER_EDGES}]->(n:Entity {{id: i}}) "
        f"MATCH (o)-[:{_MEMBER_EDGES}]->(s) WHERE s.name IN $names AND s.id <> i "
        "RETURN i, count(DISTINCT s.name)", {"ids": [h.id for h in cands], "names": bare},
        timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set)
    files: dict[str, set] = {}
    for path, name in graph.ro_query(
            "MATCH (s:Entity) WHERE s.name IN $names AND s.file_path IS NOT NULL AND NOT (s:Module OR s:Package "
            "OR s:Namespace OR s:File OR s:Project) RETURN s.file_path, s.name",
            {"names": bare}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set:
        files.setdefault(path, set()).add(name)
    for h in cands:
        near = len(files.get(h.path or "", set()) - {h.props.get("name")})
        scores[h.id] += 2 * max(int(siblings.get(h.id, 0)), near)
    return scores


def _break_tie(graph, c: str, pool: list, total: int, q: str, anchors: list) -> tuple[list, list]:
    """(the candidates to answer, all candidates) for a name several symbols share. The question
    settles it when the name is overloads of one function or one candidate sits in the file of a
    symbol it names (`_settle`), or when its other words point at one candidate more than at the rest
    (`_tie_scores`). Otherwise the first _TIE_SHOWN candidates, best pointed at first."""
    cands = _tie_pool(graph, c, pool, total)
    if len(cands) == 1:
        return cands, cands
    pick = _settle(cands, anchors) if not gq.lookup_truncated(total) else None
    if pick is not None:  # overloads of one function are one candidate
        one = len({h.id.split("(", 1)[0] for h in cands}) == 1
        return [pick], [pick] if one else cands
    scores = _tie_scores(graph, cands, c, q)
    ranked = sorted(cands, key=lambda h: (-scores.get(h.id, 0), h.label in _CONTAINER_LABELS,
                                          h.label not in gq.CALLABLE_LABELS, h.path or "~", h.line or 0))
    top = scores.get(ranked[0].id, 0)
    # a lookup that filled its row cap may have left the one meant out: then no candidate is the one
    if top > 0 and scores.get(ranked[1].id, 0) < top and not gq.lookup_truncated(total):
        return [ranked[0]], ranked
    return ranked[:_TIE_SHOWN], ranked


def _tie_with_follow(graph, q: str, c: str, pool: list, total: int, budget: int | None) -> str:
    """A question whose subject is a name several symbols share: the tie answer, then the question's
    other words followed from the symbols answered."""
    chosen, cands = _break_tie(graph, c, pool, total, q, [])
    follow = follow_words(graph, q, chosen, [c])
    if follow:
        budget = max((budget or cx.DEFAULT_BUDGET) - len(follow) // cx.CHARS_PER_TOKEN, cx.MIN_BUDGET)
    text = _tie_answer(graph, q, c, chosen, cands, total, budget)
    return text + ("\n\n" + follow if follow else "")


def _tie_answer(graph, q: str, c: str, chosen: list, cands: list, total: int, budget: int | None) -> str:
    """The answer for a name several symbols share: never a list to pick from. The one candidate the
    question settles (with the others named), else the first few, each with an equal share of the
    budget."""
    more = "at least " if gq.lookup_truncated(total) else ""
    count = max(len(cands), total) if more else len(cands)
    rest = [h for h in cands if h not in chosen]
    words = _candidates(q)
    tail = ""
    if rest:
        tail = (f"\nother symbols named {c!r}: " + ", ".join(f"{h.qualified} {h.location()}" for h in rest[:_TIE_LISTED])
                + (f", +{len(rest) - _TIE_LISTED} more" if len(rest) > _TIE_LISTED else ""))
    if len(chosen) == 1 and not more:
        text = _answer_for(graph, _symbol_plan(q, words, chosen[0], c), budget)
        if rest:
            text = (f"{c!r} names {more}{count} symbols; the question's words point at this one "
                    f"(pass an id to ask about another):\n{text}{tail}")
        return text
    each = (budget or cx.DEFAULT_BUDGET) // len(chosen)
    head = (f"{c!r} matches {more}{count} symbols and the question does not say which one; the first "
            f"{len(chosen)} {'is' if len(chosen) == 1 else 'are'} answered (pass an id to ask about one alone):")
    parts = ["\n".join([head] + [f"  {h.qualified}  {h.label}  {h.location()}  id={h.id}" for h in chosen])]
    parts += [_clip(_answer_for(graph, _symbol_plan(q, words, h, c), each), cx.budget_chars(each))
              for h in chosen]
    return "\n\n".join(parts) + tail


def _clip(text: str, chars: int) -> str:
    """`text` cut at a line end to at most `chars` characters, saying how many lines were cut."""
    if len(text) <= chars:
        return text
    head = text[: max(chars - 110, 0)].rsplit("\n", 1)[0]
    cut = text.count("\n") - head.count("\n")
    return head + f"\n  ... {cut} more line(s) cut to keep the answer short (ask about one symbol for all of it)"


# The whole answer, at most: this many times the budget's characters (12,000 at the default budget).
ANSWER_CAP = 1.5


# How many more symbols than the first one a question naming several gets answers for; past that, a note.
MORE_NAMES = 2


def _other_names(graph, q: str, named: str, sym: cx.Hit) -> list[tuple[str, cx.Hit | None, tuple | None]]:
    """The other code names of the question that are in the graph, in question order, as (name, hit,
    None) for one symbol or (name, None, (chosen, candidates, total)) for a name several symbols share
    that the question does not settle (`_break_tie`). Names of the answered symbol (or a part of a
    dotted name) are left out, and so is a second name for a symbol already in the list."""
    out: list = []
    seen = {sym.id}
    pools: dict[str, tuple] = {}
    for c in _named(q):
        if c == named or c in named.split(".") or named in c.split("."):
            continue
        try:
            pool, total = cx.resolve_hits(graph, c, prefer_callable=True)
        except cx.SymbolNotFound:
            continue
        if len(pool) == 1 and not gq.lookup_truncated(total):
            hit = pool[0]
            if hit.id in seen:
                continue
            seen.add(hit.id)
        else:
            hit = None
            pools[c] = (pool, total)
        out.append((c, hit, None))
    # A name several symbols share: the rest of the question may settle it (the one candidate in the
    # file of a symbol already answered, overloads of one name, or the words around it), else the
    # first few candidates are answered.
    anchors = [sym] + [h for _, h, _ in out if h is not None]
    for k, (c, hit, _) in enumerate(out):
        if hit is None:
            pool, total = pools[c]
            chosen, cands = _break_tie(graph, c, pool, total, q, anchors)
            if len(chosen) == 1 and chosen[0].id in seen:  # another name for a symbol already answered
                out[k] = None
            elif len(chosen) == 1:
                seen.add(chosen[0].id)
                out[k] = (c, chosen[0], None)
            else:
                out[k] = (c, None, (chosen, cands, total))
    return [o for o in out if o is not None]


def _settle(pool: list[cx.Hit], anchors: list[cx.Hit], total: int | None = None) -> cx.Hit | None:
    """The one candidate of an ambiguous name that the question settles, or None: overloads of one
    function (ids equal up to the signature; the first is answered), else the one candidate that
    sits in the file of a symbol the question names unambiguously. Never when the lookup set other
    symbols of the name aside: a non-callable of the same name may be the one meant (a config field
    `Announce`, say, next to an interface method and its mock)."""
    if total is not None and total > len(pool):
        return None
    live = [h for h in pool if not h.test and not h.external] or pool
    if len(live) == 1:
        return live[0]
    if len({h.id.split("(", 1)[0] for h in live}) == 1:
        return min(live, key=lambda h: h.line or 0)
    files = {a.path for a in anchors if a.path}
    near = [h for h in live if h.path in files]
    return near[0] if len(near) == 1 else None


def _tier(c: str, q: str) -> int:
    """How surely a candidate names code: 3 written as code (an id, `backticked`, snake_case, dotted,
    `A::b`, `A\\B`, camelCase), 2 only capitalised ("Model", "Atlas"), 1 a plain word."""
    if "://" in c or f"`{c}`" in q or re.search(r"[_.:\\]|[a-z][A-Z]", c):
        return 3
    return 2 if c[:1].isupper() else 1


def _better_named(graph, q: str, found: tuple[cx.Hit, str] | None, budget: int | None) -> str | None:
    """When the answer would be about a plainer word than a code name the question writes, the code
    name's own answer: the one or few symbols it names (`_tie_answer`), else the code that mentions it
    (a config key, a string), else the names close to it. None when the pick stands. So
    `sync_to_async` (two overloads) no longer loses to the word "context", nor
    `metric_threshold_config` (a schema key) to "Atlas" from "Atlas API"."""
    hit, picked = found if found else (None, None)
    top = _tier(picked, q) if picked else 0
    # A code name written as a place ("who calls area in com.geo.Detail"), or one that places the
    # picked symbol, says where the subject is: it is not a rival subject.
    names = [c for c in _named(q) if _tier(c, q) > top and not _cued(c, q)
             and not (hit is not None and _places(c, hit))]
    if not names:
        return None
    for tier in (3, 2):
        group = [c for c in names if _tier(c, q) == tier]
        for c in group:
            try:
                pool, total = cx.resolve_hits(graph, c, prefer_callable=True)
            except cx.SymbolNotFound:
                continue
            if len(pool) > 1 or gq.lookup_truncated(total):
                return _tie_with_follow(graph, q, c, pool, total, budget)
        if tier == 3:
            missing = [c for c in group if _not_a_symbol(graph, c)]
            if len(missing) < len(group):  # a code name that exists is answered; the missing get the text search
                return None
            text = _mentions_answer(graph, missing, budget) if missing else None
            if text:
                return text
            if missing and picked and _tier(picked, q) == 1:
                near = _no_symbol_answer(graph, q, [re.split(r"::|\\|\.", c)[-1] for c in missing], budget)
                return f"no symbol named {', '.join(missing)} in the graph, and no code mentions it.\n{near}"
    return None


def _not_a_symbol(graph, c: str) -> bool:
    """True when no symbol of the graph has the name `c`."""
    try:
        cx.resolve_hits(graph, c, prefer_callable=True)
    except cx.SymbolNotFound:
        return True
    return False


def _mentions_answer(graph, names: list[str], budget: int | None) -> str | None:
    """Code names the graph has no symbol for (a config key, a string, a field written in a tag):
    the functions and types whose code mentions them, with the lines."""
    names = [n for n in names if len(n) >= 4 and "://" not in n]
    if not names:
        return None
    rows = graph.ro_query(
        "MATCH (n) WHERE (n:Function OR n:Method OR n:Class OR n:Struct OR n:Interface OR n:Trait OR n:Enum) "
        "AND any(w IN $w WHERE n.source CONTAINS w) "
        "WITH n LIMIT $cap "
        "OPTIONAL MATCH (f:File)-[:DEFINES]->(n) OPTIONAL MATCH (n)-[:DEFINED_IN]->(i:File) "
        "WITH n, collect(coalesce(n.file_path, f.path, i.path))[0] AS fp "
        "RETURN n.id, coalesce(n.qualified_name, n.name), fp, n.line_start, n.source",
        {"w": names, "cap": _USES_SCAN}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    hits = []
    for nid, label, path, start, src in rows:
        lines = [(k, t) for k, t in enumerate((src or "").splitlines()) if any(w in t for w in names)]
        if lines:
            hits.append((gq.is_test(path, label), path or "", start or 1, nid, label, lines))
    if not hits:
        return None
    hits.sort(key=lambda h: (h[0], h[1], h[2]))
    out = [f"no symbol is named {', '.join(names)}; it is in the code of {len(hits)} function(s) or type(s), "
           f"{sum(1 for h in hits if h[0])} of them tests:"]
    limit = cx.budget_chars(budget)
    for shown, (_t, path, start, nid, label, lines) in enumerate(hits):
        if shown >= _USES_SHOWN or sum(len(x) + 1 for x in out) > limit:
            out.append(f"  ... {len(hits) - shown} more")
            break
        out.append(f"  {'/'.join(p for p in (_project_name(nid), path) if p)}:{start}  {label}")
        for k, t in lines[:_USES_LINES]:
            out.append(f"      {start + k}: {t.strip()[:160]}")
    return "\n".join(out)


def _answer_for(graph, plan: Plan, budget: int | None) -> str:
    """The answer for a plan about one symbol. A type, enum, constant or field is used, not called,
    so a callers question or a bare name gets where it is used (uses_answer) rather than "no
    callers". An interface, trait or protocol keeps the call answer: what implements it is a
    type-hierarchy question."""
    sym = plan.sym
    callable_ = sym.label in gq.CALLABLE_LABELS
    abstract = sym.label in _ABSTRACT_LABELS
    if plan.kind == "callers":
        if not callable_ and not abstract:
            text = uses_answer(graph, sym, budget)
            if text:
                return text
        return _with_uses(graph, sym, answer(graph, plan, budget), budget)
    if plan.kind == "neighbourhood" and not abstract:
        if not callable_:
            return uses_answer(graph, sym, budget) or answer(graph, plan, budget)
        return _with_uses(graph, sym, answer(graph, plan, budget), budget)
    return answer(graph, plan, budget)


_NO_CALLERS = re.compile(r"^no callers(?: in the graph)?(?: \(.*\))?$", re.M)


def _with_uses(graph, sym: cx.Hit, text: str, budget: int | None) -> str:
    """A function's callers answer, completed with the code that names it without a call edge (passed as
    a callback, a call the graph did not resolve, a reference) and the tests that name it, so the answer
    covers every place a grep for the name finds: an agent otherwise greps the names an answer covered,
    to see every line and the tests, before changing them."""
    found = _uses(graph, sym)
    if not found or not found[0]:
        return text
    uses = found[0]
    callers = {r[0] for r in graph.ro_query(
        "MATCH (c)-[:CALLS]->(n:Entity {id: $id}) RETURN DISTINCT c.id", {"id": sym.id},
        timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set}
    # Test callers are hidden in the callers answer ("N in tests hidden"), so they belong here too.
    extra = [u for u in uses if u[2] not in callers or u[0]]
    if not extra:
        return text
    if _NO_CALLERS.search(text):
        head = ["no call edge reaches it, but code names it (a call the graph did not resolve, or a reference):"]
        return text + "\n" + "\n".join(_render_uses(extra, budget, head))
    # Next to call edges a bare text match on a common name (`json`) is mostly other symbols: list only
    # the sure places (its folder, or the name with its owner/package) and count the rest.
    sure = [u for u in extra if not u[1]]
    other = len(extra) - len(sure)
    tail = (f"; {other} more function(s) hold the word {found[4]!r} and may be other symbols" if other else "")
    if not sure:
        return text + ("\n" + tail[2:] if other else "")
    head = [f"also named outside the callers above ({len(sure)} sure: references, calls the graph did not "
            f"resolve, tests{tail}):"]
    return text + "\n" + "\n".join(_render_uses(sure, budget, head))


# -- answers ------------------------------------------------------------------------------------


def neighbourhood(graph, sym: cx.Hit, budget: int | None) -> str:
    """A bare symbol: where it is, its doc line, direct callers and direct callees."""
    total = budget or cx.DEFAULT_BUDGET
    head = [cx.center_line(sym)]
    doc = str(sym.props.get("doc") or "").strip().splitlines()
    if doc:
        head.append(f"doc: {doc[0][:160]}")
    parts = ["\n".join(head)]
    for direction, noun in (("upstream", "callers"), ("downstream", "callees")):
        walk = gq.walk_levels(graph, sym.id, direction, 1, ("CALLS",), limit=gq.DEFAULT_TRAVERSAL_LIMIT)
        hits, hidden = cx._split_tests(cx.hits_from_walk(graph, walk), False)
        line = cx._count_line(noun, hits, hidden, 1) if hits else f"no {noun}"
        parts.append(cx.render([line], hits, budget=(total - 100) // 2,
                               narrow=f'{"who_calls" if noun == "callers" else "callees"}(...)'))
    return "\n".join(parts)


# A member is used through its owner or an instance (`Packages::INERTIA`, `$this->roster`, `cfg.timeout`),
# so its name only counts after an access operator; a type, enum or constant counts as a whole word.
_MEMBER_LABELS = frozenset({"Property", "Field", "EnumMember", "Const", "Constant", "Variable", "Attribute"})
# Containers are named in imports and paths, not used: their mentions say nothing about where they matter.
_NO_USES_LABELS = frozenset({"Namespace", "Package", "Module", "File", "Project", "Crate", "Solution", "Folder"})
_USES_SCAN = 800  # functions whose code holds the name, read at most
_USES_SHOWN = 8   # functions listed with their lines in a long list
_USES_ALL = 20    # a list this short is shown whole
_USES_FILES = 40  # places named on the "also in" / "in tests" lines
_USES_LINES = 2   # lines shown per function


def _qualifier(sym: cx.Hit) -> str | None:
    """The owner or package name written before the symbol in code: `Packages` for
    `Laravel\\Roster\\Enums\\Packages::INERTIA`-style members, `providing` for `providing.Exchange`."""
    parts = [p for p in re.split(r"::|\\|\.|/", str(sym.qualified or "")) if p]
    return parts[-2] if len(parts) >= 2 and parts[-2] != parts[-1] else None


def _uses(graph, sym: cx.Hit):
    """The code that names `sym`, as (uses, scan capped, qualifier, home folder, name, how), where uses =
    [(is_test, unsure, id, label, path, start, lines)] sorted: non-test first, sure first. None when
    the name is too short or names a container or a docs-layer node (a heading's words in code are no
    use of it)."""
    name = re.split(r"[\\.:]", str(sym.props.get("name") or ""))[-1].lstrip("$")
    if len(name) < 2:
        return None
    if sym.label in _MEMBER_LABELS:
        pat = re.compile(r"(?:::|->|\?\.|\.)\s*\$?" + re.escape(name) + r"(?!\w)")
    else:
        pat = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?!\w)")
    if sym.label in _NO_USES_LABELS or sym.label in _DOC_LABELS:
        return None
    # The defining file: the node's own file_path, else the File that DEFINES it or its owner (PHP
    # methods carry no file_path), so the answer has a path and test code can be told apart.
    rows = graph.ro_query(
        "MATCH (n) WHERE (n:Function OR n:Method OR n:Class OR n:Struct OR n:Interface OR n:Trait "
        "OR n:Enum OR n:Record OR n:Object) AND n.source CONTAINS $name "
        "WITH n LIMIT $cap "
        "OPTIONAL MATCH (f:File)-[:DEFINES]->(n) "
        "OPTIONAL MATCH (o)-[:HAS_METHOD]->(n) "
        "OPTIONAL MATCH (g:File)-[:DEFINES]->(o) "
        "OPTIONAL MATCH (o)-[:DEFINED_IN]->(h:File) "
        "OPTIONAL MATCH (n)-[:DEFINED_IN]->(i:File) "
        "WITH n, collect(coalesce(n.file_path, f.path, g.path, h.path, i.path))[0] AS fp "
        "RETURN n.id, n.name, n.qualified_name, fp, n.line_start, n.source, (n:Function OR n:Method)",
        {"name": name, "cap": _USES_SCAN},
        timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    # A use that names the owner or package (`providing.Exchange`, `Packages::INERTIA`) or sits in the
    # symbol's own folder is surely this symbol; a bare name elsewhere may be another one. Sure ones first.
    qual = _qualifier(sym)
    qpat = re.compile(r"(?<![\w$])" + re.escape(qual) + r"\s*(?:::|->|\\|\.)\s*\$?" + re.escape(name) + r"(?!\w)") if qual else None
    home = (sym.path or "").rsplit("/", 1)[0] if sym.path and "/" in sym.path else None
    uses = []
    # Type bodies are read too, for class-level code (`private $map = [... Packages::INERTIA]`); a line a
    # function body also holds is counted once, with the function.
    in_functions: set[tuple] = set()
    for nid, nm, qn, path, start, src, is_fn in rows:
        if is_fn:
            for k, t in enumerate((src or "").splitlines()):
                if pat.search(t):
                    in_functions.add((path, (start or 1) + k))
    for nid, nm, qn, path, start, src, is_fn in rows:
        if nid == sym.id:
            continue
        # The symbol's own definition line (a method's declaration inside its type's body) is no use.
        own = (sym.path, sym.line) if sym.path and sym.line else None
        lines = [(k, t) for k, t in enumerate((src or "").splitlines())
                 # a signature line counts too (`func f(r ProvideManyRouter)`); the symbol's own is skipped below
                 if pat.search(t) and (is_fn or (path, (start or 1) + k) not in in_functions)
                 and (path, (start or 1) + k) != own]
        if lines:
            near = bool(home and path and path.rsplit("/", 1)[0] == home
                        and _project_name(nid) == _project_name(sym.id))
            sure = near or bool(qpat and any(qpat.search(t) for _, t in lines))
            uses.append((gq.is_test(path, qn), not sure, nid, qn or nm, path, start or 1, lines))
    uses.sort(key=lambda u: (u[0], u[1], u[4] or "", u[5]))
    how = "after `::`, `->` or `.`" if sym.label in _MEMBER_LABELS else "as a whole word"
    return uses, len(rows) >= _USES_SCAN, qual, home, name, how


def _where(nid: str, path: str | None) -> str:
    """`project/path` for a node and its file, as the answers print a place."""
    return "/".join(p for p in (_project_name(nid), path) if p)


def _render_uses(uses: list, budget: int | None, out: list[str]) -> list[str]:
    """Non-test uses with their lines, all of them when the list is short (_USES_ALL), else the first
    _USES_SHOWN and the files of the rest on one line; then the test uses on one line. A list never
    shorter than a grep for the name: every file is named."""
    limit = cx.budget_chars(budget)
    main = [u for u in uses if not u[0]]
    tests = [u for u in uses if u[0]]
    show = len(main) if len(main) <= _USES_ALL else _USES_SHOWN
    shown = 0
    for _t, _u, nid, label, path, start, lines in main[:show]:
        if sum(len(x) + 1 for x in out) > limit:
            break
        out.append(f"  {_where(nid, path)}:{start}  {label}")
        for k, t in lines[:_USES_LINES]:
            out.append(f"      {start + k}: {t.strip()[:160]}")
        shown += 1
    rest = main[shown:]
    if rest:
        out.append(f"  also in ({len(rest)}): " + ", ".join(f"{_where(u[2], u[4])}:{u[5] + u[6][0][0]}" for u in rest[:_USES_FILES])
                   + (f", +{len(rest) - _USES_FILES} more" if len(rest) > _USES_FILES else ""))
    if tests:
        out.append(f"  in tests ({len(tests)}): " + ", ".join(f"{_where(u[2], u[4])}:{u[5] + u[6][0][0]}" for u in tests[:_USES_FILES])
                   + (f", +{len(tests) - _USES_FILES} more" if len(tests) > _USES_FILES else ""))
    return out


def uses_answer(graph, sym: cx.Hit, budget: int | None, *, head: bool = True) -> str | None:
    """Where a type, enum, constant or field is used: the functions whose code mentions it, with the
    lines. Uses of these are not calls, so a callers answer said "no callers" for an enum used in
    hundreds of places. It is a text match on the name, so a same-named symbol elsewhere can show
    up; the answer says so. None when no function mentions it. `head`: open with the symbol's own
    line (and doc line)."""
    found = _uses(graph, sym)
    if not found or not found[0]:
        return None
    uses, scan_capped, qual, home, name, how = found
    sure_n = sum(1 for u in uses if not u[1])
    tests = sum(1 for u in uses if u[0])
    sites = sum(len(u[6]) for u in uses)
    capped = " (at least)" if scan_capped else ""
    out = [cx.center_line(sym)] if head else []
    doc = str(sym.props.get("doc") or "").strip().splitlines()
    if doc and head:
        out.append(f"doc: {doc[0][:160]}")
    if qual:
        sure = f"{sure_n} name {qual!r} with it or sit in its folder (listed first); "
    elif home:
        sure = f"{sure_n} sit in its folder (listed first); "
    else:
        sure = ""
    out.append(f"used{capped} in {sites} line(s) of {len(uses)} function(s) or type(s), {tests} of them tests; "
               f"{sure}the rest match the name {name!r} {how} and may be another symbol of that name:")
    return "\n".join(_render_uses(uses, budget, out))


def endpoints_answer(graph, sym: cx.Hit, budget: int | None, max_depth: int = 8) -> str:
    """Which HTTP endpoints reach `sym` through the call graph, each with the call chain. The graph
    is static: an endpoint whose every path crosses a call that fails as written (cx.runtime_flag)
    is listed as NOT reaching it at runtime, with the failing call."""
    walk = gq.walk_levels(graph, sym.id, "upstream", max_depth, ("CALLS",), limit=600)
    hits = cx.hits_from_walk(graph, walk)
    by_id = {h.id: h for h in hits}
    flagged = cx._mark_broken(hits, sym, walk["edges"], "upstream")
    ok = cx.clean_reach(sym.id, walk["edges"], "upstream") if flagged else None
    depth = {sym.id: 0, **{h.id: h.depth for h in hits}}
    parent: dict[str, str] = {}
    why: dict[tuple[str, str], str] = {(e["from"], e["to"]): e["flag"] for e in walk["edges"] if e.get("flag")}
    # caller -> callee, one hop closer; a clean edge wins over a flagged one so the chain shown is
    # the path that can actually run
    for e in sorted(walk["edges"], key=lambda e: bool(e.get("flag"))):
        if e["from"] in depth and e["to"] in depth and depth[e["to"]] == depth[e["from"]] - 1:
            if ok is not None and e["from"] in ok and e["to"] not in ok:
                continue
            parent.setdefault(e["from"], e["to"])

    def chain(hid: str) -> tuple[str, str | None]:
        names, cur, broken = [], hid, None
        while cur in parent and len(names) < max_depth + 1:
            names.append(by_id[cur].short() if cur in by_id else cur)
            broken = broken or why.get((cur, parent[cur]))
            cur = parent[cur]
        return " -> ".join(names + [sym.short()]), broken

    eps = gq.exposed_endpoints(graph, [sym.id, *by_id])
    head = [f"endpoints reaching {cx.center_line(sym)}", cx.STATIC_NOTE]
    lines, dead = [], 0
    for hid, ep in sorted(eps, key=lambda p: (depth.get(p[0], 0), str(p[1].properties.get("name")))):
        name = ep.properties.get("name") or ep.properties.get("route") or ep.properties.get("id")
        h = by_id.get(hid, sym)
        path, broken = chain(hid)
        line = f"  {name}  {h.location()}  ({depth.get(hid, 0)} hops: {path})"
        if ok is not None and hid not in ok:
            dead += 1
            line += f"  [!] does NOT reach it at runtime: {broken or 'every path crosses a failing call'}"
        lines.append(line)
    if lines:
        head.append(f"{len(lines)} endpoint(s) via callers up to {max_depth} hops"
                    + (f", {dead} only through a call that fails at runtime:" if dead else ":"))
        head.extend(lines)
    else:
        head.append(f"no endpoint reaches it through CALLS within {max_depth} hops "
                    "(calls from nested functions, callbacks or dynamic dispatch aren't edges)")
    called = {e["to"] for e in walk["edges"]}
    roots = [h for h in hits if h.id not in called and not h.test]
    if roots:
        head.append("top-level callers (nothing calls them): "
                    + ", ".join(f"{h.short()} {h.location()}" for h in roots[:8])
                    + (f", +{len(roots) - 8}" if len(roots) > 8 else ""))
    rest, hidden = cx._split_tests(hits, False)
    head.append("all callers: " + cx._count_line("nodes", rest, hidden, max_depth))
    return cx.render(head, rest, budget=budget, edges=None, show_depth=True,
                     narrow='related(id, direction="in", edge_types=["CALLS"], max_depth=3) or budget=<more>')


_PATH_HOPS = 8  # the longest path between two symbols `ask` looks for
# The edges a path may take, tried in turn: calls, then any edge, then any edge in either direction.
_PATH_TRIES = ((True, ["CALLS"]), (True, None), (False, None))


def _find_path(graph, a: cx.Hit, b: cx.Hit) -> tuple[tuple[dict, bool, list[str] | None] | None, bool]:
    """The shortest path from `a` to `b` (at most _PATH_HOPS) over the first of _PATH_TRIES that has
    one, with whether it is directed and the edge types it kept to (None when none has a path), and
    whether a search stopped at its limit before finishing (then no path found does not mean none)."""
    stopped = False
    for directed, types in _PATH_TRIES:
        res = gq.shortest_path(graph, a.id, b.id, _PATH_HOPS, directed, types)
        if res and res["found"]:
            return (res, directed, types), stopped
        stopped = stopped or bool(res and res.get("stopped_at_limit"))
    return None, stopped


def path_answer(graph, a: cx.Hit, b: cx.Hit, budget: int | None,
                edge_types: tuple[str, ...] | None = None) -> str:
    if edge_types:  # an inheritance chain: either type may be the subtype
        res = inheritance_path(graph, a, b, edge_types)
        if res is None:
            shared = _closest_common(graph, a, b, edge_types)
            tail = (f"\nclosest common supertype: {', '.join(f'{h.display()}  {h.location()}' for h in shared)}"
                    if shared else "\nthey share no supertype in the graph")
            return (f"no inheritance chain between {cx.center_line(a)}\n  and {cx.center_line(b)}: neither "
                    f"extends or implements the other, directly or transitively ({'/'.join(edge_types)}, "
                    f"up to {gq.MAX_ALLOWED_DEPTH} hops){tail}")
        kind = "inheritance chain (subtype first)"
    else:
        found, stopped = _find_path(graph, a, b)
        if found is None:
            if stopped:  # not "no path": a search cut short doesn't know the route is absent
                return (f"path from {cx.center_line(a)}\n  to {cx.center_line(b)} not found: no directed "
                        f"path within {_PATH_HOPS} hops, and the undirected search stopped at its limit before "
                        "finishing (a route may still exist; try path_between(..., directed=false) with "
                        "edge_types or fewer hops)")
            return (f"no path from {cx.center_line(a)}\n  to {cx.center_line(b)} within {_PATH_HOPS} hops "
                    "(tried CALLS, any edge, and undirected)")
        res, directed, types = found
        kind = "call path" if types else ("path (any edge)" if directed else "undirected path")
    hits = cx.make_hits(graph, [(n, {}) for n in res["nodes"]])
    lines = [f"{kind}, {res['hops']} hop(s):"]
    for i, h in enumerate(hits):
        lines.append(f"  {h.display()}  {h.location()}")
        if i < len(res["edges"]):
            e = res["edges"][i]
            arrow = "->" if e["from"] == hits[i].id else "<-"
            lines.append(f"    {arrow} {e['type']}")
    return "\n".join(lines)


def inheritance_path(graph, a: cx.Hit, b: cx.Hit, edge_types=_INHERIT) -> dict | None:
    """The shortest EXTENDS/IMPLEMENTS chain between two types, from the subtype up, whichever of
    the two that is; None when neither inherits from the other."""
    for x, y in ((a, b), (b, a)):
        res = gq.shortest_path(graph, x.id, y.id, gq.MAX_ALLOWED_DEPTH, True, list(edge_types))
        if res and res["found"]:
            return res
    return None


# -- type hierarchies ---------------------------------------------------------------------------

_HIER_LIMIT = 2000  # types walked per direction
_MOST_EDGES = 200_000  # EXTENDS/IMPLEMENTS edges read to rank the types with the most subtypes


def _hier_walk(graph, sym: cx.Hit, direction: str, depth: int, edge_types=_INHERIT) -> dict:
    """The subtypes ("upstream": who extends/implements it) or supertypes ("downstream") of `sym`."""
    return gq.walk_levels(graph, sym.id, direction, depth, edge_types, limit=_HIER_LIMIT)


def _hier_part(graph, sym: cx.Hit, direction: str, depth: int, budget: int | None) -> str:
    walk = _hier_walk(graph, sym, direction, depth)
    hits = cx.hits_from_walk(graph, walk)
    up = direction == "upstream"
    noun = "subtypes" if up else "supertypes"
    span = "direct only" if depth == 1 else f"transitive, up to {depth} hops"
    head = [f"{noun} of {cx.center_line(sym)} ({'/'.join(_INHERIT)}, {span})"]
    if not hits:
        head.append(f"no {noun}: " + ("nothing in the graph extends or implements it" if up
                                      else "it extends or implements nothing the graph knows"))
        return "\n".join(head)
    rest, hidden = cx._split_tests(hits, False)
    count = cx._count_line(noun, rest, hidden, depth)
    labels = Counter(h.label for h in rest if not h.external)
    if len(labels) > 1:
        count += " (" + ", ".join(f"{n} {lbl}" for lbl, n in labels.most_common()) + ")"
    if walk["truncated"]:
        count += f"; stopped at {_HIER_LIMIT} types"
    head.append(count)
    return cx.render(head, rest, budget=budget, edges=walk["edges"] if depth > 1 else None,
                     show_depth=True, show_label=True, narrow="budget=<more>")


def hierarchy_answer(graph, sym: cx.Hit, kind: str, budget: int | None,
                     depth: int = gq.MAX_ALLOWED_DEPTH) -> str:
    """The subtypes, supertypes, or both ("hierarchy"), each listed with its hop and edge type."""
    if kind == "subtypes":
        return _hier_part(graph, sym, "upstream", depth, budget)
    if kind == "supertypes":
        return _hier_part(graph, sym, "downstream", depth, budget)
    half = ((budget or cx.DEFAULT_BUDGET) - 50) // 2
    return "\n".join(_hier_part(graph, sym, d, depth, half) for d in ("downstream", "upstream"))


def _ancestry(graph, sym: cx.Hit, edge_types):
    """Every supertype of `sym` with its hop (itself at 0), a pointer one hop back toward `sym` with
    the edge type, the nodes, and the walk's edges (subtype -> supertype)."""
    walk = _hier_walk(graph, sym, "downstream", gq.MAX_ALLOWED_DEPTH, edge_types)
    depth = {sym.id: 0, **{w["node"].properties.get("id"): w["depth"] for w in walk["hits"]}}
    back: dict[str, tuple[str, str]] = {}
    for e in walk["edges"]:
        if e["to"] in depth and e["from"] in depth and depth[e["from"]] == depth[e["to"]] - 1:
            back.setdefault(e["to"], (e["from"], e["type"]))
    nodes = {w["node"].properties.get("id"): w["node"] for w in walk["hits"]}
    return depth, back, nodes, walk["edges"]


def _chain(back: dict, start: cx.Hit, end_id: str, names: dict[str, str]) -> str:
    steps, cur = [], end_id
    while cur in back and len(steps) <= gq.MAX_ALLOWED_DEPTH:
        prev, etype = back[cur]
        steps.append(f"-[{etype}]-> {names.get(cur, cur)}")
        cur = prev
    return " ".join([start.short(), *reversed(steps)])


@dataclass
class _Shared:
    """The supertypes two types `a` and `b` share (see _common)."""

    hits: dict[str, cx.Hit]  # every type on the two supertype walks, by id
    order: list[str]  # the shared supertypes, nearest first
    closest: list[str]  # ... those no other shared supertype inherits from
    hops_a: dict[str, int]  # a supertype -> its hops up from `a`
    back_a: dict[str, tuple[str, str]]  # a supertype -> the type one hop back toward `a`, and the edge type
    hops_b: dict[str, int]
    back_b: dict[str, tuple[str, str]]


def _common(graph, a: cx.Hit, b: cx.Hit, edge_types) -> _Shared:
    da, back_a, nodes_a, edges_a = _ancestry(graph, a, edge_types)
    db, back_b, nodes_b, edges_b = _ancestry(graph, b, edge_types)
    shared = set(da) & set(db)
    # the closest: shared supertypes that no other shared supertype inherits from
    supers: dict[str, set[str]] = {}
    for e in (*edges_a, *edges_b):
        supers.setdefault(e["from"], set()).add(e["to"])
    above: set[str] = set()
    for s in shared:
        stack, seen = list(supers.get(s, ())), set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur in shared:
                above.add(cur)
            stack.extend(supers.get(cur, ()))
    nodes = {**nodes_a, **nodes_b}
    self_hits = {a.id: a, b.id: b}
    # every type on the two walks, so a chain names the types between too
    pairs = [(n, {}) for i, n in nodes.items() if i not in self_hits]
    hits = {h.id: h for h in cx.make_hits(graph, pairs)} | self_hits
    order = sorted(shared, key=lambda i: (hits[i].external, max(da[i], db[i]), da[i] + db[i], hits[i].qualified))
    closest = [i for i in order if i not in above]
    return _Shared(hits, order, closest, da, back_a, db, back_b)


def _closest_common(graph, a: cx.Hit, b: cx.Hit, edge_types=_INHERIT) -> list[cx.Hit]:
    shared = _common(graph, a, b, edge_types)
    return [shared.hits[i] for i in shared.closest[:3]]


def common_answer(graph, a: cx.Hit, b: cx.Hit, budget: int | None) -> str:
    """The closest supertype(s) two types share, with the chain from each, then the others."""
    shared = _common(graph, a, b, _INHERIT)
    hits, closest = shared.hits, shared.closest
    head = [f"common supertypes of {cx.center_line(a)}\n  and {cx.center_line(b)} "
            f"({'/'.join(_INHERIT)}, up to {gq.MAX_ALLOWED_DEPTH} hops)"]
    if not shared.order:
        head.append("none: they share no supertype in the graph")
        return "\n".join(head)
    names = {i: h.short() for i, h in hits.items()}
    head.append(f"closest ({len(closest)}):")
    for i in closest[:5]:
        h = hits[i]
        head.append(f"  {h.display()}  {h.label}  {h.location()}  ({a.short()}: {shared.hops_a[i]} hop(s), "
                    f"{b.short()}: {shared.hops_b[i]} hop(s))")
        head.append(f"    {_chain(shared.back_a, a, i, names)}")
        head.append(f"    {_chain(shared.back_b, b, i, names)}")
    rest = [hits[i] for i in shared.order if i not in closest[:5]]
    for h in rest:
        h.depth = max(shared.hops_a[h.id], shared.hops_b[h.id])
    if rest:
        head.append(f"other common supertypes ({len(rest)}, further up):")
    return cx.render(head, rest, budget=budget, show_depth=True, show_label=True, narrow="budget=<more>")


class _Subtyped(NamedTuple):
    """A type with subtypes, or with supertypes when ranked up (see _most_scores)."""

    id: str
    n_all: int  # its subtypes (supertypes), counted transitively
    n_direct: int  # its direct subtypes (supertypes)
    external: bool  # the type is outside the graph


def _most_scores(graph, labels: frozenset[str] | None, count_classes: bool, *, up: bool = False,
                 count_kinds: frozenset[str] | None = None) -> tuple[list[_Subtyped], bool]:
    """The types with subtypes, most subtypes first (the graph's own before those outside it), and
    whether the edge read stopped at _MOST_EDGES. Tests and types outside the graph are left out of
    the counts; `count_classes` counts only non-interface types (implementing classes). `up` ranks by
    supertypes instead, counting only `count_kinds` when given."""
    rows = graph.ro_query(
        "MATCH (s:Entity)-[r:EXTENDS|IMPLEMENTS]->(t:Entity) RETURN s.id, t.id LIMIT $cap",
        {"cap": _MOST_EDGES + 1}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    truncated = len(rows) > _MOST_EDGES
    rows = rows[:_MOST_EDGES]
    children: dict[str, set[str]] = {}  # a type -> the types one hop away that it counts
    for s, t in rows:
        if s and t and s != t:
            ranked, other = (s, t) if up else (t, s)
            children.setdefault(ranked, set()).add(other)
    ids = list({i for pair in rows for i in pair if i})
    meta = {}
    if ids:
        found = graph.ro_query(
            "UNWIND $ids AS i MATCH (n:Entity {id: i}) RETURN i, labels(n), "
            "coalesce(n.file_path, n.path, n.file, n.source_file), n.qualified_name, n.resolved",
            {"ids": ids}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
        # a nested type (a Java class) carries no file: take its container's, as compact does
        paths = gq.file_paths(graph, [r[0] for r in found if not r[2] and not gq.is_external({"id": r[0]})])
        for i, lbls, path, qn, resolved in found:
            meta[i] = (first_semantic_label(lbls) or "", gq.is_test(path or paths.get(i), qn),
                       gq.is_external({"id": i, "resolved": resolved}))

    def counted(i: str) -> bool:
        lbl, test, ext = meta.get(i, ("", False, False))
        if up:
            return not test and not ext and (count_kinds is None or lbl in count_kinds)
        return not test and not ext and (not count_classes or lbl not in _ABSTRACT_LABELS)

    scores = []
    for t, kids in children.items():
        lbl, test, ext = meta.get(t, ("", False, False))
        if test or (labels and lbl not in labels):
            continue
        seen, stack = set(), list(kids)
        while stack:
            cur = stack.pop()
            if cur in seen or cur == t:
                continue
            seen.add(cur)
            stack.extend(children.get(cur, ()))
        n_all = sum(1 for i in seen if counted(i))
        n_direct = sum(1 for i in kids if counted(i))
        if n_all:
            scores.append(_Subtyped(t, n_all, n_direct, ext))
    scores.sort(key=lambda s: (s.external, -s.n_all, -s.n_direct, s.id))
    return scores, truncated


def _plan_scores(graph, plan: Plan) -> tuple[list[_Subtyped], bool]:
    """The ranking a "most" plan asks for, computed once per plan: explore's list and its source pieces
    share it, and each computation reads every inheritance edge."""
    if plan.scores is None:
        plan.scores = _most_scores(graph, plan.labels, plan.count_classes, up=plan.up, count_kinds=plan.count_kinds)
    return plan.scores


def most_types(graph, plan: Plan) -> list[tuple[str, int, int]]:
    """The graph's own types with subtypes (supertypes when `plan.up`), most first, as (id, in all, direct)."""
    return [(s.id, s.n_all, s.n_direct) for s in _plan_scores(graph, plan)[0] if not s.external]


def most_answer(graph, plan: Plan, budget: int | None, top: int = 10) -> str:
    """The types with the most subtypes (supertypes when `plan.up`), counted transitively (direct in brackets)."""
    scores, truncated = _plan_scores(graph, plan)
    labels, count_classes, up, count_kinds = plan.labels, plan.count_classes, plan.up, plan.count_kinds
    what, one = (("interfaces", "interface") if labels and labels <= _ABSTRACT_LABELS
                 else ("classes", "class") if labels == frozenset({"Class"}) else ("types", "type"))
    if up:
        noun = ("interfaces" if count_kinds == _ABSTRACT_LABELS else "superclasses" if count_kinds
                else "supertypes")
    else:
        noun = "implementing classes" if count_classes else "subtypes"
    head = [f"{what} with the most {noun} ({'/'.join(_INHERIT)}, counted transitively; tests and types "
            "outside the graph not counted)" + (f"; stopped at {_MOST_EDGES:,} edges" if truncated else "")]
    project = [s for s in scores if not s.external]
    if not project:
        head.append(f"none: no {one} in the graph has {noun}")
        return "\n".join(head)
    shown = project[:top]
    by_direct = sorted(project, key=lambda s: (-s.n_direct, s.id))[:3]
    hits = {h.id: h for h in cx.hits_by_id(graph, [s.id for s in (*shown, *by_direct)])}
    for rank, s in enumerate(shown, 1):
        h = hits.get(s.id)
        name = f"{h.display(full=True)}  {h.label}  {h.location()}" if h else s.id
        head.append(f"  {rank}. {name}: {s.n_all} in all ({s.n_direct} direct)")
    if by_direct[0].id != shown[0].id:
        head.append("most direct: " + ", ".join(
            f"{hits[s.id].short() if s.id in hits else s.id} ({s.n_direct})" for s in by_direct))
    ext = [s for s in scores if s.external][:3]
    if ext:
        head.append("outside the graph: " + ", ".join(f"{s.id.rsplit('/', 1)[-1]} ({s.n_all})" for s in ext))
    return _fit_lines(head, budget)


def _fit_lines(lines: list[str], budget: int | None) -> str:
    """The lines joined, cut at a whole line to fit `budget`, with a closing line saying how many were
    left out."""
    limit = cx.budget_chars(budget)
    if sum(len(line) + 1 for line in lines) - 1 <= limit:
        return "\n".join(lines)
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > limit - cx._TAIL_RESERVE:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join([*kept, f"+{len(lines) - len(kept)} more line(s) -- budget=<more>"])


def _endpoint_by_route(graph, method: str, route: str) -> str | None:
    rows = graph.ro_query(
        "MATCH (e:APIEndpoint) WHERE toUpper(e.http_method) = $m AND (e.route = $r OR e.name = $n) "
        "RETURN e.id LIMIT 1",
        {"m": method, "r": route, "n": f"{method} {route}"},
        timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return rows[0][0] if rows else None


_PROJECT = re.compile(r"^[A-Za-z0-9+.-]+://[^/]+")


def _project_name(node_id: str) -> str:
    """The project part of a node id: `app` for `python://app/...`; empty for an id with no scheme."""
    m = _PROJECT.match(node_id or "")
    return m.group(0).split("://", 1)[1] if m else ""


_WHERE_LIST = 8  # functions listed
_WHERE_SHOWN = 3  # of those, how many show the lines that mention the words
_WHERE_LINES = 3  # lines shown per function


def _word_forms(word: str) -> list[str]:
    """The word and its bare forms (`inputs` -> `input`, `parsed` -> `parse`), so the code's
    `getInputList` or `parse(` matches the question's `inputs` or `parsed`."""
    forms = {word}
    for end, keep in (("ing", ""), ("ed", ""), ("ed", "e"), ("es", ""), ("s", "")):
        if word.endswith(end) and len(word) - len(end) + len(keep) >= 4:
            forms.add(word[: -len(end)] + keep)
    return sorted(forms)


def where_answer(graph, q: str, budget: int | None) -> str | None:
    """A where/how question that names no symbol: the functions whose code mentions the most of its
    words, with the lines that mention them, then the callers and callees of the best one. None
    when no function mentions any word."""
    _, weak, _ = _candidate_groups(q)
    words = list(dict.fromkeys(w.lower() for w in weak if w.lower() not in _FILLER))
    if not words:
        return None
    groups = [_word_forms(w) for w in words]
    rows = graph.ro_query(
        "MATCH (n) WHERE (n:Function OR n:Method) AND n.source IS NOT NULL "
        "WITH n, toLower(n.name) AS nm, toLower(n.source) AS src "
        "WITH n, [i IN range(0, size($g) - 1) WHERE any(v IN $g[i] WHERE src CONTAINS v)] AS hit, "
        "size([f IN $g WHERE any(v IN f WHERE nm CONTAINS v)]) AS in_name "
        "WHERE size(hit) > 0 "
        "RETURN n.id, n.name, n.qualified_name, n.signature, n.file_path, n.line_start, hit, in_name "
        "ORDER BY size(hit) DESC, in_name DESC, size(n.source) ASC LIMIT 60",
        {"g": groups},
        timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    if not rows:
        return None
    rows = [r for r in rows if not gq.is_test(r[4], r[2])] or rows
    best = rows[0][6]
    rows = [r for r in rows if len(r[6]) >= max(1, len(best) // 2)][:_WHERE_LIST]

    out = [f"no function is named in the question, so these are the functions whose code mentions the "
           f"most of its words ({', '.join(words)}):"]
    sources = {}
    shown = [r[0] for r in rows[:_WHERE_SHOWN]]
    for nid, src in graph.ro_query("MATCH (n) WHERE n.id IN $ids RETURN n.id, n.source", {"ids": shown},
                                   timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set:
        sources[nid] = src or ""
    for nid, name, qn, sig, path, line, hit, _ in rows:
        where = "/".join(p for p in (_project_name(nid), path) if p)
        label = cx._with_signature(qn or name, {"name": name, "signature": sig})
        out.append(f"  {where}:{line}  {label}  [{len(hit)}/{len(words)}: {', '.join(words[i] for i in hit)}]")
        # the body lines (not the declaration, shown above) that mention the most words
        scored = [(sum(any(v in t.lower() for v in groups[i]) for i in hit), k, t)
                  for k, t in enumerate(sources.get(nid, "").splitlines()) if k > 0]
        picked = sorted(sorted((x for x in scored if x[0]), key=lambda x: -x[0])[:_WHERE_LINES],
                        key=lambda x: x[1])
        for _, k, t in picked:
            out.append(f"      {(line or 1) + k}: {t.strip()[:160]}")
    text = "\n".join(out)
    try:
        top, _ = cx.resolve(graph, rows[0][0])
    except cx.SymbolNotFound:
        top = None
    if top is not None:
        rest = max((budget or cx.DEFAULT_BUDGET) - len(text) // cx.CHARS_PER_TOKEN, cx.MIN_BUDGET)
        text += "\n\nthe first one, its callers and callees:\n" + neighbourhood(graph, top, rest)
    return text


_FOLLOW_SCAN = 80     # bodies read: the answered symbols, their direct callers and callees, code naming them
_FOLLOW_SHOWN = 5     # functions listed
_FOLLOW_LINES = 3     # matching lines per function; the best one also gets the line after it
_FOLLOW_CALLS = 2     # calls per function whose callee's name holds a question word
_FOLLOW_CHARS = 2000  # the whole block, at most
_FOLLOW_HEAD = "the question's other words"
# Words that say what kind of symbol is meant, or nothing about the code at all.
_KIND_WORDS = frozenset("""
constructor constructors definition definitions declared declaration declarations implementation
implementations defined trait traits struct structs interface interfaces enum enums
they them their theirs some such only also very more most less much many other others both either
same into onto upon via per each else ever lot lots kind kinds like need needs want wants make makes
made making get gets got set sets being been have has had having
""".split())

# The calls that build an object: their owner's methods are the object's code.
_CONSTRUCTORS = ["__init__", "__new__", "constructor", "__construct", "new", "New", "init"]
_FILE_OF = ("OPTIONAL MATCH (f:File)-[:DEFINES]->(n) OPTIONAL MATCH (o)-[:HAS_METHOD]->(n) "
            "OPTIONAL MATCH (g:File)-[:DEFINES]->(o) OPTIONAL MATCH (n)-[:DEFINED_IN]->(i:File) "
            "WITH n, collect(coalesce(n.file_path, f.path, g.path, i.path))[0] AS fp ")


def _name_tokens(name: str) -> set[str]:
    """The lower-case words of a code name: `adopt_orphan_extensions` -> adopt, orphan, extensions."""
    return {p.lower() for p in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", name) if p}


def _follow_terms(q: str, answered: list, names: list[str]) -> tuple[list[str], list[str]]:
    """The question's words that are not the answered names: (plain words, code names written out).
    A word that names a project or a folder of an answered symbol says where it is, not what it does.
    A capitalised word is a plain word here; a code-shaped name (snake_case, dotted, camelCase) that
    is not an answered symbol is searched as written."""
    strong, weak, _ = _candidate_groups(q)
    own = {str(h.props.get("name") or "") for h in answered} | set(names)
    places = set()
    for h in answered:
        places |= _name_tokens(_project_name(h.id))
        places |= {t for seg in re.split(r"[/\\]", h.path or "")[:-1] for t in _name_tokens(seg)}
    words, literals = [], []
    for c in strong:
        if "://" in c or c in own or any(c in n.split(".") or n in c.split(".") for n in own if n):
            continue
        if _tier(c, q) == 3:
            if len(c) >= 4:
                literals.append(c)
        else:
            weak.append(c)
    for w in dict.fromkeys(x.lower() for x in weak):
        if len(w) < 4 or w in _FILLER or w in _KIND_WORDS or w in _GRAMMAR or w in _DOMAIN or w in places:
            continue
        if any(_places(w, h) for h in answered):
            continue
        words.append(w)
    return words, literals


def _neighbour_ids(graph, answered: list) -> list[str]:
    """The answered symbols, then for each of them in turn: its direct callers and callees, a type's
    methods, the methods of an object a constructor call builds, and the functions whose code names it.
    At most _FOLLOW_SCAN ids, taken from each answered symbol in turn so one busy symbol does not crowd
    out the others."""
    per: list[list[str]] = []
    for h in answered:
        ids: list[str] = []
        queries = (
            "MATCH (s:Entity {id: $id})-[:CALLS]-(n) RETURN DISTINCT n.id LIMIT 15",
            "MATCH (s:Entity {id: $id})-[:HAS_METHOD]->(n) RETURN DISTINCT n.id LIMIT 15",
            "MATCH (s:Entity {id: $id})-[:CALLS]->(c)<-[:HAS_METHOD]-(o)-[:HAS_METHOD]->(n) "
            "WHERE c.name IN $ctor RETURN DISTINCT n.id LIMIT 10",
            "MATCH (s:Entity {id: $id})-[:CALLS]->(c)-[:HAS_METHOD]->(n) "
            "WHERE NOT (c:Function OR c:Method) RETURN DISTINCT n.id LIMIT 10",
        )
        for cy in queries:
            ids += [r[0] for r in graph.ro_query(cy, {"id": h.id, "ctor": _CONSTRUCTORS},
                                                 timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set]
        name = str(h.props.get("name") or "")
        if len(name) >= 4:
            ids += [r[0] for r in graph.ro_query(
                "MATCH (n) WHERE (n:Function OR n:Method) AND n.source CONTAINS $w RETURN n.id LIMIT 15",
                {"w": name}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set]
        per.append(list(dict.fromkeys(ids)))
    order = [h.id for h in answered]
    for k in range(max((len(p) for p in per), default=0)):
        order += [p[k] for p in per if k < len(p)]
    return list(dict.fromkeys(order))[:_FOLLOW_SCAN]


def follow_words(graph, q: str, answered: list, names: list[str]) -> str | None:
    """The question's other words, followed one hop: a "how/where is X done" question names X, but the
    answer is the code next to it ("how does sync_to_async handle contextvars": the lines of the class
    it returns that handle contextvars). The words that are not the answered names are searched in
    the code of the answered symbols, their direct callers and callees, the methods of a type (or of
    the object a constructor call builds), and the functions that name them. The functions with the
    most of those words are listed with their matching lines (the best one with the line after it),
    and the calls they make to a function whose name holds one of the words. None when no word is
    left or matches."""
    words, literals = _follow_terms(q, answered, names)
    if not words and not literals:
        return None
    groups = [_word_forms(w) for w in words] + [[lit] for lit in literals]
    n_words = len(words)
    ids = _neighbour_ids(graph, answered)
    rows = graph.ro_query(
        "MATCH (n:Entity) WHERE n.id IN $ids AND n.source IS NOT NULL " + _FILE_OF +
        "RETURN n.id, coalesce(n.qualified_name, n.name), fp, n.line_start, n.source, n.name",
        {"ids": ids}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    # The answered names are taken out of each line first: `adopt_orphan_extensions` in a line says
    # nothing about the question's word "orphan"; `orphan_type_extensions` does.
    own = sorted({str(h.props.get("name") or "") for h in answered if len(str(h.props.get("name") or "")) >= 3},
                 key=len, reverse=True)
    # whole names only: answering `run` leaves "truncate" whole
    strip = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in own) + r")(?!\w)", re.I) if own else None
    rank = {nid: k for k, nid in enumerate(ids)}
    found_rows = []
    for nid, label, path, start, src, name in rows:
        lines = str(src or "").splitlines()
        hits = []
        for k, t in enumerate(lines):
            text = strip.sub(" ", t) if strip else t
            low = text.lower()
            got = {i for i in range(n_words) if any(v in low for v in groups[i])}
            got |= {i for i in range(n_words, len(groups)) if groups[i][0] in text}
            if got:
                hits.append((k, got))
        if hits:
            found_rows.append((nid, label, path, start or 1, lines, hits, str(name or "").lower()))
    if not found_rows:
        return None
    # A word found in few of these bodies says more than one found in all of them (`type` in Rust):
    # each word weighs 1 / the number of bodies holding it; a code name written out weighs double.
    df = [0] * len(groups)
    for row in found_rows:
        for i in set().union(*(g for _, g in row[5])):
            df[i] += 1
    weight = [(2.0 if i >= n_words else 1.0) / max(1, df[i]) for i in range(len(groups))]
    scored = []
    for nid, label, path, start, lines, hits, name in found_rows:
        matched = set().union(*(g for _, g in hits))
        score = sum(weight[i] for i in matched)
        test = gq.is_test(path, label)
        in_name = sum(1 for i in range(n_words) if any(v in name for v in groups[i]))
        scored.append((score, in_name, test, rank.get(nid, 99),
                       nid, label, path, start, lines, hits, len(matched)))
    scored = [s for s in scored if not s[2]] or scored  # tests only when nothing else matches
    scored.sort(key=lambda s: (-s[0], -s[1], s[2], s[3]))
    best = scored[0][0]
    scored = [s for s in scored if s[0] >= best / 3][:_FOLLOW_SHOWN]
    terms = words + literals
    out = [f"{_FOLLOW_HEAD} ({', '.join(terms)}) in the code of these symbols, their direct "
           f"callers and callees:"]
    calls = _named_calls(graph, [s[4] for s in scored], groups[:n_words], {s[4] for s in scored})
    for _s, _n, _t, _r, nid, label, path, start, lines, hits, n in scored:
        block = [f"  {_where(nid, path)}:{start}  {label}  [{n}/{len(terms)}]"]
        body = [h for h in hits if h[0] > 0] or hits  # the declaration line only when nothing else matches
        top = sorted(sorted(body, key=lambda h: -sum(weight[i] for i in h[1]))[:_FOLLOW_LINES],
                     key=lambda h: h[0])
        lead = max(top, key=lambda h: sum(weight[i] for i in h[1]))[0]
        last = -1
        for k, _g in top:
            for j in ((k, k + 1) if k == lead else (k,)):
                if last < j < len(lines) and lines[j].strip():
                    block.append(f"      {start + j}: {lines[j].strip()[:140]}")
                    last = j
        for cname, cpath, cline, cid in calls.get(nid, [])[:_FOLLOW_CALLS]:
            block.append(f"      calls {cname}  {_where(cid, cpath)}" + (f":{cline}" if cline else ""))
        if sum(len(x) + 1 for x in out + block) > _FOLLOW_CHARS:
            break
        out.extend(block)
    return "\n".join(out) if len(out) > 1 else None


def _named_calls(graph, ids: list[str], groups: list[list[str]], skip: set[str]) -> dict[str, list]:
    """caller id -> [(callee name, file, line, id)] for calls whose callee's name holds a question word."""
    if not groups or not ids:
        return {}
    rows = graph.ro_query(
        "UNWIND $ids AS i MATCH (s:Entity {id: i})-[:CALLS]->(n) WITH s, n " + _FILE_OF.replace("WITH n,", "WITH s, n,") +
        "RETURN s.id, n.id, n.name, fp, n.line_start", {"ids": ids}, timeout=gq.DEFAULT_QUERY_TIMEOUT_MS).result_set
    out: dict[str, list] = {}
    for sid, nid, name, path, line in rows:
        low = str(name or "").lower()
        if nid in skip or gq.is_external({"id": nid}) or not any(any(v in low for v in f) for f in groups):
            continue
        out.setdefault(sid, []).append((name, path, line, nid))
    return out


def _no_symbol_answer(graph, q: str, cands: list[str], budget: int | None) -> str:
    """No candidate resolved: the functions whose code mentions the question's words, else `_no_symbol`'s
    answer (the names that contain its longest words, or a note). `ask` puts its text search, when it
    has one, in place of `_no_symbol`'s answer."""
    return where_answer(graph, q, budget) or _no_symbol(graph, q, cands, budget)


def _no_symbol(graph, q: str, cands: list[str], budget: int | None) -> str:
    words = sorted((c for c in cands if len(c) >= 4), key=len, reverse=True)
    for w in words[:3]:
        text = cx.locate(graph, w.split(".")[-1], limit=10, budget=min(budget or 800, 800))
        if not text.startswith("0 symbol"):
            return f"no symbol in {q!r} matched exactly; names containing {w!r}:\n{text}"
    return (f"no symbol in {q!r} matched the graph. Name a function/class/endpoint "
            "(e.g. ask('who calls parse_config')), or use search_code for meaning-based search.")
