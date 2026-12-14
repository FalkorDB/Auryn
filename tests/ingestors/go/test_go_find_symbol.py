"""A Go function or method is found by the name Go code writes for it: `mfs.NewRoot`, `mfs.Root.Flush`.
The Go ingestor gives each function and method a `qualified_name` built from its package clause (as it
already did for types), so core's find_symbol hits its exact qualified-name tier -- no Go-specific query
in core. End to end through the real Go fast pass."""

from __future__ import annotations

from auryn.core import ask as ask_mod
from auryn.core import graph_queries as gq
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

_FILES = {
    "go.mod": "module example.com/ws\n\ngo 1.22\n",
    "mfs/root.go": (
        "package mfs\n\n"
        "type Root struct{}\n\n"
        "func NewRoot() *Root { return &Root{} }\n\n"
        "func New() int { return 1 }\n\n"
        "func (r *Root) Flush() {}\n\n"
        "type Store interface { Put() }\n"
    ),
    "dspinner/spin.go": "package dspinner\n\nfunc New() int { return 2 }\n",
    # A second package with the same clause name `mfs`, in another directory.
    "legacy/mfs/old.go": "package mfs\n\nfunc NewRoot() int { return 3 }\n",
    "node/files.go": (
        "package node\n\n"
        'import (\n\t"example.com/ws/dspinner"\n\t"example.com/ws/mfs"\n)\n\n'
        "func Files() {\n\tr := mfs.NewRoot()\n\tr.Flush()\n\tdspinner.New()\n}\n"
    ),
}


def _ingest(graph, tmp_path):
    for rel, src in _FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="ws")


def _ids(nodes) -> list[str]:
    return sorted(n.properties["id"] for n in nodes)


def _paths(graph, nodes) -> list[str]:
    """The defining file of each node, so assertions don't depend on the id scheme."""
    return sorted(
        graph.query("MATCH (f:File)-[:DEFINES]->(n) WHERE n.id = $id RETURN f.path",
                    {"id": i}).result_set[0][0]
        for i in _ids(nodes)
    )


def test_a_go_function_is_named_by_its_package(graph, tmp_path):
    _ingest(graph, tmp_path)
    dsp = gq.find_symbol(graph, "dspinner.New")
    assert _paths(graph, dsp) == ["dspinner/spin.go"]
    assert [n.properties["name"] for n in dsp] == ["New"]
    # The bare name is unchanged: every `New`.
    assert len(gq.find_symbol(graph, "New")) == 2
    assert gq.find_symbol(graph, "nothing.New") == []


def test_methods_are_named_by_package_and_type(graph, tmp_path):
    _ingest(graph, tmp_path)
    flush = gq.find_symbol(graph, "mfs.Root.Flush")
    assert [n.properties["name"] for n in flush] == ["Flush"]
    assert _paths(graph, flush) == ["mfs/root.go"]
    # `Type.Method` reaches it through the qualified-name suffix tier.
    assert _ids(gq.find_symbol(graph, "Root.Flush")) == _ids(flush)
    # An interface method spec too.
    assert [n.properties["name"] for n in gq.find_symbol(graph, "mfs.Store.Put")] == ["Put"]


def test_two_packages_sharing_a_name_stay_ambiguous(graph, tmp_path):
    _ingest(graph, tmp_path)
    both = gq.find_symbol(graph, "mfs.NewRoot")
    assert _paths(graph, both) == ["legacy/mfs/old.go", "mfs/root.go"]


def test_exact_go_name_beats_a_longer_qualified_name(graph, tmp_path):
    # Another language's `org.example.mfs.NewRoot` only matches `mfs.NewRoot` by suffix; the Go
    # function's exact qualified name wins.
    _ingest(graph, tmp_path)
    graph.query("CREATE (:Entity:Function {id: 'kotlin://k/org.example.mfs.NewRoot', name: 'NewRoot', "
                "qualified_name: 'org.example.mfs.NewRoot'})")
    assert "kotlin://k/org.example.mfs.NewRoot" not in _ids(gq.find_symbol(graph, "mfs.NewRoot"))


def test_who_calls_a_go_package_function(graph, tmp_path):
    _ingest(graph, tmp_path)
    answer = ask_mod.ask(graph, "who calls dspinner.New")
    assert answer.splitlines()[0].startswith("callers of"), answer
    assert "Files" in answer, answer
