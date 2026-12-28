"""CALLS edges carry the lines of their call sites (`lines`, #950): the line of the callee IDENTIFIER (what
SCIP anchors to), unioned over every call shape that reaches one target, sorted, capped, no FalkorDB."""

from __future__ import annotations

from auryn.ingestors.typescript import resolution
from auryn.ingestors.typescript.file_parser import parse_source
from auryn.ingestors.typescript.ids import project_id

_PROJ = project_id("demo")

_SRC = """class Repo {
  save(): void {}
}
function caller(a: Repo, b: Repo, c: Repo) {
  a
    .save();
  b.save();
  c.save();
  (a.save)();
}
"""


def _lines_by_target(src: str) -> dict:
    items = list(resolution.resolve([parse_source(src.encode(), "m.ts")], _PROJ))
    pairs = [((e.from_key["id"].rsplit("/", 1)[-1], e.to_key["id"].rsplit("/", 1)[-1]), e.properties.get("lines"))
             for e in items if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"]
    got = dict(pairs)
    assert len(got) == len(pairs), "one CALLS edge per (caller, target)"  # a duplicate would overwrite lines
    return got


def test_multiline_call_uses_the_callee_identifier_line_and_shapes_union():
    got = _lines_by_target(_SRC)
    assert list(got.values()) == [[6, 7, 8, 9]]  # `.save` on line 6, not the line 5 call start


def test_lines_are_capped_at_twenty():
    body = "\n".join("  r.save();" for _ in range(30))
    got = _lines_by_target(f"class Repo {{ save(): void {{}} }}\nfunction f(r: Repo) {{\n{body}\n}}\n")
    assert list(got.values()) == [list(range(3, 23))]
