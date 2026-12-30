"""`ask`: one call for a structural question in plain words.

The agent passes the question as it would phrase it ("who calls sanitize_cypher_label",
"which endpoints reach run_completion", "what breaks if GraphRAG.completion changes", or just a
symbol name). We pick the traversal from the wording, resolve the symbol(s) in it against the
graph, and answer in the compact, budgeted format of core/compact.py -- so the usual
`auryn_status` -> `locate` -> copy an id -> `who_calls` sequence becomes a single call.

Intent detection is deliberately simple keyword matching; when it can't tell, a bare symbol gets
its budgeted neighbourhood (callers + callees), which answers most "what is X" questions anyway.
A question that names several symbols gets an answer for each (see _subjects and answer_each).
"""

from __future__ import annotations

import itertools
import re

from auryn.core import compact as cx
from auryn.core import graph_queries as gq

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
_TOKEN = re.compile(r"[A-Za-z_][\w.:/]*\w|[A-Za-z_]")

_PATH = re.compile(r"\bpath\b|\bchain\b|->|\bbetween\b|\bfrom\b.+\bto\b|\bhow (does|do|can)\b.+\b(reach|get to|call)\b"
                   r"|\bdoes\b.+\b(reach|call|lead to)\b")
_EP_WORDS = r"(endpoints?|routes?|entry[ -]?points?|handlers?|apis?|urls?|requests?)"
_ENDPOINTS = re.compile(
    rf"\b{_EP_WORDS}\b[\w\s]*\b(reach|reaches|call|calls|hit|hits|use|uses|lead|leads|trigger|triggers"
    rf"|invoke|invokes|end up|get to|touch|touches|run|runs)\b|\b(which|what|list|all)\s+{_EP_WORDS}\b")
_TRACE = re.compile(r"\b(trace|walk[- ]?through|end[- ]to[- ]end|what happens|step by step|flow)\b")
_CALLEES = re.compile(r"\bwhat (does|do|is)\b.+\b(call|calls|use|uses|invoke|invokes|depend on|called by)\b"
                      r"|\bcallees\b|\bcalled (by|from) inside\b|\bdepends? on what\b")
_CALLERS = re.compile(r"\b(who|what|which)\b[\w\s]*\b(calls?|uses?|invokes?|references?)\b|\bcallers?\b"
                      r"|\bwhere\b.+\b(called|used|invoked|referenced)\b|\busages?\b|\buses of\b|\bcalled from\b")
_IMPACT = re.compile(r"\b(impact|blast radius|breaks?|breaking|affect(s|ed)?|ripple|depends? on|dependents"
                     r"|safe to (change|modify|remove|delete)|if\b.+\b(changes?|changed|modified|removed))\b")
_DEEP = re.compile(r"\b(transitive(ly)?|indirect(ly)?|recursive(ly)?|all the way|whole chain|full chain)\b")


def _candidates(query: str) -> list[str]:
    """Symbol-like strings in the question, most likely first: `backticked`, then identifiers
    that look like code (snake_case, dotted, CamelCase), then other words, then words that
    usually describe the question but may also be a name (`route`, `trace`)."""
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
        if re.search(r"[_.:]|[a-z][A-Z]", tok) or (
            tok[0].isupper() and m.start() > 0 and low not in _GRAMMAR and low not in _DOMAIN
        ):
            strong.append(tok)
        elif low in _GRAMMAR:
            continue
        elif low in _DOMAIN:
            last.append(tok)
        elif len(tok) >= 3:
            weak.append(tok)
    return list(dict.fromkeys(out + strong + weak + last))


# Words that exclude a place or offer several ("excluding nova", "not in nova", "oslo.utils or
# nova"): a place named right after one of them, past only place/article words, must not narrow
# an ambiguous subject to one symbol.
_EXCLUDING = (r"not|no|excluding|exclude|except|outside|besides|without|ignoring|ignore|skip|skipping|apart from"
              r"|other than|instead of|rather than|nor")
