"""A deep pass whose tool can't run leaves the fast graph at the same commit alone.

The fallback for an unavailable deep tool is the tree-sitter pass, and when the graph already IS
that pass at this commit (Project `depth="fast"`, same `commit_sha`) recomputing it changes nothing
-- yet it re-parsed and re-diffed the whole project and rewrote every `extern://` placeholder (they
sit outside the project's id prefix, so the delta always counts them new) on every resync of a
machine without the tool. Each language's case: ingest fast, then run the deep phase with the tool
forced unavailable, and require that it never reaches the writer's delta."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

_TESTS = Path(__file__).parent

# language -> (tool module, attribute to break, exception class name, fixture dir)
_CASES = {
    "rust": ("auryn.ingestors.rust.rust_analyzer", "run_scip", "RustAnalyzerUnavailable",
             _TESTS / "rust" / "fixtures" / "raprobe_src"),
    "go": ("auryn.ingestors.go.scip_go", "run_scip", "ScipGoUnavailable",
           _TESTS / "go" / "fixtures" / "goprobe_src"),
    "java": ("auryn.ingestors.java.scip_java", "run_scip", "ScipJavaUnavailable",
             _TESTS / "java" / "fixtures" / "jprobe_src"),
    "cpp": ("auryn.ingestors.cpp.scip_clang", "run_scip", "ScipClangUnavailable",
            _TESTS / "cpp" / "fixtures" / "cppprobe_src"),
    "typescript": ("auryn.ingestors.typescript.scip_typescript", "run_scip", "ScipTypescriptUnavailable",
                   _TESTS / "typescript" / "fixtures" / "tsprobe_src"),
    "csharp": ("auryn.ingestors.csharp.roslyn", "extract", "RoslynUnavailable", None),
}

_CSHARP_SRC = """
namespace Demo {
    public class Greeter {
        public string Greet(string name) { return Format(name).Trim(); }
        private string Format(string name) { return "hi " + name; }
    }
}
"""


def _depth(graph, name):
    r = graph.ro_query("MATCH (p:Project {name:$n}) RETURN p.depth", {"n": name}).result_set
    return r[0][0] if r else None


@pytest.mark.parametrize("language", sorted(_CASES))
def test_unavailable_deep_tool_does_not_recompute_the_fast_graph(language, graph, monkeypatch, tmp_path):
    tool_module, attr, exc_name, src = _CASES[language]
    if src is None:
        src = tmp_path / "cs"
        src.mkdir()
        (src / "Greeter.cs").write_text(_CSHARP_SRC)
    tool = importlib.import_module(tool_module)
    exc = getattr(tool, exc_name)

    def _unavailable(*_args, **_kwargs):
        raise exc(f"forced: no {language} deep tool in this test")

    monkeypatch.setattr(tool, attr, _unavailable)
    name = f"noop_{language}"
    ingest.ingest_directory(GraphWriter(graph), str(src), project_name=name, deep="off")
    assert _depth(graph, name) == "fast"

    git_sync = importlib.import_module(f"auryn.ingestors.{language}.git_sync")
    applied = []
    real_apply = git_sync.stream_apply

    def _counting_apply(*args, **kwargs):
        applied.append(args[1])
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(git_sync, "stream_apply", _counting_apply)
    report = ingest.ingest_directory(GraphWriter(graph), str(src), project_name=name, deep="inline")

    result = next(r for r in report.languages if r.language == language)
    assert result.error is None
    assert result.deep_status == "inline"  # the deep phase ran (just no-op'd) -- guards against a language silently ceasing to be two-phase
    assert applied == []  # the deep phase never re-diffed the project
    assert _depth(graph, name) == "fast"
