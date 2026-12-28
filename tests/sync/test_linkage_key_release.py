"""A symbol another project refers to stops being public, then is public again.

The symbol's node stays, so this is an update, not a delete: its stored `linkage_key` has to go, and the
other project's reference with it, back to the `extern://` placeholder (core linkage.release_linkages)."""

import pytest

from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.linkage import release_linkages

from ._helpers import GitRepo
from .test_delta_cross_repo import _walk_multi

_SPM = 'import PackageDescription\nlet package = Package(name: "{0}", targets: [.target(name: "{0}")])\n'

# lang -> (repo B, which calls repo A's symbol; repo A as a template; its public form; its other form)
_LANGS = {
    "kotlin method": (
        {"b.kt": "package b\n\nimport a.Pay\n\nclass U { fun go(p: Pay) { p.run() } }\n"},
        {"a.kt": "package a\n\nclass Pay { %s fun run() {} }\n"}, "public", "private"),
    "csharp": (
        {"B.cs": "namespace B { public class Use { public void Go() { Pay.Run(); } } }\n"},
        {"A.cs": "public class Pay { %s static void Run() {} }\n"}, "public", "private"),
    # the definition is a Function, the placeholder of a call to it a Method
    "swift": (
        {"Package.swift": _SPM.format("B"), "Sources/B/b.swift": "import A\n\nfunc go() { A.pay() }\n"},
        {"Package.swift": _SPM.format("A"),
         "Sources/A/a.swift": "%s func pay() {}\n\nfunc other() { pay() }\n"}, "public", "internal"),
    "rust": (
        {"b.rs": "pub fn go() {\n    repo_a::pay()\n}\n"},
        {"a.rs": "%s fn pay() {}\n\nfn other() {\n    pay()\n}\n"}, "pub", ""),
    "java": (
        {"b/B.java": "package b;\nimport a.A;\npublic class B { void go() { A.run(); } }\n"},
        {"a/A.java": "package a;\npublic class A { %s static void run() {} }\n"}, "public", "private"),
    # another key instead of none: the module is renamed, and the function's id is by directory
    "go module rename": (
        {"go.mod": "module x.y/b\n", "b.go": 'package b\n\nimport "x.y/a"\n\nfunc Go() { a.Pay() }\n'},
        {"go.mod": "module x.y/%s\n", "a.go": "package a\n\nfunc Pay() {}\n"}, "a", "renamed"),
}


@pytest.mark.parametrize("case", _LANGS)
def test_a_reference_follows_the_symbols_visibility(case, tmp_path, falkordb_connection):
    b_files, a_files, public, other = _LANGS[case]
    a, b = GitRepo.init(tmp_path / "repo_a"), GitRepo.init(tmp_path / "repo_b")
    b_sha = b.write(b_files).commit("b")

    def commit(word: str) -> str:
        return a.write({p: t.replace("%s", word) for p, t in a_files.items()}).commit(word or "plain")

    a_shas = [commit(w) for w in (public, other, public)]
    projects = [(a, "repo_a"), (b, "repo_b")]
    _walk_multi(falkordb_connection, tmp_path / "cache", projects,
                [{"repo_a": sha, "repo_b": b_sha} for sha in a_shas], label=f"{case} visibility")


def _graph_with_callers(graph, *callers: str) -> GraphWriter:
    w = GraphWriter(graph)
    w.merge_node(GraphNode("Method", {"id": "csharp://Core.m"}, {"name": "m", "linkage_key": "extern://csharp/C.m"}))
    for caller in callers:
        w.merge_node(GraphNode("Method", {"id": caller}, {"name": "go"}))
        w.merge_edge(GraphEdge("CALLS", "Method", {"id": caller}, "Method", {"id": "csharp://Core.m"},
                               {"resolution": "resolved"}))
    return w


def _targets(graph) -> dict:
    return dict(graph.ro_query("MATCH (c)-[:CALLS]->(t) RETURN c.id, t.id").result_set)


def test_only_other_projects_references_are_released(graph):
    """`Core.Tests` is a project of its own though its ids continue `Core`'s; `Core`'s own caller stays."""
    w = _graph_with_callers(graph, "csharp://Core.own", "csharp://Core.Tests.t", "csharp://App.a")
    w.merge_node(GraphNode("Project", {"id": "csharp://Core.Tests"}, {"name": "Core.Tests"}))
    private = GraphNode("Method", {"id": "csharp://Core.m"}, {"name": "m"})

    assert release_linkages(w, "csharp://Core", [private]) == ["extern://csharp/C.m"]
    assert _targets(graph) == {"csharp://Core.own": "csharp://Core.m", "csharp://Core.Tests.t": "extern://csharp/C.m",
                               "csharp://App.a": "extern://csharp/C.m"}
    # no fingerprint either: a sync that dies here rewrites the node, whichever version it finds
    assert graph.ro_query("MATCH (n {id: 'csharp://Core.m'}) RETURN n.linkage_key, n._fingerprint").result_set == [[None, None]]


def test_an_unchanged_key_costs_one_read_and_no_write(graph):
    w = _graph_with_callers(graph, "csharp://App.a")
    reads, writes = [], []
    real_read, real_write = w.ro_query, w.query
    w.ro_query = lambda *a, **k: reads.append(a) or real_read(*a, **k)
    w.query = lambda *a, **k: writes.append(a) or real_write(*a, **k)
    edited = GraphNode("Method", {"id": "csharp://Core.m"}, {"name": "m", "doc": "new", "linkage_key": "extern://csharp/C.m"})

    assert release_linkages(w, "csharp://Core", [edited, GraphNode("File", {"id": "csharp://Core/f"}, {})]) == []
    assert (len(reads), writes) == (1, [])
    assert _targets(graph) == {"csharp://App.a": "csharp://Core.m"}
