"""A no-op resync does (almost) no database work (#928): pure post hooks and the lexical backfill are
skipped when nothing changed, the stale-language probe is an index seek scoped to this project, the
schema setup creates only what's missing, and the git-info purge doesn't write when there's nothing
to purge."""

from __future__ import annotations

import pytest
from auryn.core import registry
from auryn.core.graph_client import GraphWriter
from auryn.core.ingest import ingest_directory
from auryn.core.registry import GraphEnrichment


@pytest.fixture
def probes():
    """A pure and a non-pure hook that count their runs."""
    runs = {"pure": 0, "impure": 0}

    def make(kind):
        def run(writer, repo, target_sha):
            runs[kind] += 1
            return {"ran": runs[kind]}
        return run

    registry.register_graph_enrichment(GraphEnrichment("zz-pure-probe", make("pure"), order=998, pure=True))
    registry.register_graph_enrichment(GraphEnrichment("zz-impure-probe", make("impure"), order=999))
    try:
        yield runs
    finally:
        registry._ENRICHMENT_REGISTRY.pop("zz-pure-probe", None)
        registry._ENRICHMENT_REGISTRY.pop("zz-impure-probe", None)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "m.py").write_text("def foo():\n    return bar()\n\n\ndef bar():\n    return 1\n")
    return repo


def _ingest(writer, repo, **kw):
    return ingest_directory(writer, str(repo), project_name="p", deep="off", auto_install=False, **kw)


def test_a_noop_resync_skips_pure_hooks_until_something_changes(graph, tmp_path, probes, monkeypatch):
    writer, repo = GraphWriter(graph), _repo(tmp_path)

    _ingest(writer, repo)
    assert probes == {"pure": 1, "impure": 1}

    # Nothing changed: the pure hook is skipped, a hook that didn't declare itself pure still runs.
    rep = _ingest(writer, repo)
    assert probes == {"pure": 1, "impure": 2}
    assert "zz-pure-probe" not in rep.enrichments

    # A source change (even uncommitted -- this isn't a git repo at all) re-runs everything.
    (repo / "m.py").write_text("def foo():\n    return 2\n")
    _ingest(writer, repo)
    assert probes == {"pure": 2, "impure": 3}
    _ingest(writer, repo)
    assert probes["pure"] == 2  # ...and the next no-op skips again

    # Another writer changing the graph (another repo's ingest, an importer) re-runs it: a pure hook
    # may read across repos.
    graph.query("CREATE (:Function {id: 'other://x', name: 'x'})")
    _ingest(writer, repo)
    assert probes["pure"] == 3

    # Explicitly asking for hooks always runs them.
    _ingest(writer, repo, enrichment_only=("zz-pure-probe",))
    assert probes["pure"] == 4
    monkeypatch.setenv("AURYN_FORCE_HOOKS", "1")
    _ingest(writer, repo)
    assert probes["pure"] == 5


def test_a_pure_hook_reruns_when_a_setting_it_reads_changes(graph, tmp_path, monkeypatch):
    runs = []
    registry.register_graph_enrichment(GraphEnrichment(
        "zz-env-probe", lambda writer, repo, sha: runs.append(1), order=998, pure=True, env=("ZZ_PROBE_MODE",)))
    try:
        monkeypatch.delenv("ZZ_PROBE_MODE", raising=False)
        writer, repo = GraphWriter(graph), _repo(tmp_path)
        _ingest(writer, repo)
        _ingest(writer, repo)
        assert len(runs) == 1  # nothing changed: skipped
        monkeypatch.setenv("ZZ_PROBE_MODE", "all")
        _ingest(writer, repo)
        assert len(runs) == 2  # same source, another setting: re-run
        _ingest(writer, repo)
        assert len(runs) == 2
        monkeypatch.delenv("ZZ_PROBE_MODE")
        _ingest(writer, repo)
        assert len(runs) == 3  # and back
    finally:
        registry._ENRICHMENT_REGISTRY.pop("zz-env-probe", None)


def test_a_failed_hook_is_retried_by_the_next_noop(graph, tmp_path, probes):
    writer, repo = GraphWriter(graph), _repo(tmp_path)
    fail = {"on": True}

    def flaky(writer, repo, target_sha):
        if fail["on"]:
            raise RuntimeError("boom")
        return {"ok": True}

    registry.register_graph_enrichment(GraphEnrichment("zz-flaky", flaky, order=997, pure=True))
    try:
        rep = _ingest(writer, repo)
        assert "error" in rep.enrichments["zz-flaky"]
        fail["on"] = False
        rep = _ingest(writer, repo)  # nothing changed, but the last pass didn't complete: no skip
        assert rep.enrichments["zz-flaky"] == {"ok": True}
        assert probes["pure"] == 2
    finally:
        registry._ENRICHMENT_REGISTRY.pop("zz-flaky", None)


