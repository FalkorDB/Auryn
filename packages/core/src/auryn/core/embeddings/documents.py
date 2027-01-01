"""Assemble the text embedded for a graph node from its stored properties.

Each embeddable node's vector is built from a compact *document*, not its raw source:

- **Callables** (`Function`/`Method`): `doc` + `source` -- the intent (leading comment) plus the
  full implementation including in-body comments. This is the highest-signal document and needs
  no synthesis.
- **Named types** (`Class`/`Struct`/`Interface`/...): `doc` + a synthesized declaration header +
  (when the caller supplies them) member signatures. A type's raw `source` inlines its methods'
  *bodies*, which are already embedded on their own `Method` nodes -- embedding the raw class
  source too would make KNN return a class and each of its methods as near-duplicates. So a type
  gets a summary, never its raw source.
- **Files / modules / packages**: `doc`/header + a symbol inventory (the names of what they
  define). Whole-file text is low-signal and routinely over the model's context window.

The qualified name is always prepended so lexical identity is part of the vector. Documents are
truncated to a token budget when the embedder can tokenize them (jina-v2-base-code handles 8192
tokens, so the budget is generous); `name` + `doc` are always kept whole and only the body is
trimmed. Without a tokenizer the character cap `MAX_CHARS` is the fallback proxy.
"""

from __future__ import annotations

import re
from collections.abc import Callable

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

# Per-document memory cap. Not the model's token window (jina handles 8192 tokens) but attention
# cost: transformer attention is quadratic in sequence length, and embedding one document measures
# at ~1.3 GB baseline + ~300 bytes/token^2 (#855). 2,200 tokens keeps a single document's peak near
# ~2.8 GB, and the batch budget is tied to MAX_TOKENS^2 so a whole batch never costs more than one
# longest document (see worker._batch_token_budget). Was effectively 20,000 chars (~10 GB/doc at
# ~3.6 chars/token), which let the embed daemon reach 12-18 GB and swap-thrash a 32 GB machine.
#
# Token-exact counting matters: chars are only a proxy (~3.6 chars/token for the code this embeds),
# while dense content -- CJK text in comments/strings can reach ~1.3 tokens/char -- costs several
# times more attention memory per char. Capping by the embedder's own token count (#882) bounds the
# dense single-document case directly; MAX_CHARS remains the fallback for embedders with no local
# tokenizer.
MAX_TOKENS = 2_200
MAX_CHARS = 8_000


def is_embeddable(label: str) -> bool:
    return label in EMBEDDABLE_LABELS


def build_document(label: str, properties: dict, *, members: list[str] | None = None,
                   node_id: str | None = None,
                   count_tokens: Callable[[str], int] | None = None,
                   max_tokens: int = MAX_TOKENS) -> str | None:
    """The text to embed for a node, or None if the node carries nothing worth embedding.

    `members` is optional extra context the caller (which has graph access, unlike this pure
    function) can supply: for a type, its members' signature strings; for a container, the names
    of the symbols it defines. Without it, types fall back to a declaration header and containers
    to name+doc only.

    `count_tokens` is the embedder's exact tokenizer count (a callable text -> tokens). When given,
    the document is capped by tokens (`max_tokens`); without it the character cap `MAX_CHARS` is the
    fallback budget."""
    if label not in EMBEDDABLE_LABELS:
        return None

    name = str(properties.get("qualified_name") or properties.get("name") or "").strip()
    doc = str(properties.get("doc") or "").strip()

    if label in CALLABLE_LABELS:
        body = str(properties.get("source") or "").strip()
    elif label in TYPE_LABELS:
        header = _declaration_header(str(properties.get("source") or ""),
                                     lean=bool(node_id and node_id.startswith("lean://")))
        body = _join(header, _members_block(members))
    else:  # container
        body = _members_block(members)

    if count_tokens is None:
        document = _assemble(name, doc, body)
    else:
        document = _assemble_tokens(name, doc, body, count_tokens, max_tokens)
    return document or None


def estimate_tokens(text: str) -> int:
    """Char-based token estimate that sizes batches for an embedder with no local tokenizer (an HTTP
    API): the same ~3.6 chars/token the old character cap assumed, scaled so MAX_CHARS maps to
    MAX_TOKENS. Exact counting takes over whenever the embedder can tokenize."""
    return (len(text) * MAX_TOKENS + MAX_CHARS - 1) // MAX_CHARS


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


_MAX_TRIM_ATTEMPTS = 32
"""Upper bound on measured candidate probes while trimming, so a pathological tokenizer cannot
turn one document into thousands of tokenizations."""

_MAX_TOKENIZE_CHARS = MAX_CHARS * 2
"""Hard cap on the characters handed to a tokenizer in any one document probe (~2x the nominal
8,000-char / 2,200-token document). An oversized source is sliced to a bounded prefix before it is
joined or measured, so tokenization never runs over the whole source just to enforce the cap."""

_PROPORTIONAL_PROBES = _MAX_TRIM_ATTEMPTS // 2
"""Probes spent on proportional shrinking before the remaining ones halve the prefix length. A run
of whitespace (or other characters that add no tokens) can make proportional progress tiny; halving
then still finds a fitting prefix within the bound instead of discarding the content."""


