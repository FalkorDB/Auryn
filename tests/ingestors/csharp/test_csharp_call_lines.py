"""C# fast-pass CALLS edges carry the lines of their call sites (`lines`, #950), no FalkorDB."""

from __future__ import annotations

from auryn.core.graph_model import GraphEdge
from auryn.ingestors.csharp import resolution
from auryn.ingestors.csharp.file_parser import parse_source


def _calls(sources: dict[str, str]) -> list[GraphEdge]:
    raw = [parse_source(src.encode(), path) for path, src in sources.items()]
    items = resolution.resolve(raw, "csharp://demo", ())
    return [i for i in items if isinstance(i, GraphEdge) and i.rel_type == "CALLS"]


_CLS = """namespace Demo {
public class G {
  void Helper() { }
  void Caller() {
    this
      .Helper();
    Helper();
    Helper();
  }
}
}
"""


def test_multiline_call_uses_the_callee_identifier_line_and_sites_union():
    (edge,) = _calls({"G.cs": _CLS})
    assert edge.properties["lines"] == [6, 7, 8]


def test_a_method_id_defined_in_two_files_carries_no_lines():
    a = "namespace Demo {\npublic partial class P {\n  void Helper() { }\n  void Run() {\n    Helper();\n  }\n}\n}\n"
    b = "namespace Demo {\npublic partial class P {\n  void Run() {\n\n    Helper();\n  }\n}\n}\n"
    edges = _calls({"a.cs": a, "b.cs": b})
    assert edges and all(e.properties["lines"] is None for e in edges)


def test_a_resync_that_adds_a_second_definer_clears_the_stale_lines(graph, tmp_path):
    from auryn.core import ingest
    from auryn.core.graph_client import GraphWriter

    a = "namespace Demo {\npublic partial class P {\n  void Helper() { }\n  void Run() {\n    Helper();\n  }\n}\n}\n"
    (tmp_path / "a.cs").write_text(a)
    query = "MATCH (a:Method {name:'Run'})-[r:CALLS]->(b {name:'Helper'}) RETURN r.lines"
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="p", deep="off")
    assert graph.ro_query(query).result_set == [[[5]]]
    b = "namespace Demo {\npublic partial class P {\n  void Run() {\n\n    Helper();\n  }\n}\n}\n"
    (tmp_path / "b.cs").write_text(b)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="p", deep="off")
    assert graph.ro_query(query).result_set == [[None]]


def test_same_file_methods_sharing_a_lowercased_id_union_their_lines():
    # `Run()` and `run()` share one (lowercased) caller id: one edge per target, citing both methods' sites --
    # not the later method's sites replacing the earlier's.
    src = ("namespace Demo {\npublic class P {\n  void Helper() { }\n  void Run() {\n    Helper();\n  }\n"
           "  void run() {\n\n    Helper();\n  }\n}\n}\n")
    (edge,) = _calls({"P.cs": src})
    assert edge.properties["lines"] == [5, 9]


def test_methods_sharing_a_lowercased_id_across_files_carry_no_lines():
    a = "namespace Demo {\npublic partial class P {\n  void Helper() { }\n  void Run() {\n    Helper();\n  }\n}\n}\n"
    b = "namespace Demo {\npublic partial class P {\n  void run() {\n\n    Helper();\n  }\n}\n}\n"
    (edge,) = _calls({"a.cs": a, "b.cs": b})
    assert edge.properties["lines"] is None
