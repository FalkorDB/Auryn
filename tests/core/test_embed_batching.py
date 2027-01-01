"""Memory-aware embedding batching (issues #835, #882). fastembed pads a batch to its longest
document and transformer attention costs batch*heads*L^2, so a fixed 128-count batch could allocate
hundreds of GB when one long function body lands in it. `_memory_aware_batches` bounds
len(batch)*longest_tokens^2 -- token-exact when the embedder exposes its tokenizer -- and
`_embed_batch` halves on an allocation failure. Pure logic -- no DB, no model download."""

from __future__ import annotations

import pytest

from auryn.core.embeddings import worker
from auryn.core.embeddings.documents import MAX_CHARS, MAX_TOKENS


def _docs(specs):
    # specs: list of (id, token_len) -> the (kind, id, doc, fingerprint, tokens) tuple shape the worker uses
    return [("Function", i, "x" * n, None, n) for i, n in specs]


def test_memory_aware_batches_caps_the_window_per_batch():
    budget = 500_000_000  # 5e8
    docs = _docs([(f"s{i}", 100) for i in range(50)] + [("long", 10_000)])

    batches = list(worker._memory_aware_batches(docs, token_budget=budget, max_count=128))

    for b in batches:
        longest = max(worker._doc_tokens(d) for d in b)
        assert len(b) * longest * longest <= budget            # every batch stays under the window cap
    assert sorted(d[1] for b in batches for d in b) == sorted(d[1] for d in docs)  # all docs, once each
    long_batch = next(b for b in batches if any(d[1] == "long" for d in b))
    assert len(long_batch) * 10_000 * 10_000 <= budget         # the long doc isn't padded with the 50 shorts


def test_memory_aware_batches_bounds_by_tokens_not_characters():
    """A dense CJK document and a Latin document of the SAME char length have very different token
    lengths; the batcher must keep the dense one from padding a short one into a huge batch (#882)."""
    budget = MAX_TOKENS * MAX_TOKENS
    latin = ("Function", "latin", "x" * 4_000, None, 400)       # 4k chars, few tokens
    dense = ("Function", "dense", "中" * 4_000, None, 2_000)    # same 4k chars, 5x tokens

    batches = list(worker._memory_aware_batches([latin, dense], token_budget=budget, max_count=128))

    for b in batches:
        longest = max(worker._doc_tokens(d) for d in b)
        assert len(b) * longest * longest <= budget
    assert sorted(d[1] for b in batches for d in b) == ["dense", "latin"]
    # chars alone (2 * 4000^2 = 32M) would have fit the old token-blind budget; token-exact must split.
    assert len(batches) == 2


def test_memory_aware_batches_respects_the_count_cap():
    docs = _docs([(f"s{i}", 10) for i in range(300)])           # tiny docs -> budget allows many
    batches = list(worker._memory_aware_batches(docs, token_budget=10**12, max_count=128))
    assert all(len(b) <= 128 for b in batches)
    assert sum(len(b) for b in batches) == 300


def test_single_longest_document_fits_a_batch_alone():
    docs = _docs([("big", MAX_TOKENS)])
    batches = list(worker._memory_aware_batches(docs, token_budget=worker._batch_token_budget(), max_count=128))
    assert batches == [docs]                                    # default budget >= MAX_TOKENS**2


def test_batch_token_budget_tracks_one_longest_document(monkeypatch):
    """#855/#882: the default budget is MAX_TOKENS**2, so a whole batch never costs more memory than
    one longest document (peak ~= baseline + single-document attention) rather than ~6x it."""
    monkeypatch.delenv("AURYN_EMBED_BATCH_BUDGET", raising=False)
    monkeypatch.delenv("AURYN_EMBED_BATCH_TOKEN_BUDGET", raising=False)
    assert worker._batch_token_budget() == MAX_TOKENS * MAX_TOKENS
    # a legacy char^2 override below the old MAX_CHARS**2 floor clamps to the token floor
    monkeypatch.setenv("AURYN_EMBED_BATCH_BUDGET", "1000")
    assert worker._batch_token_budget() == MAX_TOKENS * MAX_TOKENS
    # a larger legacy override is converted from char^2 to token^2 at the MAX_CHARS/MAX_TOKENS scale
    monkeypatch.setenv("AURYN_EMBED_BATCH_BUDGET", str(4 * MAX_CHARS * MAX_CHARS))
    assert worker._batch_token_budget() == 4 * MAX_TOKENS * MAX_TOKENS
    # an explicit token^2 override is honored directly and takes precedence over the legacy variable
    monkeypatch.setenv("AURYN_EMBED_BATCH_TOKEN_BUDGET", str(2 * MAX_TOKENS * MAX_TOKENS))
    assert worker._batch_token_budget() == 2 * MAX_TOKENS * MAX_TOKENS
    # a token^2 override below one document's window clamps up to the floor
    monkeypatch.setenv("AURYN_EMBED_BATCH_TOKEN_BUDGET", "1000")
    assert worker._batch_token_budget() == MAX_TOKENS * MAX_TOKENS


