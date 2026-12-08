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
    deep = DeepExport(modules={("", "Lib"), ("", "App")}, rows=[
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
    deep = DeepExport(modules={("", "Lib")}, rows=[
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


# ---- review fixes: binding --------------------------------------------------------------------------

from auryn.ingestors.lean.binding import DeclIndex, Target


def _t(name, module="M", private=False, label="Function"):
    return Target(name, module, private, label)


def test_binding_honours_restricted_opens_and_root():
    idx = DeclIndex()
    for t in (_t("f"), _t("N.f"), _t("N.g"), _t("R.x")):
        idx.add(t, path=t.module)
    assert idx.lookup("f", "M", ["N|-f", ""]) == _t("f")        # hidden: the root f
    assert idx.lookup("g", "M", ["N|-f", ""]) == _t("N.g")
    assert idx.lookup("g", "M", ["N|+f", ""]) is None           # only f is opened
    assert idx.lookup("y", "M", ["R|=y:x", ""]) == _t("R.x")    # renamed
    assert idx.lookup("_root_.f", "M", ["N", ""]) == _t("f")    # `_root_.` skips the scopes


def test_binding_sees_only_imported_modules():
    idx = DeclIndex()
    idx.add(_t("helper", "Other"), path="Other.lean")
    idx.add(_t("helper", "Lib"), path="Lib.lean")
    idx.set_imports({("", "App"): {"Lib"}, ("", "Lib"): set(), ("", "Other"): set()})
    assert idx.lookup("helper", "App", [""]) == _t("helper", "Lib")  # Other.lean is earlier, but not imported
    assert idx.lookup("helper", "Nobody", [""]) is None


def test_members_are_per_declaration():
    idx = DeclIndex()
    a, b = _t("S", "A", True, "Struct"), _t("S", "B", True, "Struct")
    idx.add(a, ["a"], path="A.lean")
    idx.add(b, ["b"], path="B.lean")
    assert idx.lookup("S.b", "B", [""]) == b and idx.lookup("S.a", "B", [""]) is None


def test_first_declarer_by_path_whatever_the_order_added():
    idx = DeclIndex()
    idx.add(_t("x", "Z"), path="Z.lean")
    idx.add(_t("x", "A"), path="A.lean")
    assert idx.public["x"] == _t("x", "A")


def _sf(path, module, src, root=""):
    rf = parse_source(src.encode(), path)
    rf.module = module
    return SourceFile(path=path, module=module, raw=rf, root=root)


def test_an_authored_instance_helper_keeps_its_own_node():
    """`def instNat.helper` is written by the user (the scanner saw it), so it is not an instance method."""
    f = _sf("M.lean", "M", "instance instNat : Inhabited Nat := ⟨0⟩\n\ndef instNat.helper : Nat := 1\n")
    deep = DeepExport(modules={("", "M")}, rows=[
        {"m": "M", "n": "instNat", "p": False, "k": "instance", "s": 1, "e": 1, "u": []},
        {"m": "M", "n": "instNat.helper", "p": False, "k": "def", "s": 3, "e": 3, "u": []},
    ])
    assert {"instNat", "instNat.helper"} <= set(_nodes(resolve([f], "lean://p", deep)))


def test_same_module_name_in_two_lake_projects_is_not_confused():
    """`a/Main.lean` built, `z/Main.lean` didn't: z keeps its scanner declarations, and a's exported rows
    don't attach to z."""
    a = _sf("a/Main.lean", "Main", "def onlyA : Nat := 0\n", root="a")
    z = _sf("z/Main.lean", "Main", "def onlyZ : Nat := 0\n", root="z")
    deep = DeepExport(modules={("a", "Main")}, rows=[
        {"m": "Main", "n": "onlyA", "p": False, "k": "def", "s": 1, "e": 1, "u": [], "r": "a"}])
    nodes = _nodes(resolve([a, z], "lean://p", deep))
    assert nodes["onlyA"].properties["file_path"] == "a/Main.lean"
    assert nodes["onlyZ"].properties["file_path"] == "z/Main.lean"


def test_exported_uses_stay_per_lake_root():
    """Both a/Main and z/Main export `run` (one node; a/Main.lean wins by path): only the winner's uses
    become its edges."""
    a = _sf("a/Main.lean", "Main", "def run : Nat := 0\ndef fromA : Nat := 0\n", root="a")
    z = _sf("z/Main.lean", "Main", "def run : Nat := 0\ndef fromZ : Nat := 0\n", root="z")
    deep = DeepExport(modules={("a", "Main"), ("z", "Main")}, rows=[
        {"m": "Main", "n": "run", "p": False, "k": "def", "s": 1, "e": 1, "u": ["fromA"], "r": "a"},
        {"m": "Main", "n": "fromA", "p": False, "k": "def", "s": 2, "e": 2, "u": [], "r": "a"},
        {"m": "Main", "n": "run", "p": False, "k": "def", "s": 1, "e": 1, "u": ["fromZ"], "r": "z"},
        {"m": "Main", "n": "fromZ", "p": False, "k": "def", "s": 2, "e": 2, "u": [], "r": "z"},
    ])
    edges = _edges(resolve([a, z], "lean://p", deep))
    assert ("run", "fromA") in edges and ("run", "fromZ") not in edges


def test_instance_methods_are_per_lake_root():
    """`instX` is an instance in root a only: z's exporter-only `def instX.go` is its own declaration."""
    a = _sf("a/Main.lean", "Main", "def onlyA : Nat := 0\n", root="a")
    z = _sf("z/Main.lean", "Main", "def onlyZ : Nat := 0\n", root="z")
    deep = DeepExport(modules={("a", "Main"), ("z", "Main")}, rows=[
        {"m": "Main", "n": "instX", "p": False, "k": "instance", "s": 1, "e": 1, "u": [], "r": "a"},
        {"m": "Main", "n": "instX.go", "p": False, "k": "def", "s": 2, "e": 2, "u": [], "r": "z"},
    ])
    assert "instX.go" in _nodes(resolve([a, z], "lean://p", deep))


def test_declarer_members_are_keyed_by_file_not_module():
    """Two Lake roots each declare `S` in a module named `Main`: each declarer's members stay its own."""
    a = _sf("a/Main.lean", "Main", "structure S where\n  a : Nat\n", root="a")
    z = _sf("z/Main.lean", "Main", "structure S where\n  b : Nat\n", root="z")
    per = set(_nodes(resolve([a, z], "lean://p"))["S"].properties["_declarer_members"])
    assert {"a/Main.lean\ta", "z/Main.lean\tb"} <= per and not any(e.startswith("Main\t") for e in per)


def test_private_declarations_of_same_named_modules_in_two_lake_projects_stay_apart():
    """#974: `a/Main.lean` and `z/Main.lean` (two Lake projects) each declare a private `helper`. Lean keeps
    them apart; so must the graph: two nodes, and each file's `go` calls its own."""
    src = "private def helper : Nat := 0\ndef go{} : Nat := helper\n"
    a = _sf("a/Main.lean", "Main", src.format("A"), root="a")
    z = _sf("z/Main.lean", "Main", src.format("Z"), root="z")
    items = list(resolve([a, z], "lean://p"))
    helpers = [n for n in _nodes(items).values() if n.properties.get("name") == "helper"]
    assert len({n.key["id"] for n in helpers}) == 2
    calls = {(e.from_key["id"], e.to_key["id"]) for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS"}
    by_file = {n.properties["file_path"]: n.key["id"] for n in helpers}
    assert ("lean://p/decl/goA", by_file["a/Main.lean"]) in calls
    assert ("lean://p/decl/goZ", by_file["z/Main.lean"]) in calls


def test_private_owner_found_in_another_lake_root():
    """A deep use of a private constant from another Lake project still binds: the caller's root first, then
    any other root declaring privates in that module."""
    from auryn.ingestors.lean.binding import DeclIndex, Target
    idx = DeclIndex()
    t = Target("helper", "Lib", True, "Function", "z")
    idx.add(t, path="z/Lib.lean")
    assert idx.owner("helper", "Lib", "a") == t
    assert idx.owner("helper._f", "Lib", "a") == t


def test_root_of_decl_id_with_a_root_holding_double_colons():
    from auryn.ingestors.lean import ids
    i = ids.decl_id("lean://p", "helper", "Main", True, root="a::b/Core")
    assert ids.root_of_decl_id(i) == "a::b/Core"


def test_root_of_decl_id_with_a_private_directory_in_the_root():
    from auryn.ingestors.lean import ids
    for root in ("vendor/private/a", "vendor/private/b"):
        assert ids.root_of_decl_id(ids.decl_id("lean://p", "h", "Main", True, root=root)) == root


def test_import_visibility_is_per_lake_root():
    """Two Lake roots each have a `Main`; only z/Main imports Lib. a/Main must not see Lib's declarations,
    and an import resolves to the importer's own root first (a's `Util`, not z's)."""
    idx = DeclIndex()
    idx.add(_t("N.value", "Lib"), path="z/Lib.lean", root="z")
    idx.add(_t("u", "Util"), path="a/Util.lean", root="a")
    idx.add(_t("u", "Util"), path="z/Util.lean", root="z")
    idx.set_imports({("a", "Main"): {"Util"}, ("z", "Main"): {"Lib", "Util"}, ("z", "Lib"): set(),
                     ("a", "Util"): set(), ("z", "Util"): set()})
    assert idx.lookup("N.value", "Main", [""], "a") is None
    assert idx.lookup("N.value", "Main", [""], "z") == _t("N.value", "Lib")
    assert ("a", "Util") in idx.visible("Main", "a") and ("z", "Util") not in idx.visible("Main", "a")
