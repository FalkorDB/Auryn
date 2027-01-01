"""Unit tests for the embeddings foundation: the embedder abstraction and the document
assembler. No fastembed model is downloaded -- the FastEmbedEmbedder test injects a fake model
so only the vector-shaping/plumbing logic is exercised.
"""

from __future__ import annotations

from auryn.core.embeddings import build_document, get_embedder, known_dim
from auryn.core.embeddings import embedder as embedder_mod
from auryn.core.embeddings.documents import MAX_CHARS, MAX_TOKENS, estimate_tokens, is_embeddable
from auryn.core.embeddings.embedder import DEFAULT_LOCAL_DIM, DEFAULT_LOCAL_MODEL, FastEmbedEmbedder


# -- embedder --------------------------------------------------------------------------------


class _FakeModel:
    """Stand-in for fastembed.TextEmbedding: one deterministic 3-dim vector per input."""

    def __init__(self):
        self.embed_calls = []

    def embed(self, texts):
        texts = list(texts)
        self.embed_calls.append(texts)
        for i, _ in enumerate(texts):
            yield [float(i), 1.0, 2.0]


def test_get_embedder_defaults():
    emb = get_embedder()
    assert emb.model_id == DEFAULT_LOCAL_MODEL
    assert emb.dim == DEFAULT_LOCAL_DIM == 768


def test_known_dim_static_table():
    assert known_dim("jinaai/jina-embeddings-v2-base-code") == 768
    assert known_dim("BAAI/bge-small-en-v1.5") == 384


def test_model_size_lookup_ignores_case_as_fastembed_does(monkeypatch):
    """fastembed accepts `baai/bge-base-en-v1.5`; the size lookup must too, in the static table and
    in the registry, or the worker's first dimension read fails before any vector is computed."""
    assert FastEmbedEmbedder("baai/bge-base-en-v1.5").dim == 768
    assert known_dim("baai/bge-small-en-v1.5") == known_dim("BAAI/bge-small-en-v1.5") == 384

    class _FakeTextEmbedding:
        @staticmethod
        def list_supported_models():
            return [{"model": "BAAI/bge-large-en-v1.5", "dim": 1024}]

    class _FakeFastembed:
        TextEmbedding = _FakeTextEmbedding

    import auryn.core.plugins as plugins

    monkeypatch.setattr(plugins, "ensure_importable", lambda *a, **k: _FakeFastembed)
    assert known_dim("baai/bge-large-en-v1.5") == known_dim("BAAI/bge-large-en-v1.5") == 1024


def test_fastembed_size_of_a_model_outside_the_table_is_looked_up(monkeypatch):
    """Regression: any model outside the static table was given 768 dimensions, so
    AURYN_EMBED_MODEL=BAAI/bge-large-en-v1.5 (1024) built an index none of its vectors fit."""
    looked_up = []
    monkeypatch.setattr(embedder_mod, "known_dim", lambda model_id, **_k: looked_up.append(model_id) or 1024)
    emb = FastEmbedEmbedder("BAAI/bge-large-en-v1.5")
    assert looked_up == []  # construction stays cheap: no registry read until the size is needed
    assert emb.dim == 1024
    assert FastEmbedEmbedder("BAAI/bge-small-en-v1.5").dim == 384  # the table still answers first
    assert looked_up == ["BAAI/bge-large-en-v1.5"]


def test_fastembed_embed_shapes_vectors(monkeypatch):
    emb = FastEmbedEmbedder()
    fake = _FakeModel()
    monkeypatch.setattr(emb, "_ensure_model", lambda: fake)
    out = emb.embed(["a", "b"])
    assert out == [[0.0, 1.0, 2.0], [1.0, 1.0, 2.0]]
    # plain python floats, not numpy scalars
    assert all(isinstance(x, float) for v in out for x in v)


def test_fastembed_embed_empty_is_noop():
    emb = FastEmbedEmbedder()
    # must not touch the model at all for an empty batch
    assert emb.embed([]) == []


