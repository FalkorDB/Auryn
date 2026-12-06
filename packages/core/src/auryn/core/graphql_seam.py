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
locally; nested client coordinates (`User.posts`) need a schema-join and are out of scope."""

from __future__ import annotations

import re
from dataclasses import dataclass

# ---- the matching key (the single source of truth) -------------------------------------------------

_ROOT_FOR_KEYWORD = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}


def field_id(type_name: str, field: str) -> str:
    """The operation's `APIEndpoint` id -- the join key both sides merge onto. `graphql://Query/user`."""
    return f"graphql://{type_name}/{field}"


def human_key(type_name: str, field: str) -> str:
    """The readable coordinate stored as `key` and shown to agents: `Query.user`."""
    return f"{type_name}.{field}"


def norm_key(type_name: str, field: str) -> tuple[str, str]:
    """The case-folded match key. GraphQL field names are camelCase by convention, but a resolver side
    may transform case (gqlgen `User`->`user`); folding both guards that drift."""
    return type_name.lower(), field.lower()


# ---- stripping GraphQL noise (comments, strings) before scanning -----------------------------------

_BLOCK_STRING = re.compile(r'"""(?:.|\n)*?"""')
_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')
_HASH_COMMENT = re.compile(r"#[^\n]*")


def _strip(text: str) -> str:
    """Neutralize block strings (descriptions), ordinary strings, and `#` comments -- their contents
    must never be read as a `type`/field/selection. Replace with spaces to keep offsets sane."""
    text = _BLOCK_STRING.sub(lambda m: " " * len(m.group(0)), text)
    text = _STRING.sub(lambda m: " " * len(m.group(0)), text)
    text = _HASH_COMMENT.sub("", text)
    return text


def _matching_brace(text: str, open_idx: int) -> int:
    """Index of the `}` matching the `{` at `open_idx` (depth-aware). len(text) if unterminated."""
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(text)


# ---- schema (SDL) -> fields ------------------------------------------------------------------------

@dataclass(frozen=True)
class SchemaField:
    type_name: str   # the GraphQL object type, e.g. "Query"
    field: str       # the field name, e.g. "user"
    field_type: str  # the return type as written, e.g. "User" / "[Post!]!"


# object-like definitions whose fields are resolvable (NOT input/enum/scalar/union)
_TYPE_DEF = re.compile(r"\b(?:extend\s+)?(?:type|interface)\s+([A-Za-z_]\w*)[^{]*\{")
# a field line inside a type body: `name(args): Type` or `name: Type`, with optional directives after.
_FIELD = re.compile(r"([A-Za-z_]\w*)\s*(?:\([^)]*\))?\s*:\s*([\[\]!\w]+)")


def parse_sdl(text: str) -> list[SchemaField]:
    """Every resolvable `(type, field, return_type)` declared in an SDL document. Best-effort and never
    raises -- a malformed schema yields whatever types/fields parse. `type`/`extend type`/`interface`
    only (input/enum/scalar/union have no resolvers)."""
    text = _strip(text)
    out: list[SchemaField] = []
    for m in _TYPE_DEF.finditer(text):
        tname = m.group(1)
        body = text[m.end() - 1 + 1: _matching_brace(text, m.end() - 1)]
        for fm in _FIELD.finditer(body):
            out.append(SchemaField(tname, fm.group(1), fm.group(2)))
    return out


def is_sdl(text: str) -> bool:
    """Does this text look like a SCHEMA (has a type/interface/input definition) rather than an
    operation? Used to route a `.graphql` file or a `gql(...)` string to the right parser."""
    return bool(re.search(r"\b(?:type|interface|input|enum|scalar|union|schema)\s", _strip(text)))


# ---- operations -> root coordinates ----------------------------------------------------------------

# a top-level `fragment Name on Type ...` definition (its `{...}` is NOT an operation selection set).
_FRAGMENT_DEF = re.compile(r"\bfragment\b\s+\w+\s+on\s+\w+[^{]*$")
_OP_KEYWORD = re.compile(r"\b(query|mutation|subscription)\b")  # case-sensitive: keywords are lowercase


def operation_root_fields(text: str) -> list[tuple[str, str]]:
    """The ROOT coordinates an operation document references: [(root_type, field)]. Handles multiple
    operations in one document, aliases (`me: user` -> `user`, never the alias), arguments/directives
    (ignored), and skips fragment spreads/inline fragments and top-level `fragment` definitions.
    Nested selections are NOT returned (client-side nested coordinates need a schema-join)."""
    text = _strip(text)
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    pos = 0
    while True:
        brace = text.find("{", pos)  # the next top-level selection set (we jump past each whole block)
        if brace == -1:
            break
        root = _classify_header(text[pos:brace])
        close = _matching_brace(text, brace)
        if root is not None:
            for field in _root_selection_fields(text[brace + 1: close]):
                key = (root, field)
                if key not in seen:
                    seen.add(key)
                    out.append(key)
        pos = close + 1
    return out