def test_legacy_char_budget_override_keeps_the_prior_batch_ceiling(monkeypatch):
    """A configured AURYN_EMBED_BATCH_BUDGET=MAX_CHARS**2 still bounds a batch like one longest
    legacy char document: 4,000-char / 1,100-token docs batch 4 at a time, not 52."""
    monkeypatch.delenv("AURYN_EMBED_BATCH_TOKEN_BUDGET", raising=False)
    monkeypatch.setenv("AURYN_EMBED_BATCH_BUDGET", str(MAX_CHARS * MAX_CHARS))
    docs = [("Function", str(i), "x" * 4_000, None, 1_100) for i in range(10)]
    batches = list(worker._memory_aware_batches(
        docs, token_budget=worker._batch_token_budget(), max_count=128))
    assert [len(b) for b in batches] == [4, 4, 2]


def test_token_counter_uses_the_embedder_tokenizer():
    class _WithTokenizer:
        def count_tokens(self, text):
            return len(text.split())

    class _WithoutTokenizer:
        pass

    class _TokenizerUnavailable:
        def count_tokens(self, text):
            return None

    count = worker._token_counter(_WithTokenizer())
    assert count("one two three") == 3
    # no tokenizer, or a None answer (older fastembed) -> no counter: documents keep the char cap
    for emb in (_WithoutTokenizer(), _TokenizerUnavailable()):
        assert worker._token_counter(emb) is None


def test_embed_batch_halves_on_allocation_failure_and_preserves_order():
    class _FlakyEmbedder:
        def __init__(self):
            self.calls = []

        def embed(self, texts):
            self.calls.append(len(texts))
            if len(texts) > 2:
                raise MemoryError("onnxruntime failed to allocate")
            return [[float(len(t))] for t in texts]

    emb = _FlakyEmbedder()
    docs = _docs([(f"d{i}", i + 1) for i in range(5)])          # lengths 1..5

    vectors = worker._embed_batch(emb, docs)

    assert vectors == [[1.0], [2.0], [3.0], [4.0], [5.0]]       # all embedded, original order preserved
    assert emb.calls[0] == 5 and len(emb.calls) > 1            # tried the full batch, then halved and retried
    assert min(emb.calls) <= 2                                  # some retry succeeded at a small-enough size


def test_embed_batch_reraises_at_single_doc_and_on_programming_errors():
    class _AlwaysOOM:
        def embed(self, texts):
            raise MemoryError("nope")

    with pytest.raises(MemoryError):
        worker._embed_batch(_AlwaysOOM(), _docs([("d", 5)]))    # one doc can't be halved -> re-raise

    class _Buggy:
        def embed(self, texts):
            raise TypeError("a real bug, not memory")

    with pytest.raises(TypeError):
        worker._embed_batch(_Buggy(), _docs([("a", 1), ("b", 2)]))  # programming error is not retried

    # An ImportError (fastembed's lazy install failing) must NOT be retried by halving -- a smaller
    # batch can't fix that, and halving would repeat the failing install log2(batch) times.
    class _ImportFails:
        def __init__(self):
            self.calls = 0

        def embed(self, texts):
            self.calls += 1
            raise ImportError("fastembed not installed")

    emb = _ImportFails()
    with pytest.raises(ImportError):
        worker._embed_batch(emb, _docs([(f"d{i}", 10) for i in range(8)]))
    assert emb.calls == 1                                        # propagated immediately, no halving


