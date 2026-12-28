"""`ingest_directory(defer_embed=True)` + `embed_after_ingest` (#910): a caller holding the per-repo
sync lock leaves the (possibly slow, inline) vector pass for after the lock -- WITHOUT changing the
embed mode every other part of the ingest reads."""

from __future__ import annotations

from auryn.core import ingest
from auryn.core.app_config import set_git_info_enabled
from auryn.core.graph_client import GraphWriter


def _tiny_repo(root):
    root.mkdir()
    (root / "a.py").write_text("def f():\n    return 1\n")
    return root


def test_defer_embed_skips_only_the_vector_pass(graph, tmp_path, monkeypatch):
    """The ingest still builds the lexical index but runs no vector pass; the git-info decision
    still sees the caller's real mode (an ad-hoc `--host` -> "inline" -> stay in-process, never a
    detached subprocess that would reconnect to the configured backend instead)."""
    root = _tiny_repo(tmp_path / "repo")
    seen = {}
    monkeypatch.setattr(ingest, "_maybe_embed",
                        lambda w, deep, embed=None, *, lexical=True: seen.setdefault("embed", []).append((embed, lexical)) or True)
    monkeypatch.setattr(ingest, "_spawn_git_info",
                        lambda sib, path, uri, *, detachable: seen.setdefault("detachable", detachable))
    set_git_info_enabled(True)
    try:
        ingest.ingest_directory(GraphWriter(graph), str(root), project_name="P", deep="off", embed="inline",
                                defer_embed=True, auto_install=False)
    finally:
        set_git_info_enabled(False)

    assert seen["embed"] == [("off", True)]   # lexical index only, no vector pass under the lock
    assert seen["detachable"] is False        # still the ad-hoc --host decision, as with embed="inline"


def test_defer_embed_keeps_the_mode_a_queued_deepen_replay_embeds_with(graph, tmp_path, monkeypatch):
    """With deep="async" the producer's embed mode is carried into the deepen request; the daemon's
    replay re-embeds the nodes the deep pass changes with it. Deferring the producer's own vector
    pass must not turn that replay's embedding off."""
    root = _tiny_repo(tmp_path / "repo")
    carried = []
    monkeypatch.setattr(ingest, "_run_deep_phase",
                        lambda *a, embed=None, **k: carried.append(embed) or ({}, {}))
    monkeypatch.setattr(ingest, "_maybe_embed", lambda *a, **k: True)

    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="P", deep="async", embed=None,
                            defer_embed=True, auto_install=False)

    assert carried and all(e is None for e in carried)  # the default mode, not "off"


def test_embed_after_ingest_runs_the_vector_pass_without_rebuilding_the_lexical_index(monkeypatch):
    calls = []
    monkeypatch.setattr(ingest, "_maybe_embed", lambda w, deep, embed=None, *, lexical=True: calls.append((deep, embed, lexical)))

    ingest.embed_after_ingest(object(), "inline", "inline")

    assert calls == [("inline", "inline", False)]