def _classify_header(header: str) -> str | None:
    """The root type for the selection set this `header` precedes: `Query`/`Mutation`/`Subscription`,
    or None when the block is a `fragment` definition (not an operation). A bare `{` with no keyword is
    the anonymous query shorthand -> `Query`."""
    if _FRAGMENT_DEF.search(header):
        return None
    kws = _OP_KEYWORD.findall(header)
    return _ROOT_FOR_KEYWORD[kws[-1]] if kws else "Query"


def _skip_parens(body: str, i: int) -> int:
    depth = 0
    while i < len(body):
        if body[i] == "(":
            depth += 1
        elif body[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(body)


def _root_selection_fields(body: str) -> list[str]:
    """Field names selected at depth 1 of a selection-set body. `alias: name(args) @dir { ... }` ->
    `name`; `...Frag` and `... on T { ... }` skipped; nested `{...}`, `(...)`, and `@directive(...)`
    stepped over."""
    fields: list[str] = []
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "{":  # a nested selection -- skip it whole
            i = _matching_brace(body, i) + 1
            continue
        if ch == "(":  # an argument list -- skip it
            i = _skip_parens(body, i)
            continue
        if ch == "@":  # a directive: skip its name (an adjacent `(...)` is handled next loop)
            i += 1
            while i < n and (body[i].isalnum() or body[i] == "_"):
                i += 1
            continue
        if body.startswith("...", i):  # fragment spread (...Name) or inline fragment (... on Type {...})
            i += 3
            while i < n and body[i] in " \t\r\n":
                i += 1
            if body.startswith("on", i) and (i + 2 >= n or not (body[i + 2].isalnum() or body[i + 2] == "_")):
                i += 2  # inline fragment type condition -- skip `on`; its selection set is skipped by `{`
                while i < n and body[i] in " \t\r\n":
                    i += 1
            while i < n and (body[i].isalnum() or body[i] == "_"):  # the fragment / type-condition name
                i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (body[j].isalnum() or body[j] == "_"):
                j += 1
            name = body[i:j]
            k = j
            while k < n and body[k] in " \t\r\n":
                k += 1
            if k < n and body[k] == ":":  # this was an alias -> the real field follows
                i = k + 1
                continue
            fields.append(name)
            i = j
            continue
        i += 1
    return fields


# ---- extracting GraphQL text embedded in host-language source --------------------------------------

# a `gql`/`graphql` TAGGED TEMPLATE: gql`...` (JS/TS). Interpolations ${..} stay in the captured text;
# root fields are literal, so that's fine for root-field extraction.
_TAGGED_TEMPLATE = re.compile(r"\b(?:gql|graphql)\s*`([^`]*)`")
# a gql(...) CALL with a string literal: gql('''...'''), gql("..."), gql('...') (Python Ariadne SDL/ops).
_GQL_CALL = re.compile(r"\bgql\s*\(\s*('''|\"\"\"|'|\")((?:.|\n)*?)\1\s*\)")


def gql_literal_spans(source: str) -> list[tuple[int, str]]:
    """Every GraphQL document embedded in a host-language source string, with the offset where its
    `gql`/`graphql` tag starts: `gql`/`graphql` tagged templates and `gql(\"\"\"...\"\"\")` calls.
    Each text is raw GraphQL (SDL or an operation) -- route it with `is_sdl`. Sorted by offset."""
    out = [(m.start(), m.group(1)) for m in _TAGGED_TEMPLATE.finditer(source)]
    out += [(m.start(), m.group(2)) for m in _GQL_CALL.finditer(source)]
    return sorted(out)


def gql_literals(source: str) -> list[str]:
    """`gql_literal_spans` without the offsets."""
    return [text for _start, text in gql_literal_spans(source)]


# `NAME = ` / `const NAME: DocumentNode = ` / `export const NAME = ` right before a gql literal.
_ASSIGNED_NAME = re.compile(r"([A-Za-z_$][\w$]*)\s*(?::\s*[\w$<>\[\],. |]+)?\s*=\s*$")


def assigned_name(source: str, start: int) -> str | None:
    """The identifier a gql literal starting at `start` is assigned to (`const GET_USER = gql<template>`
    -> `GET_USER`), or None when the literal is used inline. Looks only at the tail of the same line."""
    line_start = source.rfind("\n", 0, start) + 1
    m = _ASSIGNED_NAME.search(source[line_start:start])
    return m.group(1) if m else None