_BEFORE_NAME = r"(?:\W+(?:in|under|inside|within|from|of|the|a|an|any|anything))*\W*$"
_NO_NARROWING = re.compile(rf"\b(?:{_EXCLUDING}|and|or|vs|versus){_BEFORE_NAME}", re.I)
_EXCLUDED = re.compile(rf"\b(?:{_EXCLUDING}){_BEFORE_NAME}", re.I)
_KINDS = (r"(?:\W+(?:in|under|inside|within|from|of|the|a|an|any|anything|both|either"
          r"|(?:file|module|package|class|type|struct|interface|function|method)(?:e?s)?)\b)*\W*")
# Before a name that is left out or a place, not asked about: "excluding the class Store", "in nova". Not "nor",
# as "neither A nor B" asks about both, and not a word inside a name (`a.md#what-not-to-put-in`).
_OUT = rf"(?<![-#/.])\b(?!nor\b)(?:{_EXCLUDING})\b{_KINDS}"
_IN = rf"(?<![-#/.])\b(?:in|under|inside|within|from)\b{_KINDS}"
_MORE = rf"\W*(?:,|\b(?:and|or|nor)\b){_KINDS}"  # to the next name of a list
# Arguments, cut off or not, and a return type: `load_env(cfg: Config): Store` asks about load_env only.
_SIGNATURE = re.compile(r"(?<=\w)\((?:[^()]|\([^()]*\))*(?:\)|$)(?::\s*(?:readonly\s+)?\S+)?")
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
    not) or inside parentheses -- at any mention, or with `every`, at all of them."""
    query = _without_ids(query)
    spans = [(m.start(), m.end()) for m in re.finditer(r"\([^)]*\)", query)]
    hits = list(re.finditer(r"(?<![\w.])" + re.escape(word) + _WORD_END, query))

    def placed(m) -> bool:
        return bool(re.search(_PLACE_CUE + _OPEN_QUOTE + r"$", query[: m.start()], re.I)
                    or any(a < m.start() < b for a, b in spans))

    return bool(hits) and (all if every else any)(placed(m) for m in hits)


# Containers: named in passing they say where a symbol lives, they are not its subject. None of
# them has CALLS edges: C# `Solution` holds Projects, Oracle `Schema` holds procedures and tables,
# an Oracle `Database` holds Schemas, and a type holds its methods (calls go to the methods; an
# instantiation goes to the constructor).
_MODULE_LABELS = frozenset({"Solution", "Project", "Module", "Package", "File", "Namespace", "Crate",
                            "Schema", "Database"})
_CONTAINER_LABELS = _MODULE_LABELS | {"Class", "Interface", "Struct", "Trait", "Enum", "Record", "Protocol", "Object",
                                      "Union"}


def _is_code(c: str, query: str) -> bool:
    """A candidate that is unmistakably a code name: an id, `backticked`, dotted, snake_case, CamelCase."""
    return "://" in c or f"`{c}`" in query or bool(re.search(r"[_.:]|[a-z][A-Z]", c))


def _is_strong(c: str, query: str) -> bool:
    """A code name, or a capitalised word."""
    return _is_code(c, query) or (c[:1].isupper() and c.lower() not in _GRAMMAR and c.lower() not in _DOMAIN)


def _negated(q: str, query: str, words: re.Pattern = _NO_NARROWING) -> bool:
    """True when `q` comes right after an excluding or alternative word (within three words); with
    `_EXCLUDED`, only an excluding one."""
    query = _without_ids(query)
    for m in re.finditer(r"(?<![\w.])" + re.escape(q) + r"(?![\w.])", query):
        before = " ".join(re.findall(r"[\w']+", query[: m.start()])[-3:])
        if words.search(before):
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


def _lookup(graph, c: str, cache: dict) -> tuple[list[cx.Hit], int]:
    """The symbols that `c` names and how many rows the lookup returned; looked up once per question."""
    if c not in cache:
        try:
            cache[c] = cx.resolve_hits(graph, c)
        except cx.SymbolNotFound:
            cache[c] = [], 0
    return cache[c]


def _match(graph, c: str, cands: list[str], query: str, cache: dict) -> tuple[cx.Hit | None, list[cx.Hit], int]:
    """The one symbol that `c` names or None, then as _lookup, the symbols narrowed by the question's places."""
    pool, total = _lookup(graph, c, cache)
    # A lookup that filled its row cap may have left a same-named symbol out: then neither
    # one match for the place, nor the one callable among the rows returned, is the only one.
    capped = gq.lookup_truncated(total)
    if len(pool) > 1 and not capped:  # "in oslo.utils", "(oslo.utils fileutils)" may pick one
        pool = _narrow(pool, c, cands, query) or pool
    return (pool[0] if len(pool) == 1 and not capped else None), pool, total