def test_fastembed_embed_query_falls_back_to_embed(monkeypatch):
    emb = FastEmbedEmbedder()
    fake = _FakeModel()  # no query_embed attribute -> symmetric fallback
    monkeypatch.setattr(emb, "_ensure_model", lambda: fake)
    assert emb.embed_query("hello") == [0.0, 1.0, 2.0]


def test_fastembed_count_tokens_uses_the_model_tokenizer(monkeypatch):
    class _TokenizingModel(_FakeModel):
        def token_count(self, text):
            return len(text.split())

    emb = FastEmbedEmbedder()
    monkeypatch.setattr(emb, "_ensure_model", lambda: _TokenizingModel())
    assert emb.count_tokens("one two three") == 3

    # an older fastembed without token_count yields None -> worker falls back to the estimate
    emb2 = FastEmbedEmbedder()
    monkeypatch.setattr(emb2, "_ensure_model", lambda: _FakeModel())
    assert emb2.count_tokens("one two three") is None


# -- document assembler ----------------------------------------------------------------------


def test_embeddable_labels_cover_callables_types_containers():
    for label in ("Function", "Method", "Class", "Struct", "Interface", "File", "Module", "Package"):
        assert is_embeddable(label)
    assert not is_embeddable("Parameter")
    assert not is_embeddable("Field")


def test_callable_document_is_doc_plus_source():
    doc = build_document(
        "Function",
        {"qualified_name": "app.db.connect", "doc": "Open a connection.", "source": "def connect():\n    return db()"},
    )
    assert doc == "app.db.connect\nOpen a connection.\ndef connect():\n    return db()"


def test_callable_document_without_doc():
    doc = build_document("Method", {"name": "run", "source": "void run() {}"})
    assert doc == "run\nvoid run() {}"


def test_type_document_uses_header_not_raw_body():
    # A class's raw source inlines method bodies; the document must NOT include them.
    src = "class Widget(Base) {\n  void draw() { paint(); }\n}"
    doc = build_document("Class", {"qualified_name": "ui.Widget", "doc": "A widget.", "source": src})
    assert "paint()" not in doc
    assert doc == "ui.Widget\nA widget.\nclass Widget(Base)"


def test_type_document_python_braceless_header():
    doc = build_document("Class", {"name": "Widget", "source": "class Widget(Base):\n    def draw(self): ..."})
    assert doc == "Widget\nclass Widget(Base):"


def test_type_document_with_member_signatures():
    doc = build_document(
        "Interface",
        {"qualified_name": "svc.Repo", "source": "interface Repo {}"},
        members=["Get(id) -> Item", "Put(item)"],
    )
    assert doc == "svc.Repo\ninterface Repo\nGet(id) -> Item\nPut(item)"


def test_container_document_is_inventory():
    doc = build_document(
        "Module",
        {"qualified_name": "app.db", "doc": "DB access."},
        members=["connect", "Connection", "execute"],
    )
    assert doc == "app.db\nDB access.\nconnect\nConnection\nexecute"


def test_non_embeddable_returns_none():
    assert build_document("Parameter", {"name": "x"}) is None


def test_empty_node_returns_none():
    assert build_document("Function", {}) is None


def test_source_is_truncated_to_budget():
    big = "x" * 50_000
    doc = build_document("Function", {"name": "f", "doc": "d", "source": big})
    assert len(doc) <= MAX_CHARS
    assert doc.startswith("f\nd\n")


def test_long_head_is_capped_even_with_a_body():
    # #855 review: a head (name+doc) longer than the budget must NOT bypass the cap when a body is
    # present -- otherwise a long docstring / qualified name yields an over-budget document that the
    # batcher then embeds alone, blowing the per-document memory ceiling MAX_CHARS exists to hold.
    doc = build_document("Function", {"name": "f", "doc": "y" * (MAX_CHARS + 5_000), "source": "def f(): pass"})
    assert len(doc) <= MAX_CHARS
    assert doc.startswith("f\n")  # the name still leads the (now trimmed) head


