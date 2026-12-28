"""A declaration pattern nested deeper than Python's recursion limit parses like any other."""

import pytest

from auryn.ingestors.typescript.file_parser import parse_source

_DEPTH = 3000


@pytest.mark.parametrize("source", ["const {} = x;", "function go({}) {{ build(1); }}", "for (var {} of x) build(1);"])
@pytest.mark.parametrize("opening, closing", [("[", "]"), ("{k: ", "}")])
def test_a_deeply_nested_pattern_parses(source, opening, closing):
    pattern = opening * _DEPTH + "a" + closing * _DEPTH
    assert parse_source(source.format(pattern).encode(), "a.ts").path == "a.ts"
