"""Documents few people write by hand -- a generated page, a very long line, thousands of headings -- are read
and linked in a time that grows with their size, not with its square. Pure -- no FalkorDB.

Each size below takes well under a second when it does and more than twenty seconds when it doesn't, so the limit
leaves room for a slow machine."""

from __future__ import annotations

import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from auryn.core.graph_model import GraphNode
from auryn.core.incremental_scoped import ChangeSet
from auryn.ingestors.docs import git_sync
from auryn.ingestors.docs.file_parser import parse_source
from auryn.ingestors.docs.links import line_range
from auryn.ingestors.docs.stitch import _Libraries, _symbol_token


@contextmanager
def _quickly(limit: float = 10):
    started = time.monotonic()
    yield
    assert time.monotonic() - started < limit


def test_a_long_run_of_spaces_in_a_front_matter_key():
    gap = " " * 250_000
    with _quickly():
        doc = parse_source(f"---\na{gap}!\n---\n# Guide\n")
        assert parse_source(f"---\na{gap}: b\ntitle: Guide\n---\n").title == "Guide"
    assert doc.title == "Guide"  # not front matter: the title is the first heading's


def test_a_long_run_of_spaces_in_a_title():
    gap = " " * 160_000
    with _quickly():
        doc = parse_source(f"---\ntitle: \t'Our{gap}guide' \t\n---\n")
    assert doc.title == f"Our{gap}guide"


@pytest.mark.parametrize("text, field, name", [
    ("`run()`", "code_spans", "run()"),
    ("[run](run.py)", "links", "run.py"),
    ("```py\nimport app.run\n```", "imports", "app.run"),
])
def test_thousands_of_headings_that_each_name_something(text, field, name):
    count = 40_000
    with _quickly():
        doc = parse_source(f"# A\n{text}\n" * count)
    assert [getattr(s, field) for s in doc.sections] == [(name,)] * count


@pytest.mark.parametrize("info, opening, names", [("py", "from app import (", ("app.a",)), ("ts", "import {", ())])
def test_an_import_list_that_never_closes(info, opening, names):
    with _quickly():
        doc = parse_source(f"# Usage\n```{info}\n{opening}\n" + "a,\n" * 1_200_000 + "```\n")
    assert doc.sections[0].imports == names


def test_deeply_nested_generics():
    depth = 100_000
    with _quickly():
        assert _symbol_token("Map" + "<K" * depth + ">" * depth + "::get()") == ("Map.get", True)
        assert _symbol_token("Map" + "<K" * depth) is None


def test_a_name_with_thousands_of_parts():
    libraries = _Libraries(writer=None, schema=None)
    libraries._modules = {"functools", "anyio.to_thread"}
    long = ".a" * 250_000
    names = {f"functools{long}", f"anyio{long}", f"anyio.to_thread{long}", "functools.partial", "functoolsx.partial",
             "anyio.to_threads.run"}
    with _quickly():
        assert libraries.defined(names) == {f"functools{long}", f"anyio.to_thread{long}", "functools.partial"}


@pytest.mark.parametrize("digits", [10, 20, 5_000])
def test_a_line_number_no_file_has(digits):
    """It is no line range, so the link is to the file. `int` refuses the longest."""
    number = "9" * digits
    assert line_range(f"L{number}") is None
    assert line_range(f"L1-L{number}") is None


def test_thousands_of_links_when_thousands_of_documents_changed(monkeypatch):
    path, links = "docs/index.md", ["same.md"] * 100_000
    stored = [[path, f"docs://demo/doc/{path}", links]]
    writer = SimpleNamespace(
        ro_query=lambda cypher, params=None: SimpleNamespace(result_set=stored if "(d:Document)" in cypher else []),
        merge_nodes=lambda nodes: None, merge_edges=lambda edges: None)
    changes = ChangeSet(deleted=[f"docs/page{i}.md" for i in range(16_000)])
    monkeypatch.setattr(git_sync, "_changes", lambda *args: changes)
    monkeypatch.setattr(git_sync, "_list_documents", lambda *args: {path: "blob"})
    project = GraphNode("Project", {"id": "docs://demo"}, {})
    with _quickly():
        stats = git_sync._incremental(writer, None, "b", "a", "docs://demo", project, time.monotonic(), None)
    assert (stats.files_parsed, stats.files_cached) == (0, 1)  # no link reaches a removed document
