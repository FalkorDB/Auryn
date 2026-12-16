"""Assemble the text embedded for a graph node from its stored properties.

Each embeddable node's vector is built from a compact *document*, not its raw source:

- **Callables** (`Function`/`Method`): `doc` + `source` -- the intent (leading comment) plus the
  full implementation including in-body comments. This is the highest-signal document and needs
  no synthesis. A `doc` the source already holds (a Python docstring) is left out, so it is not
  embedded twice.
- **Named types** (`Class`/`Struct`/`Interface`/...): `doc` + a synthesized declaration header +
  (when the caller supplies them) member signatures. A type's raw `source` inlines its methods'
  *bodies*, which are already embedded on their own `Method` nodes -- embedding the raw class
  source too would make KNN return a class and each of its methods as near-duplicates. So a type
  gets a summary, never its raw source.
- **Files / modules / packages**: `doc`/header + a symbol inventory (the names of what they
  define). Whole-file text is low-signal and routinely over the model's context window.

The qualified name is always prepended so lexical identity is part of the vector. Documents are
truncated to a character budget -- a coarse proxy for the model's token window (jina-v2-base-code
handles 8192 tokens, so the budget is generous); `name` + `doc` are always kept whole and only
the body is trimmed.
"""

from __future__ import annotations

import re

CALLABLE_LABELS = frozenset({"Function", "Method", "Theorem"})  # Theorem: a Lean proof, embedded by its source
TYPE_LABELS = frozenset(
    {
        "Class", "Struct", "Interface", "Trait", "Enum", "Record", "Union",
        "AbstractType", "PrimitiveType", "TypeAlias", "Delegate", "DTO", "Inductive",
    }
)
TYPE_MEMBER_RELATIONS = ("HAS_METHOD", "HAS_FIELD", "HAS_PROPERTY")
CONTAINER_LABELS = frozenset({"File", "Module", "Package", "Namespace"})

EMBEDDABLE_LABELS = CALLABLE_LABELS | TYPE_LABELS | CONTAINER_LABELS

# Per-document character cap. Not the model's token window (jina handles 8192 tok ~= 28k chars) but a
# MEMORY cap: transformer attention is quadratic in length, and embedding one document measures at
# ~1.3 GB baseline + ~25 bytes x chars^2 (~300 bytes/token^2, #855). 8,000 chars (~2.2k tokens) keeps a
# single document's peak near ~2.9 GB; the batch budget is tied to MAX_CHARS^2 so a whole batch never
# costs more than one longest document (see worker._batch_char_budget). Was 20_000 (~10 GB/doc), which
# let the embed daemon reach 12-18 GB and swap-thrash a 32 GB machine (#855).
#
# Chars are a proxy for tokens (~3.5-4 chars/token for the code this embeds). Content that encodes to
# MORE tokens per char -- dense CJK text in comments/strings can reach ~1.3 tokens/char -- costs
# proportionally more attention memory than this char cap assumes. AURYN_EMBED_BATCH_BUDGET does NOT
# bound that single-document case (it is clamped up to >= MAX_CHARS**2; it only reins in multi-document
# batching above that floor) -- only a lower MAX_CHARS, or a token-exact budget (tokenizing each
# document before batching, the robust follow-up), bounds a dense single document. This char cap already
# turns the reported ~18 GB code case into ~2.9 GB.
MAX_CHARS = 8_000


def is_embeddable(label: str) -> bool:
    return label in EMBEDDABLE_LABELS