def test_token_dense_document_is_capped_by_tokens_not_chars():
    """#882: dense CJK text at ~1 token/char is ~5x over the token budget at MAX_CHARS chars;
    the token-aware assembler must cut it to MAX_TOKENS tokens rather than let it through."""
    dense_counter = len  # worst case: 1 token per character
    doc = build_document(
        "Function", {"name": "f", "doc": "说明", "source": "中" * 50_000},
        count_tokens=dense_counter,
    )
    assert dense_counter(doc) <= MAX_TOKENS
    assert len(doc) <= MAX_TOKENS + len("f\n说明")              # not MAX_CHARS-sized
    assert doc.startswith("f\n说明\n")


def test_code_like_document_uses_the_token_budget():
    """The common Latin/code case keeps its generous size: at ~4 chars/token a document can reach
    ~4*MAX_TOKENS chars (no artificial shrink to the CJK-safe ~1,600 chars the issue rejected)."""
    code_counter = lambda text: (len(text) + 3) // 4  # ~4 chars/token
    body = "x" * 50_000
    doc = build_document(
        "Function", {"name": "f", "doc": "d", "source": body}, count_tokens=code_counter,
    )
    assert code_counter(doc) <= MAX_TOKENS
    assert len(doc) > MAX_CHARS                                # token-exact allows long code docs
    assert doc.startswith("f\nd\n")


def test_whitespace_gap_does_not_exhaust_trim_probes_in_either_loop():
    """#882 review: a long run of spaces adds no tokens, so proportional shrinking makes almost no
    progress and can exhaust the probe bound across both trim loops (the head-only path and the
    head + body path). Later probes halve the prefix, retaining a substantial measured prefix."""
    from auryn.core.embeddings.documents import MAX_TOKENS, _MAX_TRIM_ATTEMPTS

    gap_text = "d " * 2_200 + " " * 1_000 + "z"
    for field in ("doc", "source"):
        calls = 0

        def counter(text: str) -> int:
            nonlocal calls
            calls += 1
            return len(text.split())

        doc = build_document("Function", {"name": "f", field: gap_text}, count_tokens=counter)
        assert doc is not None                                   # `doc` path used to return None
        assert doc.startswith("f\n")
        assert counter(doc) == MAX_TOKENS                        # substantial prefix, not just "f"
        assert calls <= 2 + _MAX_TRIM_ATTEMPTS                   # probe bound preserved


def test_stripped_candidates_are_measured_in_both_trim_paths():
    """#882 review: stripping a prefix after measuring can break a merged token and push the result
    over budget ("h\nab " is 3 tokens, stripped "h\nab" is 4). Both the body loop and
    `_fit_tokens` must strip first, then measure the exact candidate they return."""
    def merging_counter(text: str) -> int:
        i = tokens = 0
        while i < len(text):
            if text.startswith("ab ", i):
                i += 3
            else:
                i += 1
            tokens += 1
        return tokens

    assert merging_counter("h\nab ") == 3
    assert merging_counter("h\nab") == 4
    doc = build_document(
        "Function", {"name": "h", "source": "ab xxx"},
        count_tokens=merging_counter, max_tokens=3,
    )
    assert merging_counter(doc) <= 3
    assert doc.startswith("h")

    from auryn.core.embeddings.documents import _fit_tokens
    fitted = _fit_tokens("h\nab ", merging_counter, 3)
    assert merging_counter(fitted) <= 3
    assert fitted.startswith("h")


