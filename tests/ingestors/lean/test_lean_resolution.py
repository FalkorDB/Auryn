"""Lean graph emission: name binding on the fast pass, Lean's own uses on the deep pass."""

from __future__ import annotations

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.lean.resolution import DeepExport, SourceFile, resolve
from auryn.ingestors.lean.scanner import parse_source

_P = "lean://p"


def _files(**srcs: str) -> list[SourceFile]:
    return [SourceFile(path=f"{m.replace('.', '/')}.lean", module=m, raw=parse_source(s.encode(), m))
            for m, s in ((k.replace("_", "."), v) for k, v in srcs.items())]


def _edges(items, rel=None):
    return {(e.from_key["id"].split("/decl/")[1], e.to_key["id"].split("/decl/")[1]): e.properties
            for e in items if isinstance(e, GraphEdge) and e.rel_type in ((rel,) if rel else ("CALLS", "DEPENDS_ON"))}


def _nodes(items):
    return {n.key["id"].split("/decl/")[1]: n for n in items if isinstance(n, GraphNode) and "/decl/" in n.key["id"]}


_LIB = (
    "namespace Lib\n"                                        # 1
    "inductive T where\n  | leaf\n  | node (l r : T)\n"      # 2-4
    "def size : T → Nat\n  | .leaf => 0\n  | .node l r => size l + size r\n"  # 5-7
    "theorem size_leaf : size T.leaf = 0 := rfl\n"           # 8
    "end Lib\n"
)


def test_fast_pass_binds_names_through_namespaces_and_opens():
    files = _files(Lib=_LIB, App=(
        "import Lib\n"                                       # 1
        "open Lib\n"                                         # 2
        "theorem uses : size T.leaf = 0 := by\n"             # 3
        "  simp [size_leaf]\n"                               # 4
        "def other (t : Lib.T) : Nat := Lib.size t\n"        # 5
    ))
    items = list(resolve(files, _P))
    e = _edges(items)
    assert e[("uses", "Lib.size")] == {"resolution": "name", "lines": [3]}
    assert e[("uses", "Lib.size_leaf")]["lines"] == [4]
    assert e[("uses", "Lib.T")]["lines"] == [3]       # `T.leaf` names the constructor: a use of the type
    assert ("other", "Lib.size") in e and ("other", "Lib.T") in e
    assert ("Lib.size", "Lib.size") not in e          # recursion is no edge
    labels = {(e.rel_type, e.to_label) for e in items if isinstance(e, GraphEdge) and e.from_key["id"].endswith("/uses")}
    assert labels == {("CALLS", "Function"), ("CALLS", "Theorem"), ("DEPENDS_ON", "Inductive")}
    n = _nodes(items)
    assert n["Lib.size_leaf"].label == "Theorem" and n["Lib.size"].label == "Function"
    assert n["Lib.T"].label == "Inductive"
    assert n["uses"].properties["file_path"] == "App.lean" and n["uses"].properties["line_start"] == 3
    imports = {(e.from_key["id"], e.to_key["id"]) for e in items if isinstance(e, GraphEdge) and e.rel_type == "IMPORTS"}
    assert imports == {(f"{_P}/module/App", f"{_P}/module/Lib")}


def test_a_private_declaration_is_visible_in_its_own_file_only():
    files = _files(
        A="private def helper : Nat := 1\ndef a : Nat := helper\n",
        B="def helper : Nat := 2\ndef b : Nat := helper\n",
    )
    e = _edges(resolve(files, _P))
    assert ("a", "A/private/helper") in e and ("b", "helper") in e
    assert ("b", "A/private/helper") not in e


def test_deep_pass_takes_lean_uses_and_folds_auxiliaries():
    files = _files(Lib=_LIB, App="import Lib\nopen Lib\ntheorem uses : size T.leaf = 0 := by\n  simp\n")
    deep = DeepExport(modules={"Lib", "App"}, rows=[
        {"m": "Lib", "n": "Lib.T", "p": False, "k": "inductive", "s": 2, "e": 4, "u": []},
        # a recursive def's body is its `_f` auxiliary: its uses are the def's
        {"m": "Lib", "n": "Lib.size", "p": False, "k": "def", "s": 5, "e": 7, "u": ["Lib.size._f"]},
        {"m": "Lib", "n": "Lib.size._f", "p": False, "k": "aux", "u": ["Lib.T.node", "Nat.add"]},
        {"m": "Lib", "n": "Lib.size_leaf", "p": False, "k": "theorem", "s": 8, "e": 8, "u": ["Lib.size", "Lib.T.leaf"]},
        # `simp` found size_leaf by itself: no written name, but Lean's proof term uses it
        {"m": "App", "n": "uses", "p": False, "k": "theorem", "s": 3, "e": 4,
         "u": ["Lib.size", "Lib.T.leaf", "Lib.size_leaf.eq_1", "_private.App.0.helper"]},
        {"m": "App", "n": "helper", "p": True, "k": "def", "s": 9, "e": 9, "u": []},  # a declaration only Lean saw
    ])
    items = list(resolve(files, _P, deep))
    e = _edges(items)
    assert e[("uses", "Lib.size")] == {"resolution": "resolved", "lines": [3]}
    assert e[("uses", "Lib.size_leaf")] == {"resolution": "resolved", "lines": None}  # explicit None, see resolve
    assert ("uses", "App/private/helper") in e
    assert set(k for k in e if k[0] == "Lib.size") == {("Lib.size", "Lib.T")}  # the aux's uses, folded in
    n = _nodes(items)
    assert n["App/private/helper"].properties["private"] is True
    assert "Lib.size_leaf" in n and n["uses"].properties["source"].startswith("theorem uses")


def test_an_uncovered_module_keeps_the_fast_pass():
    files = _files(Lib=_LIB, App="import Lib\ntheorem uses : Lib.size Lib.T.leaf = 0 := rfl\n")
    deep = DeepExport(modules={"Lib"}, rows=[
        {"m": "Lib", "n": "Lib.T", "p": False, "k": "inductive", "s": 2, "e": 4, "u": []},
        {"m": "Lib", "n": "Lib.size", "p": False, "k": "def", "s": 5, "e": 7, "u": ["Lib.T"]},
        {"m": "Lib", "n": "Lib.size_leaf", "p": False, "k": "theorem", "s": 8, "e": 8, "u": ["Lib.size"]},
    ])
    e = _edges(resolve(files, _P, deep))
    assert e[("uses", "Lib.size")]["resolution"] == "name"
    assert e[("Lib.size_leaf", "Lib.size")]["resolution"] == "resolved"


def test_a_dotted_declaration_name_opens_its_prefix_for_the_body():
    files = _files(Lib=(
        "namespace Lib\n"
        "def Tree.leaves : Nat := 1\n"
        "def Tree.size : Nat := leaves + 1\n"   # `leaves` is `Lib.Tree.leaves`, in scope through the name
        "end Lib\n"
    ))
    assert ("Lib.Tree.size", "Lib.Tree.leaves") in _edges(resolve(files, _P))