def build_document(label: str, properties: dict, *, members: list[str] | None = None,
                   node_id: str | None = None) -> str | None:
    """The text to embed for a node, or None if the node carries nothing worth embedding.

    `members` is optional extra context the caller (which has graph access, unlike this pure
    function) can supply: for a type, its members' signature strings; for a container, the names
    of the symbols it defines. Without it, types fall back to a declaration header and containers
    to name+doc only."""
    if label not in EMBEDDABLE_LABELS:
        return None

    name = str(properties.get("qualified_name") or properties.get("name") or "").strip()
    doc = str(properties.get("doc") or "").strip()

    if label in CALLABLE_LABELS:
        body = str(properties.get("source") or "").strip()
        # A doc the source holds (a Python docstring) is embedded once, if the part the budget keeps has it.
        if doc and _contains(body[:MAX_CHARS - len(name) - 1], doc):
            doc = ""
    elif label in TYPE_LABELS:
        header = _declaration_header(str(properties.get("source") or ""),
                                     lean=bool(node_id and node_id.startswith("lean://")))
        body = _join(header, _members_block(members))
    else:  # container
        body = _members_block(members)

    document = _assemble(name, doc, body)
    return document or None


def _contains(source: str, doc: str) -> bool:
    """Whether `source` holds `doc` as whole words, whitespace aside: a docstring's continuation lines
    keep their indentation in the source, not in the cleaned `doc`, and a doc `Parse` is not held by a
    body that only has `ParseConfig`. A source that holds the doc holds each of its words, so the doc's
    longest word is looked for first: most docs are comments above the code, not in it, and that test
    spares normalizing their whole source."""
    words = doc.split()
    if not words or max(words, key=len) not in source:
        return False
    return re.search(rf"(?<!\w){re.escape(' '.join(words))}(?!\w)", " ".join(source.split())) is not None


def _assemble(name: str, doc: str, body: str, budget: int = MAX_CHARS) -> str:
    """The assembled document, capped to `budget` chars in every case. `name` leads (so lexical
    identity survives the trim), then `doc`, then `body` fills what's left. A head (name+doc) that
    alone reaches the budget is itself trimmed -- the budget is the per-document memory ceiling (#855),
    so no path, including a very long docstring or qualified name with a body present, may exceed it."""
    head = _join(name, doc)[:budget]
    if not body:
        return head.strip()
    remaining = max(0, budget - len(head) - 1)
    return _join(head, body[:remaining]).strip()


def _declaration_header(source: str, *, lean: bool = False) -> str:
    """A type's declaration line(s) without its body: everything up to the opening `{` (C-family,
    Go, ...) or, for brace-less languages (Python `class Foo(Base):`), the first line. Captures the
    name, bases/generics, and kind while excluding the member bodies embedded elsewhere.

    Lean (`lean`) has no body brace -- `{α : Type}` is an implicit binder -- so its header runs to the
    `where` / `:=` / first top-level `|` that starts the body, keeping parameters and the result type
    (`inductive Box {α : Type} : Type`)."""
    if not source:
        return ""
    if lean:
        return _lean_header(source)
    brace = source.find("{")
    head = source[:brace] if brace != -1 else source.split("\n", 1)[0]
    return head.strip()


_LEAN_BODY = re.compile(r"\bwhere\b|:=|(?<!\|)\|(?!\|)")


def _lean_header(source: str) -> str:
    """A Lean type's signature: from its keyword up to the first `where` / `:=` / `|` outside brackets (the
    doc comment and attributes before the keyword are dropped)."""
    # comments (`/- .. -/`, `-- ..`) and strings are prose, not syntax: a doc comment saying "a structure
    # that ..." must neither start the header nor end it
    masked = re.sub(r'/-.*?-/|--[^\n]*|"(?:[^"\\]|\\.)*"', lambda m: " " * len(m.group(0)), source, flags=re.S)
    m = re.search(r"\b(?:structure|class|inductive)\b", masked)
    text = masked[m.start():] if m else masked
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([{⦃⟨":
            depth += 1
        elif ch in ")]}⦄⟩":
            depth = max(0, depth - 1)
        elif depth == 0 and _LEAN_BODY.match(text, i):
            return " ".join(text[:i].split())
    return " ".join(text.split("\n", 1)[0].split())


def _members_block(members: list[str] | None) -> str:
    if not members:
        return ""
    return "\n".join(m.strip() for m in members if m and m.strip())


def _join(*parts: str) -> str:
    return "\n".join(p for p in parts if p)
