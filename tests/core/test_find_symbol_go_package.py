"""find_symbol / ask with Go's `package.Function` names ("who calls mfs.NewRoot"). A Go function has no
qualified name: the package that owns it (HAS_FUNCTION) carries the package name, so the name Go code
uses for the function matched nothing."""

from __future__ import annotations

from auryn.core import ask as ask_mod
from auryn.core import graph_queries as gq


def _graph(graph) -> None:
    graph.query(
        """
        CREATE (f:Entity:File {id: 'go://lib/file/mfs/root.go', name: 'root.go', path: 'mfs/root.go'}),
               (p:Entity:Package {id: 'go://lib/package/mfs', name: 'mfs'}),
               (q:Entity:Package {id: 'go://lib/package/dspinner', name: 'dspinner'}),
               (r:Entity:Function {id: 'go://lib/package/mfs.func.NewRoot()', name: 'NewRoot',
                                   line_start: 10, line_end: 20}),
               (n:Entity:Function {id: 'go://lib/package/dspinner.func.New()', name: 'New',
                                   line_start: 5, line_end: 9}),
               (m:Entity:Function {id: 'go://lib/package/mfs.func.New()', name: 'New',
                                   line_start: 30, line_end: 31}),
               (c:Entity:Function {id: 'go://app/package/node.func.Files()', name: 'Files',
                                   line_start: 40, line_end: 50})
        CREATE (f)-[:DEFINES]->(r), (p)-[:HAS_FUNCTION]->(r), (p)-[:HAS_FUNCTION]->(m),
               (q)-[:HAS_FUNCTION]->(n),
               (c)-[:CALLS {resolution: 'resolved', lines: [45]}]->(r)
        """
    )


def _ids(nodes) -> list[str]:
    return sorted(n.properties["id"] for n in nodes)


def test_a_go_function_is_named_by_its_package(graph):
    _graph(graph)
    assert _ids(gq.find_symbol(graph, "mfs.NewRoot")) == ["go://lib/package/mfs.func.NewRoot()"]
    assert _ids(gq.find_symbol(graph, "dspinner.New")) == ["go://lib/package/dspinner.func.New()"]
    assert len(gq.find_symbol(graph, "New")) == 2  # the bare name is unchanged: both
    assert gq.find_symbol(graph, "nothing.New") == []


def test_who_calls_a_go_package_function(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "who calls mfs.NewRoot")
    assert answer.splitlines()[0].startswith("callers of NewRoot"), answer
    assert "Files" in answer, answer
