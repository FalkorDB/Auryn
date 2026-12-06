"""Shared keying + parsing for the GraphQL seam -- the one place every language converges on an
identical schema coordinate, so a TypeScript client's `gql` operation and a Go/Python resolver land on
the SAME endpoint node (the `core/http_seam.py` rule: if two sides normalized differently they'd never
meet).

A GraphQL interaction reduces to a schema coordinate `Type.field` (`Query.user`, `Mutation.createOrder`).
Each ROOT coordinate is an operation the server exposes, so the seam reuses the HTTP vocabulary:

    client op  -CALLS_API->  APIEndpoint {Query.user, protocol:graphql}  <-EXPOSES_ENDPOINT-  resolver

This module is dependency-free (regex + brace scanning, like `grpc/proto_parser.py`) -- the GraphQL
text is embedded in every host language, so a single parser here beats a per-language dependency.
v1 keys on ROOT coordinates (`Query`/`Mutation`/`Subscription.field`), which both sides recover
locally; nested client coordinates (`User.posts`) need a schema-join and are out of scope.

GraphQL names are case-sensitive: documents and schemas are matched EXACTLY. Only resolver-side naming
conventions (gqlgen `User` for `user`, Python `create_order` for `createOrder`) are normalized, and that
lives with the resolver matcher, not here."""

from __future__ import annotations

import re
from dataclasses import dataclass

# ---- the matching key (the single source of truth) -------------------------------------------------

ROOT_FOR_KEYWORD = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}
ROOT_TYPES = frozenset(ROOT_FOR_KEYWORD.values())


def field_id(type_name: str, field: str) -> str:
    """The operation's `APIEndpoint` id -- the join key both sides merge onto. `graphql://Query/user`."""
    return f"graphql://{type_name}/{field}"


def human_key(type_name: str, field: str) -> str:
    """The readable coordinate stored as the endpoint's `route`: `Query.user`."""
    return f"{type_name}.{field}"


def split_key(key: str) -> tuple[str, str]:
    """`Query.user` -> ("Query", "user")."""
    type_name, _, field = key.partition(".")
    return type_name, field


# ---- stripping GraphQL noise (comments, strings) before scanning -----------------------------------

_BLOCK_STRING = re.compile(r'"""(?:.|\n)*?"""')
_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')
_HASH_COMMENT = re.compile(r"#[^\n]*")


def _strip(text: str) -> str:
    """Neutralize block strings (descriptions), ordinary strings, and `#` comments -- their contents
    must never be read as a `type`/field/selection. Replace with spaces to keep offsets sane."""
    text = _BLOCK_STRING.sub(lambda m: " " * len(m.group(0)), text)
    text = _STRING.sub(lambda m: " " * len(m.group(0)), text)
    return _HASH_COMMENT.sub(lambda m: " " * len(m.group(0)), text)


def matching_brace(text: str, open_idx: int, open_ch: str = "{", close_ch: str = "}") -> int:
    """Index of the closer matching the opener at `open_idx` (depth-aware). len(text) if unterminated."""
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == open_ch:
            depth += 1
        elif text[i] == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return len(text)


