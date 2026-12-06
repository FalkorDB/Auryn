"""A deep pass whose tool can't run records why on its Project (`deep_unavailable`), so
`auryn_status` can tell an agent (and its user) what is missing instead of having it poll for a
`depth="deep"` that never comes. The reason was only in the ingest log / deepen daemon log."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

_TESTS = Path(__file__).parent

# language -> (tool module, its first availability gate to break, exception class name, fixture dir)
_CASES = {
    "rust": ("auryn.ingestors.rust.rust_analyzer", "run_scip", "RustAnalyzerUnavailable",
             _TESTS / "rust" / "fixtures" / "raprobe_src"),
    "go": ("auryn.ingestors.go.scip_go", "ensure_tool", "ScipGoUnavailable",
           _TESTS / "go" / "fixtures" / "goprobe_src"),
    "java": ("auryn.ingestors.java.scip_java", "run_scip", "ScipJavaUnavailable",
             _TESTS / "java" / "fixtures" / "jprobe_src"),
    "cpp": ("auryn.ingestors.cpp.scip_clang", "_tool_command", "ScipClangUnavailable",
            _TESTS / "cpp" / "fixtures" / "cppprobe_src"),
    "typescript": ("auryn.ingestors.typescript.scip_typescript", "run_scip", "ScipTypescriptUnavailable",
                   _TESTS / "typescript" / "fixtures" / "tsprobe_src"),
    "csharp": ("auryn.ingestors.csharp.roslyn", "extract", "RoslynUnavailable", None),
}

_CSHARP_SRC = "namespace Demo { public class Greeter { public string Greet(string n) { return n; } } }\n"


@pytest.mark.parametrize("language", sorted(_CASES))
def test_unavailable_deep_tool_records_why_on_the_project(language, graph, monkeypatch, tmp_path):
    tool_module, attr, exc_name, src = _CASES[language]
    if src is None:
        src = tmp_path / "cs"
        src.mkdir()
        (src / "Greeter.cs").write_text(_CSHARP_SRC)
    tool = importlib.import_module(tool_module)
    why = f"forced: no {language} deep tool in this test"

    def _unavailable(*_args, **_kwargs):
        raise getattr(tool, exc_name)(why)

    monkeypatch.setattr(tool, attr, _unavailable)
    ingest.ingest_directory(GraphWriter(graph), str(src), project_name="why", deep="inline")

    rows = graph.ro_query(
        "MATCH (p:Project {name:'why'}) WHERE p.depth = 'fast' "
        "RETURN p.deep_unavailable, p.deep_unavailable_sha, p.commit_sha").result_set
    assert rows and rows[0][0] == why
    assert rows[0][1] and rows[0][1] == rows[0][2]  # stamped with the commit the deep pass was tried at


def test_a_standalone_roslyn_sync_on_a_fresh_graph_records_why(graph, monkeypatch, tmp_path):
    # No Project exists when Roslyn fails on a first sync; the tree-sitter fallback creates it, and the
    # reason must still land on it.
    import git
    from auryn.ingestors.csharp import roslyn
    from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync

    origin = tmp_path / "cs"
    origin.mkdir()
    (origin / "Greeter.cs").write_text(_CSHARP_SRC)
    repo = git.Repo.init(str(origin), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    repo.index.add(["Greeter.cs"])
    commit = repo.index.commit("init").hexsha

    def _unavailable(*_args, **_kwargs):
        raise roslyn.RoslynUnavailable("forced: no .NET SDK")

    monkeypatch.setattr(roslyn, "extract", _unavailable)
    sync(GraphWriter(graph), GitCSharpProjectConfig(repo_uri=str(origin), project_name="fresh"),
         ref=commit, cache_root=tmp_path / "cache", engine="roslyn")
    rows = graph.ro_query("MATCH (p:Project {name:'fresh'}) "
                          "RETURN p.depth, p.deep_unavailable, p.deep_unavailable_sha").result_set
    assert rows == [["fast", "forced: no .NET SDK", commit]]


def test_go_records_why_when_every_module_fails_to_index(graph, monkeypatch):
    # scip-go is installed but no module indexes (each failure is only logged per module): the project
    # stays fast for good, so the per-module errors are the reason.
    from auryn.ingestors.go import scip_go

    monkeypatch.setattr(scip_go, "ensure_tool", lambda *a, **k: None)

    def _module_fails(*_args, **_kwargs):
        raise scip_go.ScipGoUnavailable("go build failed: missing go.sum entry")

    monkeypatch.setattr(scip_go, "run_scip", _module_fails)
    ingest.ingest_directory(GraphWriter(graph), str(_CASES["go"][3]), project_name="gomods", deep="inline")
    rows = graph.ro_query("MATCH (p:Project {name:'gomods'}) WHERE p.depth = 'fast' "
                          "RETURN p.deep_unavailable, p.deep_unavailable_sha = p.commit_sha").result_set
    assert rows and "missing go.sum entry" in rows[0][0] and rows[0][1] is True


def test_go_records_why_when_only_some_modules_index(graph, monkeypatch):
    # One module indexes, another doesn't: the deep result is partial, so depth stays "fast" -- and
    # nothing re-runs the pass by itself, so the failing module's error must be the recorded reason.
    from auryn.core.scip_resolve import DeepCalls
    from auryn.ingestors.go import git_sync as go_sync, scip_go

    def _partial(_workdir, _modules, _locations, module_errors=None):
        module_errors.append("module svcb: go build failed: missing go.sum entry")
        return DeepCalls([], {}, {"covered"}, {"skipped_modules": 1, "resolved": 0, "external": 0})

    monkeypatch.setattr(scip_go, "ensure_tool", lambda *a, **k: None)
    monkeypatch.setattr(go_sync, "_deep_resolve_modules", _partial)
    ingest.ingest_directory(GraphWriter(graph), str(_CASES["go"][3]), project_name="gopart", deep="inline")
    rows = graph.ro_query("MATCH (p:Project {name:'gopart'}) "
                          "RETURN p.depth, p.deep_unavailable, p.deep_unavailable_sha = p.commit_sha").result_set
    assert rows and rows[0][0] == "fast" and rows[0][2] is True
    assert "partial" in rows[0][1] and "module svcb: go build failed" in rows[0][1]


def test_a_same_commit_retry_clears_the_old_reason_while_it_runs(graph, monkeypatch):
    # The note says: fix the tool, then re-index. Re-indexing the SAME commit short-circuits the fast
    # pass, so the Project keeps its commit -- and the old reason, stamped with that commit, would make
    # status say "fast is final, don't poll" while the retried deep pass is still running.
    from auryn.ingestors.rust import rust_analyzer

    src, writer = str(_CASES["rust"][3]), GraphWriter(graph)
    seen_while_running: list = []

    def _unavailable(why):
        def _run(*_args, **_kwargs):
            seen_while_running.append(graph.ro_query(
                "MATCH (p:Project {name:'retry'}) RETURN p.deep_unavailable").result_set[0][0])
            raise rust_analyzer.RustAnalyzerUnavailable(why)
        return _run

    monkeypatch.setattr(rust_analyzer, "run_scip", _unavailable("first: rust-analyzer missing"))
    ingest.ingest_directory(writer, src, project_name="retry", deep="inline")
    monkeypatch.setattr(rust_analyzer, "run_scip", _unavailable("second: still missing"))
    ingest.ingest_directory(writer, src, project_name="retry", deep="inline")

    assert seen_while_running == [None, None]  # no reason visible while either attempt runs
    rows = graph.ro_query("MATCH (p:Project {name:'retry'}) "
                          "RETURN p.deep_unavailable, p.deep_unavailable_sha = p.commit_sha").result_set
    assert rows == [["second: still missing", True]]  # the retry's own failure is what stays


def test_a_reason_write_failure_never_costs_the_fallback(graph, monkeypatch, caplog):
    # The reason is only a status hint: a write that raises is logged, and the fast graph still lands.
    from auryn.ingestors.rust import rust_analyzer

    def _boom(*_args, **_kwargs):
        raise RuntimeError("write failed")

    def _unavailable(*_args, **_kwargs):
        raise rust_analyzer.RustAnalyzerUnavailable("forced")

    monkeypatch.setattr(GraphWriter, "record_deep_unavailable", _boom)
    monkeypatch.setattr(rust_analyzer, "run_scip", _unavailable)
    ingest.ingest_directory(GraphWriter(graph), str(_CASES["rust"][3]), project_name="boom", deep="inline")
    rows = graph.ro_query("MATCH (p:Project {name:'boom'}) RETURN p.depth").result_set
    assert rows == [["fast"]]
    assert not [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("Could not record why the deep pass" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("language", sorted(_CASES))
def test_an_older_core_without_the_recorder_still_falls_back(language, graph, monkeypatch, tmp_path, caplog):
    # A plugin-only upgrade can leave an auryn-core whose GraphWriter has no record_deep_unavailable.
    # The reason is only a status hint, so its absence must never cost the tree-sitter fallback.
    monkeypatch.delattr(GraphWriter, "record_deep_unavailable")
    tool_module, attr, exc_name, src = _CASES[language]
    if src is None:
        src = tmp_path / "cs"
        src.mkdir()
        (src / "Greeter.cs").write_text(_CSHARP_SRC)
    tool = importlib.import_module(tool_module)

    def _unavailable(*_args, **_kwargs):
        raise getattr(tool, exc_name)("forced: no deep tool")

    monkeypatch.setattr(tool, attr, _unavailable)
    ingest.ingest_directory(GraphWriter(graph), str(src), project_name="old", deep="inline")
    rows = graph.ro_query("MATCH (p:Project {name:'old'}) RETURN p.depth, p.deep_unavailable").result_set
    assert rows == [["fast", None]]
    # ingest logs and swallows a deep-phase exception, so the graph alone can't show the crash.
    assert not [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]


def test_a_standalone_roslyn_sync_with_an_older_core_still_falls_back(graph, monkeypatch, tmp_path):
    # The csharp standalone sync records before its fallback, so an AttributeError there would skip it.
    import git
    from auryn.ingestors.csharp import roslyn
    from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync

    monkeypatch.delattr(GraphWriter, "record_deep_unavailable")
    origin = tmp_path / "cs"
    origin.mkdir()
    (origin / "Greeter.cs").write_text(_CSHARP_SRC)
    repo = git.Repo.init(str(origin), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    repo.index.add(["Greeter.cs"])
    commit = repo.index.commit("init").hexsha

    def _unavailable(*_args, **_kwargs):
        raise roslyn.RoslynUnavailable("forced: no .NET SDK")

    monkeypatch.setattr(roslyn, "extract", _unavailable)
    sync(GraphWriter(graph), GitCSharpProjectConfig(repo_uri=str(origin), project_name="oldcs"),
         ref=commit, cache_root=tmp_path / "cache", engine="roslyn")
    rows = graph.ro_query("MATCH (p:Project {name:'oldcs'}) RETURN p.depth, p.commit_sha").result_set
    assert rows == [["fast", commit]]


def test_a_deep_attempt_clears_only_the_projects_it_deepens(graph):
    # Rust and Go share the project name, but only Rust is deepened this run (say Go's fast pass failed):
    # Go's reason at this commit still holds and must survive; so must a reason at another commit.
    from auryn.core.registry import GitLanguage, LanguageIngestResult

    graph.query(
        "CREATE (:Project {id:'rust://dual', name:'dual', depth:'fast', commit_sha:'a1', "
        "deep_unavailable:'rust-analyzer missing', deep_unavailable_sha:'a1'}), "
        "(:Project {id:'go://dual', name:'dual', depth:'fast', commit_sha:'a1', "
        "deep_unavailable:'scip-go missing', deep_unavailable_sha:'a1'}), "
        "(:Project {id:'java://dual', name:'dual', depth:'fast', commit_sha:'b2', "
        "deep_unavailable:'scip-java missing', deep_unavailable_sha:'b2'})")
    rust = GitLanguage("rust", (".rs",), frozenset(), sync=lambda *a, **k: LanguageIngestResult(),
                       deep_sync=lambda *a, **k: LanguageIngestResult())
    java = GitLanguage("java", (".java",), frozenset(), sync=lambda *a, **k: LanguageIngestResult(),
                       deep_sync=lambda *a, **k: LanguageIngestResult())
    ingest._run_deep_phase(GraphWriter(graph), None, "a1", [rust, java], "inline", "uri", "dual", None, None, None)
    rows = graph.ro_query("MATCH (p:Project) RETURN p.id, p.deep_unavailable ORDER BY p.id").result_set
    assert rows == [["go://dual", "scip-go missing"], ["java://dual", "scip-java missing"], ["rust://dual", None]]


def test_a_standalone_roslyn_retry_at_the_same_commit_clears_the_old_reason(graph, monkeypatch, tmp_path):
    # A standalone C# sync doesn't go through core's deep phase, so it clears for itself: while the
    # retried Roslyn pass runs, the last attempt's reason must not be on the Project.
    import git
    from auryn.ingestors.csharp import roslyn
    from auryn.ingestors.csharp.git_sync import GitCSharpProjectConfig, sync

    origin = tmp_path / "cs"
    origin.mkdir()
    (origin / "Greeter.cs").write_text(_CSHARP_SRC)
    repo = git.Repo.init(str(origin), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    repo.index.add(["Greeter.cs"])
    commit = repo.index.commit("init").hexsha
    seen_while_running: list = []

    def _unavailable(why):
        def _extract(*_args, **_kwargs):
            rows = graph.ro_query("MATCH (p:Project {name:'csretry'}) RETURN p.deep_unavailable").result_set
            seen_while_running.append(rows[0][0] if rows else None)
            raise roslyn.RoslynUnavailable(why)
        return _extract

    config = GitCSharpProjectConfig(repo_uri=str(origin), project_name="csretry")
    for why in ("first: no .NET SDK", "second: still no .NET SDK"):
        monkeypatch.setattr(roslyn, "extract", _unavailable(why))
        sync(GraphWriter(graph), config, ref=commit, cache_root=tmp_path / "cache", engine="roslyn")

    assert seen_while_running == [None, None]
    rows = graph.ro_query("MATCH (p:Project {name:'csretry'}) "
                          "RETURN p.depth, p.deep_unavailable, p.deep_unavailable_sha").result_set
    assert rows == [["fast", "second: still no .NET SDK", commit]]
