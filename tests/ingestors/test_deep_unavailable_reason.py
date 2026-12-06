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
        "MATCH (p:Project {name:'why'}) WHERE p.depth = 'fast' RETURN p.deep_unavailable").result_set
    assert rows and rows[0][0] == why