def _drop_groups(text: str, open_ch: str, close_ch: str, keep: str = " ") -> str:
    """`text` with every balanced `open..close` group replaced by `keep` (nested groups included)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == open_ch:
            i = matching_brace(text, i, open_ch, close_ch) + 1
            out.append(keep)
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


_DIRECTIVE = re.compile(r"@[A-Za-z_]\w*\s*")


def _drop_directives(text: str) -> str:
    """Remove directive applications `@name` / `@name(args...)` (balanced args)."""
    out: list[str] = []
    i = 0
    while True:
        m = _DIRECTIVE.search(text, i)
        if not m:
            out.append(text[i:])
            return "".join(out)
        out.append(text[i:m.start()])
        j = m.end()
        if j < len(text) and text[j] == "(":
            j = matching_brace(text, j, "(", ")") + 1
        out.append(" ")
        i = j


# ---- schema (SDL) -> fields ------------------------------------------------------------------------

@dataclass(frozen=True)
class SchemaField:
    type_name: str   # the GraphQL object type, e.g. "Query"
    field: str       # the field name, e.g. "user"
    field_type: str  # the return type as written, e.g. "User" / "[Post!]!"


# object-like definitions whose fields are resolvable (NOT input/enum/scalar/union)
_TYPE_HEAD = re.compile(r"\b(?:extend\s+)?(?:type|interface)\s+([A-Za-z_]\w*)")
# a word that starts the NEXT definition -- a header that reaches one first has no body of its own.
_DEF_WORD = re.compile(r"(?:type|interface|input|enum|scalar|union|schema|directive|extend|fragment|"
                       r"query|mutation|subscription)\b")


def _body_brace(text: str, i: int) -> int | None:
    """Index of the `{` opening the body of a type whose header ends at `i`, skipping balanced
    `(...)` groups (directive arguments may hold `{...}` object values). None when the header has no
    body (the next definition starts first)."""
    n = len(text)
    after_implements = False  # names following `implements` (or `&`) are interfaces, whatever they're called
    while i < n:
        ch = text[i]
        if ch == "{":
            return i
        if ch == "(":
            i = matching_brace(text, i, "(", ")") + 1
            continue
        if ch == "&":
            after_implements = True
        elif (ch.isalpha() or ch == "_") and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_@")):
            j = _read_name(text, i)
            word = text[i:j]
            directive = i > 0 and text[i - 1] == "@"
            if word == "implements":
                after_implements = True
            elif after_implements and not directive:
                after_implements = text[_skip_ws(text, j): _skip_ws(text, j) + 1] == "&"
            elif _DEF_WORD.match(text, i):
                return None
            i = j
            continue
        i += 1
    return None
# a field inside a type body once argument lists and directives are removed: `name: Type`.
_FIELD = re.compile(r"([A-Za-z_]\w*)\s*:\s*([\[\]!\w]+)")


def parse_sdl(text: str) -> list[SchemaField]:
    """Every resolvable `(type, field, return_type)` declared in an SDL document. Best-effort and never
    raises -- a malformed schema yields whatever types/fields parse. `type`/`extend type`/`interface`
    only (input/enum/scalar/union have no resolvers). Directive applications and argument lists are
    removed before fields are read, so `user(id: ID!): User @auth(role: ADMIN)` yields only `user`."""
    text = _strip(text)
    out: list[SchemaField] = []
    for m in _TYPE_HEAD.finditer(text):
        tname = m.group(1)
        brace = _body_brace(text, m.end())
        if brace is None:
            continue
        body = text[brace + 1: matching_brace(text, brace)]
        body = _drop_groups(_drop_directives(body), "(", ")")
        for fm in _FIELD.finditer(body):
            out.append(SchemaField(tname, fm.group(1), fm.group(2)))
    return out


_SDL_DEF = re.compile(
    r"(?:^|[\s}])(?:extend\s+)?(?:type|interface|input|enum|scalar|union|directive)\s+[A-Za-z_@]"
    r"|(?:^|[\s}])(?:extend\s+)?schema\s*[{@]")


def is_sdl(text: str) -> bool:
    """Does this text hold a SCHEMA definition rather than an operation? Only TOP-LEVEL definition
    headers count (selection-set contents are removed first), so an operation selecting a field named
    `type` or `schema` stays an operation."""
    return bool(_SDL_DEF.search(_drop_groups(_strip(text), "{", "}", keep=" {} ")))


# ---- operations -> root coordinates ----------------------------------------------------------------

_LEAD_KEYWORD = re.compile(r"(query|mutation|subscription|fragment)\b")
_FRAGMENT_HEAD = re.compile(r"fragment\s+([A-Za-z_]\w*)\s+on\s+([A-Za-z_]\w*)")


def _definitions(text: str):
    """Yield (header, body) for each top-level definition of a stripped document. The selection-set
    brace is the first `{` OUTSIDE parentheses, so an input-object default in the variable list
    (`($i: In = {x: 1})`) is not mistaken for it."""
    pos, n = 0, len(text)
    while pos < n:
        i, depth = pos, 0
        while i < n:
            ch = text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "{" and depth == 0:
                break
            i += 1
        if i >= n:
            return
        close = matching_brace(text, i)
        yield text[pos:i], text[i + 1: close]
        pos = close + 1


def _classify_header(header: str) -> str | None:
    """`Query`/`Mutation`/`Subscription` for an operation header, "fragment" for a fragment
    definition, None for anything unrecognized. The keyword must LEAD the header (a variable named
    `$mutation` never re-types a query); an empty header is the anonymous query shorthand."""
    head = header.strip(" \t\r\n,")
    if not head:
        return "Query"
    m = _LEAD_KEYWORD.match(head)
    if not m:
        return None
    return "fragment" if m.group(1) == "fragment" else ROOT_FOR_KEYWORD[m.group(1)]


def operation_root_fields(text: str) -> list[tuple[str, str]]:
    """The ROOT coordinates an operation document references: [(root_type, field)]. Handles multiple
    operations in one document, aliases (`me: user` -> `user`, never the alias), arguments/directives
    (ignored), and fragments that select at ROOT depth -- a named spread `...F` whose fragment is on the
    root type, or an inline `... on Query { }` / `... @include(if: $x) { }` -- expanded with a cycle
    guard. Fragments reached through a nested field stay nested and are not returned."""
    text = _strip(text)
    fragments: dict[str, tuple[str, str]] = {}
    operations: list[tuple[str, str]] = []
    for header, body in _definitions(text):
        kind = _classify_header(header)
        if kind == "fragment":
            fm = _FRAGMENT_HEAD.match(header.strip(" \t\r\n,"))
            if fm:
                fragments[fm.group(1)] = (fm.group(2), body)
        elif kind is not None:
            operations.append((kind, body))
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    memo: dict[tuple[str, str], list[str]] = {}
    for root, body in operations:
        for field in _expand_root(body, root, fragments, set(), memo):
            if (root, field) not in seen:
                seen.add((root, field))
                out.append((root, field))
    return out


def _expand_root(body: str, root: str, fragments, visiting: set[str], memo) -> list[str]:
    """Root-depth field names of `body`, expanding root-type fragments. Each named fragment is expanded
    once per root (memoized) and each spread name once per body, so shared fragments stay linear."""
    fields, spreads, inlines = _root_selection(body)
    for name in dict.fromkeys(spreads):
        frag = fragments.get(name)
        if not frag or frag[0] != root or name in visiting:
            continue
        key = (root, name)
        if key not in memo:
            memo[key] = _expand_root(frag[1], root, fragments, visiting | {name}, memo)
        fields += memo[key]
    for type_cond, inner in inlines:
        if type_cond in (None, root):
            fields += _expand_root(inner, root, fragments, visiting, memo)
    return list(dict.fromkeys(fields))


def _skip_ws(body: str, i: int) -> int:
    while i < len(body) and body[i] in " \t\r\n,":
        i += 1
    return i


def _read_name(body: str, i: int) -> int:
    while i < len(body) and (body[i].isalnum() or body[i] == "_"):
        i += 1
    return i


def _root_selection(body: str):
    """(field names, named fragment spreads, inline fragments [(type condition | None, body)]) at depth
    1 of a selection-set body. `alias: name(args) @dir { ... }` -> `name`; nested `{...}`, `(...)`, and
    `@directive(...)` stepped over."""
    fields: list[str] = []
    spreads: list[str] = []
    inlines: list[tuple[str | None, str]] = []
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "{":  # a nested selection -- skip it whole
            i = matching_brace(body, i) + 1
            continue
        if ch == "(":  # an argument list -- skip it
            i = matching_brace(body, i, "(", ")") + 1
            continue
        if ch == "@":  # a directive: skip its name (an adjacent `(...)` is handled next loop)
            i = _read_name(body, i + 1)
            continue
        if body.startswith("...", i):
            i = _skip_ws(body, i + 3)
            j = _read_name(body, i)
            word = body[i:j]
            if word == "on":  # inline fragment with a type condition
                k = _skip_ws(body, j)
                t_end = _read_name(body, k)
                type_cond: str | None = body[k:t_end]
                i = t_end
            elif word:  # named spread
                spreads.append(word)
                i = j
                continue
            else:  # inline fragment without a type condition (`... @include(if: $x) { }`)
                type_cond = None
            # find this inline fragment's selection set, stepping over directives
            while i < n and body[i] != "{":
                if body[i] == "(":
                    i = matching_brace(body, i, "(", ")")
                i += 1
            if i < n:
                close = matching_brace(body, i)
                inlines.append((type_cond, body[i + 1: close]))
                i = close + 1
            continue
        if ch.isalpha() or ch == "_":
            j = _read_name(body, i)
            k = _skip_ws(body, j)
            if k < n and body[k] == ":":  # this was an alias -> the real field follows
                i = k + 1
                continue
            fields.append(body[i:j])
            i = j
            continue
        i += 1
    return fields, spreads, inlines


# ---- extracting GraphQL text embedded in host-language source --------------------------------------

# a `gql`/`graphql` TAGGED TEMPLATE: gql`...` (JS/TS). Interpolations ${..} stay in the captured text;
# root fields are literal, so that's fine for root-field extraction.
_TAGGED_TEMPLATE = re.compile(r"\b(?:gql|graphql)\s*`([^`]*)`")
# a gql(...) CALL with a string literal (Python Ariadne SDL/ops): triple-quoted, or single/double-quoted
# with escapes honored.
_GQL_CALL_TRIPLE = re.compile(r"\bgql\s*\(\s*[rRbBuU]?('''|\"\"\")((?:.|\n)*?)\1\s*\)")
_GQL_CALL_QUOTED = re.compile(r"""\bgql\s*\(\s*[rRbBuU]?(['"])((?:\\.|(?!\1)[^\\\n])*)\1\s*\)""")


_REGEX_PRECEDERS = set("(,=:[!&|?{};+-*%<>~^")
# keywords after which a `/` starts a regex, not a division (`throw /x/`, `return /x/.test(s)`).
_REGEX_KEYWORDS = frozenset({"return", "throw", "typeof", "case", "in", "of", "yield", "await", "else",
                             "do", "void", "delete", "instanceof", "new"})


def _regex_end(source: str, i: int) -> int | None:
    """If a `/` at `i` starts a JS regex literal (judged by the previous non-space character), the index
    just past its closing `/`; else None. Character classes and escapes are honored."""
    k = i - 1
    while k >= 0 and source[k] in " \t":
        k -= 1
    if k >= 0 and source[k] not in _REGEX_PRECEDERS:
        w = k
        while w >= 0 and (source[w].isalnum() or source[w] in "_$"):
            w -= 1
        if source[w + 1: k + 1] not in _REGEX_KEYWORDS:
            return None
    j, in_class, n = i + 1, False, len(source)
    while j < n and source[j] != "\n":
        ch = source[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            return j + 1
        j += 1
    return None


def _host_masked(source: str, hash_comments: bool) -> list[tuple[int, int]]:
    """[start, end) ranges of host-language COMMENTS and ordinary STRINGS in `source` -- a `gql` tag
    starting inside one is not live code. A small lexer: `//` and `/* */` comments (and `#` when
    `hash_comments`, i.e. Python/Ruby), '...' / "..." strings (Python triple quotes too), and JS template
    literals, whose `${...}` interpolations are code again (a nested gql template there is live)."""
    masked: list[tuple[int, int]] = []
    n, i = len(source), 0
    stack: list[str] = []  # "tpl" while inside a template literal, "${" for an interpolation inside one
    tpl_start = 0
    while i < n:
        ch = source[i]
        if stack and stack[-1] == "tpl":  # inside a template literal's text
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                stack.pop()
                masked.append((tpl_start, i + 1))
                i += 1
                continue
            if source.startswith("${", i):
                masked.append((tpl_start, i))
                stack.append("${")
                i += 2
                continue
            i += 1
            continue
        if stack and stack[-1] in ("${", "{"):  # code inside an interpolation: track its own braces
            if ch == "{":
                stack.append("{")
                i += 1
                continue
            if ch == "}":
                if stack.pop() == "${":
                    tpl_start = i + 1  # back in the template's text
                i += 1
                continue
        if source.startswith("//", i) or (hash_comments and ch == "#"):
            end = source.find("\n", i)
            end = n if end == -1 else end
            masked.append((i, end))
            i = end
            continue
        if ch == "/" and not hash_comments and not source.startswith(("//", "/*"), i):
            end = _regex_end(source, i)
            if end is not None:  # a regex literal: its `/*`-looking contents aren't a comment
                masked.append((i, end))
                i = end
                continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            end = n if end == -1 else end + 2
            masked.append((i, end))
            i = end
            continue
        if ch in "'\"":
            q = source[i:i + 3] if source[i:i + 3] in ("'''", '"""') else ch
            j = i + len(q)
            while j < n and not source.startswith(q, j):
                if source[j] == "\\":
                    j += 1
                elif len(q) == 1 and source[j] == "\n":
                    break
                j += 1
            end = min(n, j + len(q))
            masked.append((i, end))
            i = end
            continue
        if ch == "`":
            stack.append("tpl")
            tpl_start = i
            i += 1
            continue
        i += 1
    return masked


def mask_host(source: str, hash_comments: bool = False, strings: bool = True) -> str:
    """`source` with host comments (and, with `strings`, string/template/regex contents) blanked to
    spaces, offsets preserved -- so brace matching over host code isn't fooled by a `}` inside a string
    or comment. `strings=False` blanks comments only (keeps quoted keys readable)."""
    chars = list(source)
    for a, b in _host_masked(source, hash_comments):
        if not strings and source[a] in "'\"`/" and not source.startswith(("//", "/*"), a):
            continue
        for k in range(a, b):
            if chars[k] != "\n":
                chars[k] = " "
    return "".join(chars)


def _in_masked(ranges: list[tuple[int, int]], pos: int) -> bool:
    return any(a <= pos < b for a, b in ranges)


_ESCAPE = re.compile(r"\\(.)")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


def _unescape(text: str) -> str:
    """Undo a quoted host-string's backslash escapes (`\\"` -> `"`, `\\n` -> newline)."""
    return _ESCAPE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(1)), text) if "\\" in text else text


def gql_literal_spans(source: str, hash_comments: bool = False) -> list[tuple[int, str]]:
    """Every GraphQL document embedded in a host-language source string, with the offset where its
    `gql`/`graphql` tag starts: `gql`/`graphql` tagged templates and `gql(...)` calls. A tag inside a host
    comment or an ordinary string is skipped (`hash_comments`: `#` starts a comment -- Python/Ruby).
    Each text is raw GraphQL (SDL or an operation) -- route it with `is_sdl`. Sorted by offset."""
    out = [(m.start(), m.group(1)) for m in _TAGGED_TEMPLATE.finditer(source)]
    out += [(m.start(), m.group(2)) for m in _GQL_CALL_TRIPLE.finditer(source)]
    triple_starts = {s for s, _ in out}
    out += [(m.start(), _unescape(m.group(2)))
            for m in _GQL_CALL_QUOTED.finditer(source) if m.start() not in triple_starts]
    if not out:
        return []
    masked = _host_masked(source, hash_comments)
    return sorted((s, t) for s, t in out if not _in_masked(masked, s))


def gql_literals(source: str, hash_comments: bool = False) -> list[str]:
    """`gql_literal_spans` without the offsets."""
    return [text for _start, text in gql_literal_spans(source, hash_comments)]


# `NAME = ` / `const NAME: DocumentNode = ` / `export const NAME =` (possibly with the value on the
# next line) right before a gql literal. `\s` spans the newline; `[^=;{}]` keeps the type annotation
# from crossing a statement or block boundary.
_ASSIGNED_NAME = re.compile(r"([A-Za-z_$][\w$]*)\s*(?::[^=;{}()]+)?(?<![=!<>])=\s*$")


def assigned_name(source: str, start: int) -> str | None:
    """The identifier a gql literal starting at `start` is assigned to (`const GET_USER = gql<template>`
    -> `GET_USER`, also when the literal starts on the next line), or None when it's used inline."""
    m = _ASSIGNED_NAME.search(source[max(0, start - 300): start])
    return m.group(1) if m else None
