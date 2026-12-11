"""PHP CALLS edges carry the lines of their call sites (`lines`, #950), no FalkorDB."""

from __future__ import annotations

from auryn.ingestors.php import resolution
from auryn.ingestors.php.file_parser import parse_source
from auryn.ingestors.php.ids import project_id

_PROJ = project_id("demo")


def _calls(files: dict[str, str]) -> list:
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    return [e for e in resolution.resolve(raw, _PROJ) if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"]


_CLS = """<?php
class A {
  function helper() {}
  function run() {
    $this
      ->helper();
    self::helper();
    $this->helper();
  }
}
"""


def test_multiline_call_uses_the_callee_name_line_and_shapes_union():
    # `$this->helper()` and `self::helper()` are two call shapes resolving to one target -> one edge
    (edge,) = _calls({"A.php": _CLS})
    assert edge.properties["lines"] == [6, 7, 8]


def test_a_caller_id_defined_in_two_files_carries_no_lines():
    src = "<?php\nfunction helper() {}\nfunction caller() {\n  helper();\n}\n"
    two = {"a.php": src, "b.php": "<?php\nfunction caller() {\n\n  helper();\n}\n"}
    edges = _calls(two)
    assert edges and all(e.properties["lines"] is None for e in edges)


def test_a_resync_that_adds_a_second_definer_clears_the_stale_lines(graph, tmp_path):
    from auryn.core import ingest
    from auryn.core.graph_client import GraphWriter

    (tmp_path / "a.php").write_text("<?php\nfunction helper() {}\nfunction caller() {\n  helper();\n}\n")
    query = ("MATCH (a:Function {name:'caller'})-[r:CALLS]->(b {name:'helper'}) RETURN r.lines")
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="p", deep="off")
    assert graph.ro_query(query).result_set == [[[4]]]
    (tmp_path / "b.php").write_text("<?php\nfunction caller() {\n\n  helper();\n}\n")
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="p", deep="off")
    assert graph.ro_query(query).result_set == [[None]]
