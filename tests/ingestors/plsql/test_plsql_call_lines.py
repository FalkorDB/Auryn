"""CALLS edges carry the call sites' `lines` (and `site_code`, since a PL/SQL routine node has no
`line_start` to cut the evidence from) -- #950. Pure-Python parse path; no database."""

from __future__ import annotations

import pytest

from auryn.ingestors.plsql import resolution, source_analysis
from auryn.ingestors.plsql.ingestor import PLSQLIngestor
from auryn.ingestors.plsql.raw_model import RawTrigger
from auryn.ingestors.plsql.source_analysis import parse_declarations, parse_unit

_BODY = """\
CREATE OR REPLACE PACKAGE BODY demo AS
  PROCEDURE helper(p NUMBER DEFAULT 0) IS
  BEGIN
    NULL;
  END helper;

  PROCEDURE run IS
  BEGIN
    helper;
    demo.helper(1);
    demo.
      helper(2);
    helper;
  END run;
END demo;
"""


@pytest.fixture(autouse=True)
def _pure_python_parse(monkeypatch):
    # parse_declarations auto-selects the optional C++ accelerator, which returns no call positions;
    # these assertions are about the pure-Python path's positions, so pin it.
    monkeypatch.setattr(source_analysis, "_accel", None)


def _calls(files):
    return [e for e in resolution.resolve(files, "p") if getattr(e, "rel_type", "") == "CALLS"]


def test_call_shapes_to_one_target_union_into_one_edge_with_site_code():
    # `helper;`, `demo.helper(1);` and a name split across lines are all calls of one routine: ONE edge,
    # `lines` = every site (callee-identifier line, sorted, unique), `site_code` = the first three.
    (edge,) = _calls([parse_declarations(_BODY, "demo.pkb")])
    assert edge.properties["lines"] == [9, 10, 12, 13]
    assert edge.properties["site_code"] == ["9:helper;", "10:demo.helper(1);", "12:helper(2);"]


def test_lines_without_call_positions_are_omitted():
    # What the C++ accelerator returns: calls but no positions -> the edge still exists, without `lines`.
    raw = parse_declarations(_BODY, "demo.pkb")
    for member in raw.packages[0].members:
        member.call_sites = []
    (edge,) = _calls([raw])
    assert edge.properties["lines"] is None and edge.properties["site_code"] is None


def test_a_trigger_defined_in_two_files_carries_no_lines():
    # Same trigger id from two files: the edges merge on one id, so a line without its file is a lie.
    helper = parse_declarations("CREATE OR REPLACE PROCEDURE helper IS BEGIN NULL; END;", "h.sql")

    def trig(path):
        t = parse_declarations(
            "CREATE OR REPLACE TRIGGER emp_bi BEFORE INSERT ON employees FOR EACH ROW\nBEGIN\n  helper(1);\nEND;", path)
        assert isinstance(t.triggers[0], RawTrigger) and t.triggers[0].call_sites == [(3, "helper(1);")]
        return t

    one = [c for c in _calls([helper, trig("a.sql")]) if c.from_label == "Trigger"]
    two = [c for c in _calls([helper, trig("a.sql"), trig("b.sql")]) if c.from_label == "Trigger"]
    assert one[0].properties["lines"] == [3]
    assert two and all(c.properties["lines"] is None and c.properties["site_code"] is None for c in two)


def test_catalog_parse_unit_edge_carries_lines():
    # The Oracle-catalog path parses a routine's ALL_SOURCE text; lines are relative to that text.
    parsed = parse_unit("CREATE OR REPLACE PROCEDURE p IS\nBEGIN\n  helper;\n  helper;\nEND;")
    assert parsed.call_sites == [(3, "helper;"), (4, "helper;")]
    routine = type("R", (), {"owner": "S", "kind": "PROCEDURE", "name": "HELPER", "overload": None})()
    ing = PLSQLIngestor.__new__(PLSQLIngestor)
    source = "CREATE OR REPLACE PROCEDURE p IS\nBEGIN\n  helper;\n  helper;\nEND;"
    edges = list(ing._parsed_edges_for("DB", "S", "Procedure", "DB.s.procedure.p", source,
                                       {("S", None, "HELPER"): routine}))
    (calls,) = [e for e in edges if e.rel_type == "CALLS"]
    assert calls.properties["lines"] == [3, 4]


def test_multiline_param_default_keeps_later_call_lines():
    # A multi-line default expression is neutralized to `0` for the grammar; its newlines must survive,
    # or every call after it reports a line too early.
    src = (
        "CREATE OR REPLACE PROCEDURE helper IS BEGIN NULL; END;\n"  # 1
        "/\n"  # 2
        "CREATE OR REPLACE PROCEDURE run(p DATE := add_months(\n"  # 3
        "    sysdate,\n"  # 4
        "    1)) IS\n"  # 5
        "BEGIN\n"  # 6
        "  helper;\n"  # 7
        "END;\n"
    )
    raw = parse_declarations(src, "run.sql")
    (run,) = [r for r in raw.routines if r.name.lower() == "run"]
    assert run.call_sites == [(7, "helper;")]


def test_param_default_starting_on_the_next_line_keeps_later_call_lines():
    # `:=` then a newline: the neutralizing `0` must not overwrite that newline.
    src = (
        "CREATE OR REPLACE PROCEDURE helper IS BEGIN NULL; END;\n"  # 1
        "/\n"  # 2
        "CREATE OR REPLACE PROCEDURE run(p NUMBER :=\n"  # 3
        "0) IS\n"  # 4
        "BEGIN\n"  # 5
        "  helper;\n"  # 6
        "END;\n"
    )
    raw = parse_declarations(src, "run.sql")
    (run,) = [r for r in raw.routines if r.name.lower() == "run"]
    assert run.call_sites == [(6, "helper;")]
