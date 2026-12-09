"""The embedder's CPU cap (core/embeddings/embedder.py::embed_threads)."""

from __future__ import annotations

from auryn.core.embeddings.embedder import embed_threads


def test_no_cap_means_onnxruntime_default(monkeypatch):
    monkeypatch.delenv("AURYN_EMBED_THREADS", raising=False)
    monkeypatch.delenv("AURYN_PARSE_WORKERS", raising=False)
    assert embed_threads() is None


def test_the_ingest_workers_knob_caps_the_embedder_too(monkeypatch):
    monkeypatch.delenv("AURYN_EMBED_THREADS", raising=False)
    monkeypatch.setenv("AURYN_PARSE_WORKERS", "6")
    assert embed_threads() == 6


def test_an_explicit_embed_cap_wins_and_junk_is_ignored(monkeypatch):
    monkeypatch.setenv("AURYN_PARSE_WORKERS", "6")
    monkeypatch.setenv("AURYN_EMBED_THREADS", "2")
    assert embed_threads() == 2
    monkeypatch.setenv("AURYN_EMBED_THREADS", "lots")
    assert embed_threads() == 6