def _trim_measured(candidate_at: Callable[[int], str], n: int,
                   count_tokens: Callable[[str], int], max_tokens: int,
                   fixed_tokens: int = 0) -> str | None:
    """A measured candidate prefix (built by `candidate_at(length)`) within `max_tokens`, or None
    when none fits within `_MAX_TRIM_ATTEMPTS`. `candidate_at` strips before measuring (stripping
    can break a merged token and raise the count), and every returned candidate is re-measured:
    token counts are NOT monotonic in character-prefix length (a tokenizer can merge `a` + `b` +
    `c` into one `abc` token), so results are never inferred from an earlier probe. `fixed_tokens`
    is the token cost of a fixed head already in the candidate; the proportional step sizes the
    prefix by the allowance left after it."""
    allowance = max_tokens - fixed_tokens
    if allowance <= 0:
        return None
    hi = n
    attempts = 0
    while attempts < _MAX_TRIM_ATTEMPTS and n > 0:
        candidate = candidate_at(n)
        if not candidate:
            return ""
        attempts += 1
        tokens = count_tokens(candidate)
        if tokens <= max_tokens:
            best, fit_n = candidate, n
            # A proportional shrink lands close to the budget; after an aggressive halving the fit
            # can be well below it, so spend any leftover probes narrowing the measured fit/over
            # bracket. Every probe is measured and only a fitting candidate is kept.
            if attempts > _PROPORTIONAL_PROBES:
                while attempts < _MAX_TRIM_ATTEMPTS and hi - fit_n > 1:
                    mid = (fit_n + hi) // 2
                    improved = candidate_at(mid)
                    if not improved:
                        break
                    attempts += 1
                    if count_tokens(improved) <= max_tokens:
                        best, fit_n = improved, mid
                    else:
                        hi = mid
            return best
        hi = n
        if attempts <= _PROPORTIONAL_PROBES:
            body_tokens = max(1, tokens - fixed_tokens)
            n = min(n - 1, max(1, (n * allowance) // body_tokens))
        else:
            n = max(1, n // 2)
    return None


def _join_limited(limit: int, *parts: str) -> str:
    """`_join(*parts).strip()` capped to at most `limit` characters without first copying every
    oversized part: pieces are sliced as they are appended, so a huge source/doc is never copied in
    full just to take a bounded prefix."""
    out: list[str] = []
    used = 0
    for part in parts:
        if not part or used >= limit:
            continue
        if out:
            out.append("\n")
            used += 1
            if used >= limit:
                break
        take = min(len(part), limit - used)
        out.append(part[:take])
        used += take
    return "".join(out).strip()


def _fit_tokens(text: str, count_tokens: Callable[[str], int], max_tokens: int) -> str:
    """A stripped prefix of `text` whose measured token count is <= `max_tokens`, or "" when none
    is found within the probe bound. The text is first bounded to `_MAX_TOKENIZE_CHARS` so a huge
    input is never tokenized in full. Each candidate is stripped BEFORE measuring (stripping can
    break a merged token and raise the count), and re-measured after every shrink: token counts are
    NOT monotonic in character-prefix length (a tokenizer can merge `a` + `b` + `c` into one `abc`
    token), so binary-searching on an over-budget prefix can discard a longer prefix that fits."""
    bounded = text[:_MAX_TOKENIZE_CHARS]
    return _trim_measured(lambda n: bounded[:n].strip(), len(bounded), count_tokens, max_tokens) or ""


def _assemble_tokens(name: str, doc: str, body: str, count_tokens: Callable[[str], int],
                     max_tokens: int) -> str:
    """The token-exact counterpart of `_assemble` (#882). `name` leads, then `doc`, then `body`,
    and the returned text (measured after stripping) never exceeds `max_tokens` real tokens for
    the embedder's tokenizer. The complete head (`name` + `doc`) is preserved whenever it fits;
    only the body is trimmed. A head that alone exceeds the budget is itself trimmed so no
    document can bypass the per-document attention-memory ceiling. Every returned candidate is
    measured -- no prefix-monotonicity assumption (see `_trim_measured`) -- and is built from a
    prefix bounded to `_MAX_TOKENIZE_CHARS` so an oversized source is never copied or tokenized
    whole before the cap applies (#882 review)."""
    head = _join_limited(_MAX_TOKENIZE_CHARS, name, doc)
    if not head:
        return _fit_tokens(body, count_tokens, max_tokens)
    head_tokens = count_tokens(head)
    if head_tokens > max_tokens:
        return _fit_tokens(head, count_tokens, max_tokens)
    if not body:
        return head
    # Size body-prefix probes by the allowance actually left after the fixed head (not the whole
    # document budget): when the head already consumes most of the budget, using max_tokens here
    # makes the shrink ratio ~1 and repeats tokenization near the ceiling (#882 review).
    if max_tokens - head_tokens <= 0:
        return head
    prefix = head + "\n"
    body_limit = max(0, _MAX_TOKENIZE_CHARS - len(prefix))
    if not body_limit:
        return head
    start_n = min(len(body), body_limit)
    trimmed = _trim_measured(
        lambda n: (prefix + body[:n]).strip(), start_n, count_tokens, max_tokens,
        fixed_tokens=head_tokens,
    )
    return trimmed if trimmed else head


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