def test_another_projects_nodes_dont_trigger_this_projects_cleanup(graph, tmp_path):
    # Another repo's C++ subgraph in the same graph used to make every Python-only sync of this one
    # import and run the C++ engine "to clean up" (and the probe scanned every node to find it).
    graph.query("CREATE (:Project {id: 'cpp://other', name: 'other'})")
    rep = _ingest(GraphWriter(graph), _repo(tmp_path))
    assert "cpp" not in {r.language for r in rep.languages}


def test_setup_schema_creates_only_what_is_missing(graph):
    from auryn.ingestors.python.schema import NODE_SCHEMAS

    writer = GraphWriter(graph)
    graph.query("CREATE (:Bootstrap {id: 'b'})")  # a graph key, so the catalog can be read
    writer.setup_schema(NODE_SCHEMAS)
    calls = []
    writer._create_range_index = lambda *a: calls.append(("range", a))
    writer._create_unique_constraint = lambda *a: calls.append(("unique", a))
    writer.setup_schema(NODE_SCHEMAS)
    assert calls == []  # everything exists: no rejected "already exists" round trips


def test_git_info_purge_does_not_write_when_there_is_nothing_to_purge(graph):
    from auryn.core.git_info import purge_git_info

    writer = GraphWriter(graph)
    graph.query("CREATE (:Bootstrap {id: 'b'})")
    writes = []
    real = writer.query
    writer.query = lambda *a, **kw: (writes.append(a[0]), real(*a, **kw))[1]
    assert purge_git_info(writer) == 0
    assert writes == []


def test_a_pure_hook_after_a_non_pure_one_still_runs(graph, tmp_path, probes):
    # A non-pure hook may change what a later pure hook reads, so from there on nothing is skipped.
    writer, repo = GraphWriter(graph), _repo(tmp_path)
    late = {"n": 0}

    def run(writer, repo, target_sha):
        late["n"] += 1

    registry.register_graph_enrichment(GraphEnrichment("zzz-late-pure", run, order=1000, pure=True))
    try:
        _ingest(writer, repo)
        _ingest(writer, repo)
        assert probes["pure"] == 1      # before the non-pure hook: skipped
        assert late["n"] == 2           # after it: run
    finally:
        registry._ENRICHMENT_REGISTRY.pop("zzz-late-pure", None)


def test_the_stamp_covers_the_source_filter_and_the_hooks_code(graph, tmp_path, probes, monkeypatch):
    from auryn.core import ingest

    writer, repo = GraphWriter(graph), _repo(tmp_path)
    (repo / "api.proto").write_text("syntax = \"proto3\";\n")
    _ingest(writer, repo)
    _ingest(writer, repo, exclude_suffixes=(".proto",))  # what the hooks' file listings see changed
    assert probes["pure"] == 2
    monkeypatch.setattr(ingest, "_module_digest", lambda fn: "edited")  # e.g. a local hook was edited
    _ingest(writer, repo, exclude_suffixes=(".proto",))
    assert probes["pure"] == 3


def test_an_incomplete_pass_is_not_stamped(graph, tmp_path, probes, monkeypatch):
    from auryn.core import ingest

    writer, repo = GraphWriter(graph), _repo(tmp_path)
    with monkeypatch.context() as patch:  # (undo() would also drop conftest's isolated AURYN_HOME)
        patch.setattr(ingest, "_build_lexical_index_safely", lambda w: False)  # index not confirmed
        _ingest(writer, repo)
        _ingest(writer, repo)
        assert probes["pure"] == 2

    # A dropped index (here: the lexical one) changes the catalog, so the next sync rebuilds it.
    _ingest(writer, repo)
    _ingest(writer, repo)
    assert probes["pure"] == 3
    for label, prop in graph.query("CALL db.indexes() YIELD label, properties, types "
                                   "UNWIND properties AS p WITH label, p, types "
                                   "WHERE 'FULLTEXT' IN types[p] RETURN label, p").result_set:
        graph.query(f"CALL db.idx.fulltext.drop('{label}')")
        break
    else:
        pytest.skip("no full-text index to drop")
    _ingest(writer, repo)
    assert probes["pure"] == 4