def _resolve_first(graph, cands: list[str], n: int = 1, *, query: str, cache: dict):
    """The first `n` candidates that resolve to exactly one symbol, as (hit, the text that named
    it), plus the first ambiguity seen. Other names in the question may narrow an ambiguous
    candidate. A container (Project/Module/Namespace/Crate/...) that resolves uniquely is passed over
    when it is really a hint about a callable the question names (and doesn't exclude): in a
    one-subject question when the question writes it as a place ("in X", "(X)") or it places a
    callable written as code; in a path question only when it is written as a place and places
    the callable, since it may be an end."""

    def is_hint(container: str) -> bool:
        for o in cands:
            if o == container or _negated(o, query):
                continue
            callables = [h for h in _lookup(graph, o, cache)[0] if h.label in gq.CALLABLE_LABELS]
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
    later: list[str] = []
    for c in itertools.chain(cands, later):
        if c in later and ambiguous:
            break  # the code the question names is several symbols: say so, don't answer about a heading
        pool, _ = _lookup(graph, c, cache)
        if not pool:
            continue
        # A word that only names a heading ("## Installation") waits until the names of code had their turn,
        # and a name the question excludes waits behind it. A section's id or full name (`a.md#install`),
        # written out, is no such word.
        docs = all(h.label in gq.DOC_LABELS for h in pool)
        written_out = "://" in c or (docs and any(h.props.get("qualified_name") == c for h in pool))
        if c not in later and not written_out and (docs or (later and _negated(c, query, _EXCLUDED))):
            later.append(c)
            continue
        hit, pool, total = _match(graph, c, cands, query, cache)
        if hit is not None and hit.label in _CONTAINER_LABELS and is_hint(c):
            continue
        if hit is not None:
            if all(h.id != hit.id for h, _ in found):
                found.append((hit, c))
            if len(found) >= n:
                break
        elif ambiguous is None:
            ambiguous = cx.ambiguous_text(c, pool, total=total)
    return found, ambiguous