def test_body_prefix_sizing_uses_the_remaining_allowance_and_bounds_probes():
    """#882 review: with a 2,190-token head near the 2,200 budget, sizing the next body prefix by
    the whole budget made the ratio ~1 and cost 158 tokenizations. The remaining body allowance
    finds a fitting prefix in a handful of probes while keeping the complete head."""
    from auryn.core.embeddings.documents import MAX_TOKENS

    calls = 0

    def counter(text: str) -> int:
        nonlocal calls
        calls += 1
        return (len(text) + 3) // 4  # ~4 chars/token, like ordinary code

    head_doc = "d" * 8_758
    head = "f\n" + head_doc
    assert (len(head) + 3) // 4 == 2_190
    doc = build_document(
        "Function", {"name": "f", "doc": head_doc, "source": "x" * 100_000},
        count_tokens=counter, max_tokens=MAX_TOKENS,
    )
    assert doc.startswith(head)                                 # complete fitting head preserved
    assert (len(doc) + 3) // 4 <= MAX_TOKENS
    assert calls <= 10                                          # bounded, was 158 with whole-budget ratio

    # A counter that never lets the body fit stops at the probe bound and returns the fitting head.
    from auryn.core.embeddings.documents import _MAX_TRIM_ATTEMPTS
    stuck_calls = 0

    def stuck_counter(text: str) -> int:
        nonlocal stuck_calls
        stuck_calls += 1
        return len(text) if text == "h" else MAX_TOKENS + 1

    stuck = build_document(
        "Function", {"name": "h", "source": "x" * 1_000},
        count_tokens=stuck_counter, max_tokens=MAX_TOKENS,
    )
    assert stuck == "h"
    assert stuck_calls <= 2 + _MAX_TRIM_ATTEMPTS               # full + head + bounded body probes


def test_token_truncation_does_not_assume_prefix_monotonicity():
    """#882 review: a merging tokenizer makes token counts non-monotonic in character-prefix length
    (`abc` is one token while `ab` is two). An over-budget prefix must not discard the longer head
    that fits, and the result must not depend on how long the rejected source tail is."""
    def merging_counter(text: str) -> int:
        vocab = ("abc", "a", "b", "c", "x")
        i = tokens = 0
        while i < len(text):
            for token in vocab:
                if text.startswith(token, i):
                    i += len(token)
                    tokens += 1
                    break
            else:
                i += 1
                tokens += 1
        return tokens

    assert merging_counter("abc") == 1
    assert merging_counter("ab") == 2  # the intermediate prefix is over budget while "abc" fits
    for source in ("x x", "x x x"):
        doc = build_document(
            "Function", {"name": "abc", "source": source},
            count_tokens=merging_counter, max_tokens=1,
        )
        assert doc == "abc"


def test_long_head_is_capped_by_tokens_even_with_a_body():
    counter = len
    doc = build_document(
        "Function", {"name": "f", "doc": "y" * (MAX_CHARS + 5_000), "source": "def f(): pass"},
        count_tokens=counter,
    )
    assert counter(doc) <= MAX_TOKENS
    assert doc.startswith("f\n")


def test_huge_source_is_tokenized_only_through_bounded_prefixes():
    """#882 review: `_assemble_tokens` must not join and tokenize an entire huge source before the
    token cap can apply. Both the head+body loop and the headless `_fit_tokens` path hand the
    tokenizer only bounded prefixes."""
    from auryn.core.embeddings.documents import MAX_TOKENS, _MAX_TOKENIZE_CHARS

    source = "x" * 200_000
    for base_props in ({"name": "f", "doc": "d"}, {"name": "", "doc": ""}):
        seen: list[int] = []

        def counter(text: str) -> int:
            seen.append(len(text))
            return (len(text) + 3) // 4  # ~4 chars/token

        doc = build_document(
            "Function", {**base_props, "source": source}, count_tokens=counter,
        )
        assert doc
        assert max(seen) <= _MAX_TOKENIZE_CHARS
        assert max(seen) < len(source)
        assert (len(doc) + 3) // 4 <= MAX_TOKENS


def test_estimate_tokens_maps_max_chars_to_max_tokens():
    assert estimate_tokens("") == 0
    assert estimate_tokens("x" * MAX_CHARS) == MAX_TOKENS
    assert estimate_tokens("x" * (MAX_CHARS + 1)) >= MAX_TOKENS


def test_lean_type_header_ignores_doc_comments_and_strings():
    from auryn.core.embeddings.documents import _declaration_header
    src = '/-- A structure that holds | values -/\n@[ext] inductive Box {α : Type} : Type where\n  | mk (x : α)'
    assert _declaration_header(src, lean=True) == "inductive Box {α : Type} : Type"