def test_embed_graph_builds_and_batches_documents_by_real_tokens(monkeypatch):
    """End-to-end worker wiring: dense documents are trimmed and batched by the embedder's own
    token count (not chars), without needing a DB or model download."""
    from auryn.core.embeddings import worker as embed_worker

    class _TokenEmbedder:
        model_id = "token-test"
        dim = 3

        def __init__(self):
            self.batches: list[list[int]] = []

        def count_tokens(self, text):
            return len(text)  # 1 token/char, the dense-CJK worst case

        def embed(self, texts):
            self.batches.append([len(t) for t in texts])
            return [[1.0, 2.0, 3.0] for _ in texts]

    class _Writer:
        SHARED_EMBEDDING_LABEL = "Embeddable"
        EMBEDDING_PROPERTY = "embedding"
        FULLTEXT_PROPERTIES = ("name", "doc")

        def recorded_embed_models(self):
            return set()

        def vector_index_dim(self):
            return None

        def stored_vector_dim(self):
            return 0

        def stamp_embed_model(self, model_id):
            pass

        def write_embeddings(self, rows, member_revisions=None):
            return len(rows)

        def create_vector_index(self, *args):
            pass

        def create_fulltext_index(self, *args):
            pass

        def await_indexes(self, *args):
            return True

    pending = [
        ("Function", f"dense{i}", {"name": f"f{i}", "doc": "", "source": "中" * 5_000,
                                   "_fingerprint": None, "_embedding_member_rev": 0})
        for i in range(2)
    ] + [
        ("Function", f"short{i}", {"name": f"s{i}", "doc": "", "source": "short",
                                   "_fingerprint": None, "_embedding_member_rev": 0})
        for i in range(3)
    ]
    monkeypatch.setattr(embed_worker, "_scan_pending", lambda writer, labels: pending)
    monkeypatch.setattr(embed_worker, "_scan_pending_containers", lambda writer, labels: [])
    monkeypatch.setattr(embed_worker, "_gather_type_members", lambda writer, items: {})
    monkeypatch.setattr(embed_worker, "_gather_container_members", lambda writer, items: {})

    emb = _TokenEmbedder()
    stats = embed_worker.embed_graph(_Writer(), emb)

    assert stats.scanned == stats.embedded == 5
    embedded_docs = [size for batch in emb.batches for size in batch]
    assert len(embedded_docs) == 5
    # Every dense doc was trimmed to the token cap instead of being embedded at 5,000+ chars/tokens.
    assert max(embedded_docs) <= MAX_TOKENS + 4
    # The two dense docs each take a full batch alone; the three short docs share one batch.
    assert sorted(len(b) for b in emb.batches) == [1, 1, 3]


def test_embedder_without_tokenizer_keeps_the_character_cap(monkeypatch):
    """An embedder with no local tokenizer (an HTTP API) embeds exactly the char-capped document it
    did before token budgeting, so its vectors for unchanged content don't change (#882)."""
    from auryn.core.embeddings import build_document
    from auryn.core.embeddings import worker as embed_worker

    class _HttpLike:
        model_id = "http-test"
        dim = 3

        def __init__(self):
            self.texts: list[str] = []

        def embed(self, texts):
            self.texts.extend(texts)
            return [[1.0, 2.0, 3.0] for _ in texts]

    class _Writer:
        SHARED_EMBEDDING_LABEL = "Embeddable"
        EMBEDDING_PROPERTY = "embedding"
        FULLTEXT_PROPERTIES = ("name", "doc")

        def recorded_embed_models(self):
            return set()

        def vector_index_dim(self):
            return None

        def stored_vector_dim(self):
            return 0

        def stamp_embed_model(self, model_id):
            pass

        def write_embeddings(self, rows, member_revisions=None):
            return len(rows)

        def create_vector_index(self, *args):
            pass

        def create_fulltext_index(self, *args):
            pass

        def await_indexes(self, *args):
            return True

    props = {"name": "f", "doc": "d", "source": "x = 1  # pad\n" * 1_000,
             "_fingerprint": None, "_embedding_member_rev": 0}
    monkeypatch.setattr(embed_worker, "_scan_pending", lambda writer, labels: [("Function", "f", props)])
    monkeypatch.setattr(embed_worker, "_scan_pending_containers", lambda writer, labels: [])
    monkeypatch.setattr(embed_worker, "_gather_type_members", lambda writer, items: {})
    monkeypatch.setattr(embed_worker, "_gather_container_members", lambda writer, items: {})

    emb = _HttpLike()
    embed_worker.embed_graph(_Writer(), emb)
    assert emb.texts == [build_document("Function", props, node_id="f")]
    assert len(emb.texts[0]) == MAX_CHARS


