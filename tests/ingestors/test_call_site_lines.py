"""Every language's CALLS edge carries its call sites' lines (`lines`), the evidence `ask`, compact `locate`
and `get_context` print as `call L<n>: <code>` (#791). Only Python wrote them before #950; this pins it for
every ingestor that emits CALLS. Each fixture has a `caller` that calls `helper` on two lines -- the edge
must carry exactly those two lines, sorted, once."""

from __future__ import annotations

import pytest
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

# language -> (file name, source, the two 1-based lines `caller` calls `helper` on)
_CASES = {
    "python": ("m.py", "def helper():\n    return 1\n\n\ndef caller():\n    a = helper()\n    return a + helper()\n",
               [6, 7]),
    "rust": ("lib.rs", "pub fn helper() -> i32 {\n    1\n}\n\npub fn caller() -> i32 {\n    let a = helper();\n"
             "    a + helper()\n}\n", [6, 7]),
    "go": ("main.go", "package main\n\nfunc helper() int { return 1 }\n\nfunc caller() int {\n\ta := helper()\n"
           "\treturn a + helper()\n}\n", [6, 7]),
    "java": ("G.java", "public class G {\n  static int helper() { return 1; }\n\n  static int caller() {\n"
             "    int a = helper();\n    return a + helper();\n  }\n}\n", [5, 6]),
    "kotlin": ("m.kt", "fun helper(): Int = 1\n\nfun caller(): Int {\n    val a = helper()\n    return a + helper()\n}\n",
               [4, 5]),
    "typescript": ("m.ts", "function helper(): number { return 1; }\n\nfunction caller(): number {\n"
                   "  const a = helper();\n  return a + helper();\n}\n", [4, 5]),
    "csharp": ("G.cs", "namespace Demo {\npublic class G {\n  static int helper() { return 1; }\n\n"
               "  static int caller() {\n    int a = helper();\n    return a + helper();\n  }\n}\n}\n", [6, 7]),
    "php": ("m.php", "<?php\nfunction helper() { return 1; }\n\nfunction caller() {\n  $a = helper();\n"
            "  return $a + helper();\n}\n", [5, 6]),
    "c": ("m.c", "int helper(void) { return 1; }\n\nint caller(void) {\n  int a = helper();\n  return a + helper();\n}\n",
          [4, 5]),
    "cpp": ("m.cpp", "int helper() { return 1; }\n\nint caller() {\n  int a = helper();\n  return a + helper();\n}\n",
            [4, 5]),
    "cuda": ("m.cu", "__device__ int helper() { return 1; }\n\n__global__ void caller(int *o) {\n  o[0] = helper();\n"
             "  o[1] = helper();\n}\n", [4, 5]),
    "bash": ("m.sh", "helper() {\n  echo hi\n}\n\ncaller() {\n  helper\n  helper\n}\n", [6, 7]),
    "tcl": ("m.tcl", "proc helper {} {\n  return 1\n}\n\nproc caller {} {\n  set a [helper]\n  helper\n}\n", [6, 7]),
    "julia": ("m.jl", "function helper()\n    1\nend\n\nfunction caller()\n    a = helper()\n    a + helper()\nend\n",
              [6, 7]),
    "ruby": ("m.rb", "def helper\n  1\nend\n\ndef caller\n  a = helper()\n  a + helper()\nend\n", [6, 7]),
    "swift": ("m.swift", "func helper() -> Int { return 1 }\n\nfunc caller() -> Int {\n    let a = helper()\n"
              "    return a + helper()\n}\n", [4, 5]),
    # The PL/SQL ingestor only walks call *statements* (`helper;`), not calls embedded in expressions
    # (`a := helper();`), so `caller` is a PROCEDURE that calls the PROCEDURE `helper` as statements.
    "plsql": ("demo.pkb", "CREATE OR REPLACE PACKAGE BODY demo AS\n  PROCEDURE helper IS\n  BEGIN\n"
              "    NULL;\n  END helper;\n\n  PROCEDURE caller IS\n  BEGIN\n"
              "    helper;\n    helper();\n  END caller;\nEND demo;\n/\n", [9, 10]),
}


@pytest.mark.parametrize("language", sorted(_CASES))
def test_a_calls_edge_carries_its_call_site_lines(language, graph, tmp_path):
    name, source, lines = _CASES[language]
    src = tmp_path / language
    src.mkdir()
    (src / name).write_text(source)
    ingest.ingest_directory(GraphWriter(graph), str(src), project_name=f"cs_{language}", deep="off")
    rows = graph.ro_query(
        "MATCH (a)-[r:CALLS]->(b) WHERE toLower(a.name) = 'caller' AND toLower(b.name) = 'helper' "
        "RETURN r.lines").result_set
    assert rows == [[lines]]
