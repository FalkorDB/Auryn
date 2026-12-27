"""Resync oracle for Swift overloads picked by their arguments: every hop changes which overloads `N`
offers, never the callers in the other file."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo, walk_and_assert

_USE = """func one(n: N) {
    n.f(1)
}
func two(n: N) {
    n.f(1, 2)
}
func label(n: N) {
    n.f(x: 1)
}
func closure(n: N) {
    n.f(1) { }
}
func make() {
    _ = N(1)
}
"""
_ONE, _TWO, _DEFAULT = "func f(_ a: Int)", "func f(_ a: Int, _ b: Int)", "func f(_ a: Int, _ b: Int = 0)"
_CLOSURE, _LABEL = "func f(_ a: Int, done: () -> Void)", "func f(x: Int)"

# (N's members, {caller: the overload it calls})
_HOPS = [
    ([_TWO], {"two": "f(int,int)"}),
    ([_TWO, _ONE], {"two": "f(int,int)", "one": "f(int)"}),
    ([_ONE], {"one": "f(int)"}),
    ([_DEFAULT], {"two": "f(int,int)", "one": "f(int,int)"}),
    ([_TWO, _CLOSURE], {"two": "f(int,int)", "closure": "f(int,() -> void)"}),
    ([_LABEL], {"label": "f(int)"}),  # `f(_:)`'s id
    ([_ONE, _LABEL], {"one": "f(int)", "label": "f(int)"}),
    (["init(_ a: Int, b: Int)"], {}),
    (["init(_ a: Int, b: Int)", "init(_ a: Int)"], {"make": "init(int)"}),
]


def test_swift_overload_delta(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = []
    for members, _ in _HOPS:
        repo.write({"n.swift": "class N {\n" + "".join(f"    {m} {{}}\n" for m in members) + "}\n", "use.swift": _USE})
        shas.append(repo.commit("hop"))
    for sha, (_, want) in zip(shas, _HOPS):
        g = fresh_graph(falkordb_connection, "swoverload")
        try:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "demo")
            rows = g.ro_query("MATCH (a)-[:CALLS]->(b) RETURN a.name, b.id").result_set
        finally:
            drop(g)
        assert {a: b.split(".method.")[1] for a, b in rows} == want
    for walk in (shas, shas[::-1]):
        walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="demo")