def _subjects(graph, cands: list[str], query: str, cache: dict) -> list[tuple[str, cx.Hit | None, list[cx.Hit], int]]:
    """The symbols a question asks about, in its order, as (name, *_match), or [] when it doesn't clearly
    name two. A code name is clear, and so is a capitalised word that is the exact name of one symbol; such
    a word with several matches ("the Git context") comes last. Names that say where to look are left out: a
    module, package or document, a word that is only a heading, a name after "in", "from" or "excluding", a
    type beside a function it holds, and an outer function in brackets, "inner (outer)"."""
    named = {}
    for c in [c for c in cands if _is_strong(c, query)][:20]:  # a pasted traceback holds dozens
        hit, pool, total = _match(graph, c, cands, query, cache)
        exact = any(h.props.get("name") == c and h.label not in ("Field", "Property") for h in pool)
        # a section only counts when written out (`a.md#install`), as in _resolve_first
        if (exact or _is_code(c, query)) and any(c in (h.id, h.qualified) if h.label == "Section" else
                                                 h.label not in (*_MODULE_LABELS, "Document") for h in pool):
            named[c] = hit, pool, total
    functions = "\n".join(h.qualified for _, pool, _ in named.values() for h in pool if h.label in gq.CALLABLE_LABELS)
    # "in" or "excluding" counts for the whole list after it: "in load_env, save_env or main_loop".
    names = "|".join(map(re.escape, named))
    aside = re.compile(rf"{_OUT}(?:[^\s,]*\w{_MORE})*+$|{_IN}(?:(?:{names}){_MORE}|\w+\s+n?or\b{_KINDS})*+$", re.I)
    text = _SIGNATURE.sub(lambda m: " " * len(m[0]), _without_ids(query))
    rows, seen = [], set()
    # `Store.save` and `save` may be one symbol: the name with the fewest matches stands for it.
    for c, (hit, pool, total) in sorted(named.items(), key=lambda item: len(item[1][1])):
        name = re.compile(rf"(?<!\w)(?<!\w\.){re.escape(c.removesuffix('()'))}{_WORD_END}")
        mentions = [m.start() for m in name.finditer(query if "://" in c else text)]
        asked = next((i for i in mentions if not aside.search(query[:i])), None)
        place = c if pool[0].label in _CONTAINER_LABELS else f"({c})" in query and pool[0].props.get("qualified_name")
        holds = place and re.search(rf"(?:^|[\s.:#\\]){re.escape(place)}[.:#\\]", functions)
        if asked is None or holds or seen & {c, *(h.id for h in pool)}:
            continue
        seen |= {h.id for h in pool} | {h.props.get("name") for h in pool if h.label != "Section"}
        rows.append((hit is None and not _is_code(c, query), asked, c, hit, pool, total))
    rows.sort(key=lambda row: row[:2])
    return [row[2:] for row in rows] if sum(not row[0] for row in rows) > 1 else []


def ask(graph, query: str, budget: int | None = None) -> str:
    q = (query or "").strip()
    if not q:
        raise ValueError("ask needs a question or a symbol name")
    low = q.lower()

    route = _ROUTE.search(q)
    if route:
        ep = _endpoint_by_route(graph, route.group(1).upper(), route.group(2))
        if ep is not None:
            return cx.trace(graph, ep, budget=budget)

    cands, cache = _candidates(q), {}
    if _PATH.search(low):
        found, _ = _resolve_first(graph, cands, 2, query=q, cache=cache)
        if len(found) == 2:  # "from A to B": order by where each name appears in the question
            found.sort(key=lambda pair: low.find(pair[1].lower()))
            return path_answer(graph, found[0][0], found[1][0], budget)
    elif names := _subjects(graph, cands, q, cache):
        return answer_each(graph, names, low, budget)

    found, ambiguous = _resolve_first(graph, cands, 1, query=q, cache=cache)
    if not found:
        if ambiguous:
            return ambiguous
        return _no_symbol(graph, q, cands, budget)
    sym, named = found[0]
    return _answer(graph, sym, [named], low, budget)


def _answer(graph, sym: cx.Hit, names: list[str], low: str, budget: int | None) -> str:
    """The answer about one symbol, for a question (`low`: in lower case) that names `names`."""
    # Read the intent from the question minus the symbols, so `who calls route` isn't taken as an
    # endpoint question and `trace_request` isn't a trace.
    for named in names:
        low = re.sub(rf"(?<![\w.]){re.escape(named.lower())}(?![\w])", " ", low)
    deep = bool(_DEEP.search(low))

    if _ENDPOINTS.search(low) and not _TRACE.search(low):
        return endpoints_answer(graph, sym, budget)
    if _TRACE.search(low):
        return cx.trace(graph, sym.id, budget=budget)
    if _CALLEES.search(low):
        return cx.calls(graph, sym.id, "callees", 3 if deep else 1, budget=budget)
    if _CALLERS.search(low):
        return cx.calls(graph, sym.id, "callers", 3 if deep else 1, budget=budget)
    if _IMPACT.search(low):
        direction = "downstream" if "downstream" in low else "upstream"
        return cx.impact(graph, sym.id, direction, budget=budget)
    return neighbourhood(graph, sym, budget)


