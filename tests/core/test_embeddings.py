"""Unit tests for the embeddings foundation: the embedder abstraction and the document
assembler. No fastembed model is downloaded -- the FastEmbedEmbedder test injects a fake model
so only the vector-shaping/plumbing logic is exercised.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from auryn.core import plugins
from auryn.core.embeddings import build_document, get_embedder, known_dim
from auryn.core.embeddings import embedder as embedder_mod
from auryn.core.embeddings.documents import MAX_CHARS, is_embeddable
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


def test_the_model_is_kept_in_auryns_cache_folder(monkeypatch, tmp_path):
    """Regression: the model went to the system's temp folder, fastembed's default. macOS deletes a file
    there after 3 days without use, so the model was downloaded again and again. The user's own
    FASTEMBED_CACHE_PATH still wins."""
    folders = []

    class _FakeFastembed:
        @staticmethod
        def TextEmbedding(model_name, cache_dir=None):
            if cache_dir is None:  # as fastembed picks it (define_cache_dir)
                cache_dir = os.environ.get("FASTEMBED_CACHE_PATH", Path(tempfile.gettempdir()) / "fastembed_cache")
            folders.append(Path(cache_dir))
            return _FakeModel()

    monkeypatch.setattr(plugins, "ensure_importable", lambda *a, **k: _FakeFastembed)
    monkeypatch.setenv("AURYN_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    FastEmbedEmbedder().embed(["a"])
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "mine"))
    FastEmbedEmbedder().embed(["a"])
    assert folders == [tmp_path / "cache" / "models", tmp_path / "mine"]


def test_loading_the_model_does_not_need_git():
    """`auryn embed` works on a machine without git, where GitPython doesn't import."""
    code = ("import sys, types; from auryn.core.embeddings.embedder import FastEmbedEmbedder;"
            "sys.modules['fastembed'] = types.SimpleNamespace(TextEmbedding=lambda **kwargs: None);"
            "FastEmbedEmbedder()._ensure_model(); assert 'git' not in sys.modules")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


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


def test_lean_type_header_ignores_doc_comments_and_strings():
    from auryn.core.embeddings.documents import _declaration_header
    src = '/-- A structure that holds | values -/\n@[ext] inductive Box {α : Type} : Type where\n  | mk (x : α)'
    assert _declaration_header(src, lean=True) == "inductive Box {α : Type} : Type"