def test_force_hooks_flag_is_process_local(graph, tmp_path, probes, monkeypatch):
    import os

    from auryn.core import ingest

    from auryn import cli

    writer, repo = GraphWriter(graph), _repo(tmp_path)
    _ingest(writer, repo)
    monkeypatch.setattr(ingest, "FORCE_HOOKS", False)  # restored after the test
    monkeypatch.delenv("AURYN_FORCE_HOOKS", raising=False)
    cli._set_force_hooks(None, None, True)  # what --force-hooks does
    assert ingest.FORCE_HOOKS
    _ingest(writer, repo)
    assert probes["pure"] == 2
    assert "AURYN_FORCE_HOOKS" not in os.environ  # nothing a spawned daemon would inherit


@pytest.mark.parametrize("status", ["background", "error"])
def test_pending_or_failed_deep_work_is_never_a_noop(graph, tmp_path, probes, monkeypatch, status):
    from auryn.core import ingest

    writer, repo = GraphWriter(graph), _repo(tmp_path)
    _ingest(writer, repo)
    monkeypatch.setattr(ingest, "_run_deep_phase", lambda *a, **kw: ({}, {"python": status}))
    _ingest(writer, repo)
    _ingest(writer, repo)
    assert probes["pure"] == 3  # nor stamped: still re-run on the next sync


@pytest.mark.parametrize("module", ["auryn.ingestors.orm.stitch", "auryn.ingestors.docker.stitch"])
def test_a_hook_reports_a_db_failure_instead_of_an_empty_result(module):
    # An empty result would be stamped as a success and never retried by a no-op.
    import importlib

    stitch = importlib.import_module(module).stitch

    class Failing:
        def __init__(self, msg):
            self.msg = msg

        def ro_query(self, *a, **kw):
            raise RuntimeError(self.msg)

    assert stitch(Failing("ERR operation on empty key")) is None
    with pytest.raises(RuntimeError, match="connection reset"):
        stitch(Failing("connection reset"))


def test_a_queued_async_deep_pass_is_not_stamped(graph, tmp_path, probes, monkeypatch):
    # The daemon's replay records the stamp after the deep pass; until then each sync re-runs hooks.
    from auryn.core import ingest

    writer, repo = GraphWriter(graph), _repo(tmp_path)
    monkeypatch.setattr(ingest, "_run_deep_phase", lambda *a, **kw: ({}, {"python": "async"}))
    _ingest(writer, repo)
    _ingest(writer, repo)
    assert probes["pure"] == 2


def test_the_dependency_policy_is_part_of_the_stamp(graph, tmp_path, probes, monkeypatch):
    writer, repo = GraphWriter(graph), _repo(tmp_path)
    monkeypatch.setenv("AURYN_INGEST_DEPS", "0")
    _ingest(writer, repo)
    monkeypatch.setenv("AURYN_INGEST_DEPS", "1")  # vendored files become visible to the hooks
    _ingest(writer, repo)
    assert probes["pure"] == 2


def test_an_unhashable_pure_hook_callable_is_fine(graph, tmp_path):
    from dataclasses import dataclass

    @dataclass
    class Hook:  # eq=True, not frozen: unhashable
        n: int = 0

        def __call__(self, writer, repo, target_sha):
            self.n += 1

    hook = Hook()
    registry.register_graph_enrichment(GraphEnrichment("zz-unhashable", hook, order=996, pure=True))
    try:
        writer, repo = GraphWriter(graph), _repo(tmp_path)
        _ingest(writer, repo)
        _ingest(writer, repo)
        assert hook.n == 1
    finally:
        registry._ENRICHMENT_REGISTRY.pop("zz-unhashable", None)


def test_a_callable_objects_digest_follows_its_class_module():
    from auryn.core.ingest import _module_digest

    class Hook:
        def __call__(self, *a):
            pass

    assert _module_digest(Hook()) == _module_digest(test_a_callable_objects_digest_follows_its_class_module) != ""


def test_stale_stamps_are_pruned(graph, tmp_path, probes):
    import os
    import time

    from auryn.core.home import run_dir

    stamps = run_dir() / "hook-stamps"
    stamps.mkdir(parents=True, exist_ok=True)
    old, fresh = stamps / "old", stamps / "fresh"
    old.write_text("x"); fresh.write_text("x")
    month_ago = time.time() - 31 * 86400
    os.utime(old, (month_ago, month_ago))
    _ingest(GraphWriter(graph), _repo(tmp_path))
    assert not old.exists() and fresh.exists()