# -- answers ------------------------------------------------------------------------------------


MAX_NAMES = 3
"""The symbols of one question that get an answer; each further one gets a line saying where it is."""


def answer_each(graph, names: list[tuple], low: str, budget: int | None) -> str:
    """An answer for each symbol a question names (`names`: from _subjects), with an equal share of the
    budget: the first MAX_NAMES, fewer when a share would be too small for neighbourhood()'s head and two
    lists. The others are listed with where each is. A name with several matches gets the list of them."""
    tokens = cx.budget_chars(budget) // cx.CHARS_PER_TOKEN
    n = max(1, min(MAX_NAMES, len(names), tokens // (100 + 2 * cx.MIN_BUDGET)))
    rest = [f"{len(names) - n} more named in the question; ask again about:"]
    for c, hit, pool, total in names[n:n + tokens // 100]:
        kind = hit.label if hit else f"{len(pool)}{'+' if gq.lookup_truncated(total) else ''} symbols"
        where = ", ".join(h.location() for h in pool[:3]) + (", ..." if len(pool) > 3 else "")
        rest.append("  " + "  ".join(dict.fromkeys((hit.qualified if hit else c, kind, where))))
    tail = ["\n".join(rest)] if names[n:] else []
    share = (tokens - len("".join(tail)) // cx.CHARS_PER_TOKEN) // n
    asked = [name[0] for name in names]
    return "\n\n".join([_answer(graph, hit, asked, low, share) if hit else cx.ambiguous_text(c, pool, total, 12 // n)
                        for c, hit, pool, total in names[:n]] + tail)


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


def path_answer(graph, a: cx.Hit, b: cx.Hit, budget: int | None) -> str:
    attempts = ((True, ["CALLS"]), (True, None), (False, None))
    stopped = False
    for directed, types in attempts:
        res = gq.shortest_path(graph, a.id, b.id, 8, directed, types)
        if res and res["found"]:
            break
        stopped = stopped or bool(res and res.get("stopped_at_limit"))
    else:
        if stopped:  # not "no path": a search cut short doesn't know the route is absent
            return (f"path from {cx.center_line(a)}\n  to {cx.center_line(b)} not found: no directed "
                    "path within 8 hops, and the undirected search stopped at its limit before "
                    "finishing (a route may still exist; try path_between(..., directed=false) with "
                    "edge_types or fewer hops)")
        return (f"no path from {cx.center_line(a)}\n  to {cx.center_line(b)} within 8 hops "
                "(tried CALLS, any edge, and undirected)")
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


def _endpoint_by_route(graph, method: str, route: str) -> str | None:
    rows = graph.ro_query(
        "MATCH (e:APIEndpoint) WHERE toUpper(e.http_method) = $m AND (e.route = $r OR e.name = $n) "
        "RETURN e.id LIMIT 1",
        {"m": method, "r": route, "n": f"{method} {route}"},
        timeout=gq.DEFAULT_QUERY_TIMEOUT_MS,
    ).result_set
    return rows[0][0] if rows else None


def _no_symbol(graph, q: str, cands: list[str], budget: int | None) -> str:
    words = sorted((c for c in cands if len(c) >= 4), key=len, reverse=True)
    for w in words[:3]:
        text = cx.locate(graph, w.split(".")[-1], limit=10, budget=min(budget or 800, 800))
        if not text.startswith("0 symbol"):
            return f"no symbol in {q!r} matched exactly; names containing {w!r}:\n{text}"
    return (f"no symbol in {q!r} matched the graph. Name a function/class/endpoint "
            "(e.g. ask('who calls parse_config')), or use search_code for meaning-based search.")