class _StubEmbeddingWriter:
    SHARED_EMBEDDING_LABEL = "Embeddable"
    EMBEDDING_PROPERTY = "embedding"
    FULLTEXT_PROPERTIES = ("name", "doc")

    def recorded_embed_models(self):
        return set()

    def vector_index_dim(self):
        return None

    def stored_vector_dim(self):
        return 0

    def stamp_embed_model(self, model_id):
        pass

    def write_embeddings(self, rows, member_revisions=None):
        return len(rows)

    def create_vector_index(self, *args):
        pass

    def create_fulltext_index(self, *args):
        pass

    def await_indexes(self, *args):
        return True


def test_bare_containers_do_not_initialize_the_tokenizer(monkeypatch):
    """Only bare containers pending (no members, no doc) means there is no embedding work; the run
    must stay a no-op and never probe the embedder's tokenizer (which would load a local model)."""
    from auryn.core.embeddings import worker as embed_worker

    class _ExplodingEmbedder:
        model_id = "bare-container-test"
        dim = 3

        def count_tokens(self, text):
            raise ImportError("tokenizer setup should not run")

        def embed(self, texts):
            raise AssertionError("no documents should be embedded")

    containers = [
        ("File", "bare", {"name": "empty", "doc": "", "_fingerprint": None, "_embedding_member_rev": 0}),
        ("File", "blank", {"name": "blank-doc", "doc": "  \n", "_fingerprint": None,
                           "_embedding_member_rev": 0}),
    ]
    monkeypatch.setattr(embed_worker, "_scan_pending", lambda writer, labels: [])
    monkeypatch.setattr(embed_worker, "_scan_pending_containers", lambda writer, labels: containers)
    monkeypatch.setattr(embed_worker, "_gather_type_members", lambda writer, items: {})
    monkeypatch.setattr(embed_worker, "_gather_container_members", lambda writer, items: {})

    stats = embed_worker.embed_graph(_StubEmbeddingWriter(), _ExplodingEmbedder())

    assert stats.scanned == 2
    assert stats.embedded == 0


def test_eligible_containers_still_count_tokens_and_embed(monkeypatch):
    """Filtering bare containers must keep token counting for containers that do have a doc or
    member inventory."""
    from auryn.core.embeddings import worker as embed_worker

    class _CountingEmbedder:
        model_id = "container-token-test"
        dim = 3

        def __init__(self):
            self.token_calls = 0
            self.texts: list[str] = []

        def count_tokens(self, text):
            self.token_calls += 1
            return len(text.split())

        def embed(self, texts):
            self.texts.extend(texts)
            return [[1.0, 2.0, 3.0] for _ in texts]

    containers = [
        ("File", "bare", {"name": "empty", "doc": "", "_fingerprint": None, "_embedding_member_rev": 0}),
        ("File", "documented", {"name": "documented", "doc": "Has some documentation.",
                                "_fingerprint": None, "_embedding_member_rev": 0}),
    ]
    monkeypatch.setattr(embed_worker, "_scan_pending", lambda writer, labels: [])
    monkeypatch.setattr(embed_worker, "_scan_pending_containers", lambda writer, labels: containers)
    monkeypatch.setattr(embed_worker, "_gather_type_members", lambda writer, items: {})
    monkeypatch.setattr(embed_worker, "_gather_container_members", lambda writer, items: {})

    emb = _CountingEmbedder()
    stats = embed_worker.embed_graph(_StubEmbeddingWriter(), emb)

    assert stats.embedded == 1
    assert emb.token_calls > 0
    assert emb.texts == ["documented\nHas some documentation."]
