"""Unit tests for the project-wide Swift resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Exercises top-level types/functions hanging off the Project, method/property
attachment (own body + extension members, incl. cross-file), the EXTENDS/IMPLEMENTS split
(superclass vs protocol conformance vs protocol inheritance), extension-added conformance,
enum members, DEPENDS_ON type references, CALLS resolution (self method, receiver-typed
property/param, construction -> initializer, free function), import placeholders, external-call
placeholders, and the ADR 0004 cross-repo linkage keys."""

from __future__ import annotations

import pytest

from auryn.ingestors.swift import resolution
from auryn.ingestors.swift.file_parser import parse_source
from auryn.ingestors.swift.ids import project_id

_PROJ = project_id("demo")
# The root-level fixtures below (no Sources/ layout) belong to the implicit single module, named
# after the project. `tail` renders that module root as `~`, so the assertions read the same as
# before the module tier existed -- see test_swift_spm.py for the multi-target collision coverage.
_MODULE_ROOT = _PROJ + "/module/demo"


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    nodes = [i for i in items if type(i).__name__ == "GraphNode"]
    edges = [i for i in items if type(i).__name__ == "GraphEdge"]
    return nodes, edges


def _edges(edges, rel):
    def tail(k):
        return (k["id"].replace(_MODULE_ROOT, "~").replace(_PROJ + "/", "").replace(_PROJ, "~"))
    return {(tail(e.from_key), tail(e.to_key)): (e.properties or {}) for e in edges if e.rel_type == rel}


def _nodes(nodes, label):
    return {n.properties.get("name"): n for n in nodes if n.label == label}


def test_top_level_types_and_functions_hang_off_module():
    nodes, edges = _resolve({"F.swift": "class C {}\nstruct S {}\nenum E { case a }\nprotocol P {}\nfunc f() {}"})
    # The implicit single module (named after the project) holds the top-level items; `~` is it.
    assert _nodes(nodes, "Module")["demo"].key["id"] == _MODULE_ROOT
    assert ("swift://demo", _MODULE_ROOT) in {(e.from_key["id"], e.to_key["id"])
                                              for e in edges if e.rel_type == "HAS_MODULE"}
    has_type = _edges(edges, "HAS_TYPE")
    assert ("~", "~.class.c") in has_type
    assert ("~", "~.struct.s") in has_type
    assert ("~", "~.enum.e") in has_type
    assert ("~", "~.protocol.p") in has_type
    assert ("~", "~.func.f()") in _edges(edges, "HAS_FUNCTION")
    # DEFINED_IN links each type to its file
    assert any(rel[0] == "~.class.c" for rel in _edges(edges, "DEFINED_IN"))


def test_methods_and_properties_attached():
    nodes, edges = _resolve({
        "F.swift": (
            "struct Point {\n"
            "  var x: Double\n"
            "  var area: Double { return x }\n"
            "  func describe() -> String { return \"p\" }\n"
            "  init(x: Double) { self.x = x }\n"
            "}\n"
        ),
    })
    has_method = _edges(edges, "HAS_METHOD")
    assert ("~.struct.point", "~.struct.point.method.describe()") in has_method
    assert ("~.struct.point", "~.struct.point.method.init(double)") in has_method
    has_prop = _edges(edges, "HAS_PROPERTY")
    assert ("~.struct.point", "~.struct.point.property.x") in has_prop
    assert ("~.struct.point", "~.struct.point.property.area") in has_prop
    assert _nodes(nodes, "Property")["area"].properties["is_computed"] is True


def test_superclass_extends_and_protocol_implements():
    _, edges = _resolve({
        "F.swift": (
            "class Animal {}\n"
            "protocol Named {}\n"
            "class Dog: Animal, Named {}\n"
            "struct Robot: Named {}\n"
        ),
    })
    ext = _edges(edges, "EXTENDS")
    impl = _edges(edges, "IMPLEMENTS")
    assert ("~.class.dog", "~.class.animal") in ext        # superclass -> EXTENDS
    assert ("~.class.dog", "~.protocol.named") in impl     # conformance -> IMPLEMENTS
    assert ("~.struct.robot", "~.protocol.named") in impl  # struct conformance -> IMPLEMENTS


def test_protocol_inheritance_is_extends():
    _, edges = _resolve({"F.swift": "protocol Named {}\nprotocol Shape: Named {}"})
    assert ("~.protocol.shape", "~.protocol.named") in _edges(edges, "EXTENDS")


def test_extension_members_attached_and_conformance():
    # An extension in another file attaches its members to the project type, and adds a conformance.
    _, edges = _resolve({
        "a.swift": "struct Point { var x: Double }\nprotocol Named {}",
        "b.swift": "extension Point: Named {\n  var name: String { return \"pt\" }\n  func moved() -> Point { return self }\n}",
    })
    has_method = _edges(edges, "HAS_METHOD")
    has_prop = _edges(edges, "HAS_PROPERTY")
    assert ("~.struct.point", "~.struct.point.method.moved()") in has_method
    assert ("~.struct.point", "~.struct.point.property.name") in has_prop
    assert ("~.struct.point", "~.protocol.named") in _edges(edges, "IMPLEMENTS")


def test_enum_members():
    nodes, edges = _resolve({"F.swift": "enum Direction: String { case north, south }"})
    has_member = _edges(edges, "HAS_ENUM_MEMBER")
    assert ("~.enum.direction", "~.enum.direction.case.north") in has_member
    assert ("~.enum.direction", "~.enum.direction.case.south") in has_member


def test_calls_self_receiver_typed_construction_and_free():
    _, edges = _resolve({
        "F.swift": (
            "struct Store {\n"
            "  func put(_ v: Int) {}\n"
            "  func save(other: Store) {\n"
            "    other.put(1)\n"    # receiver-typed param -> Store.put
            "    self.put(2)\n"     # self.method -> Store.put (same target, deduped)
            "  }\n"
            "}\n"
            "func seed() -> Store { return build() }\n"   # free call -> build
            "func build() -> Store {\n"
            "  seed()\n"            # free call -> seed
            "  return seed()\n"
            "}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("~.struct.store.method.save(store)", "~.struct.store.method.put(int)") in calls
    assert ("~.func.build()", "~.func.seed()") in calls
    assert ("~.func.seed()", "~.func.build()") in calls
    assert all(p.get("resolution") == "name" for p in calls.values())


def test_implicit_self_bare_call_resolves_to_own_method():
    # Inside a method, an unqualified `describe()` is an implicit-self call to an own method.
    _, edges = _resolve({
        "F.swift": (
            "class Animal {\n"
            "  func speak() -> String { return describe() }\n"
            "  func describe() -> String { return \"a\" }\n"
            "}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("~.class.animal.method.speak()", "~.class.animal.method.describe()") in calls


def test_construction_resolves_to_initializer():
    _, edges = _resolve({
        "F.swift": (
            "struct Point { init(x: Int) {} }\n"
            "func make() -> Point { return Point(x: 0) }\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("~.func.make()", "~.struct.point.method.init(int)") in calls


def test_imports_surface_as_module_placeholders():
    nodes, edges = _resolve({"F.swift": "import Foundation\nimport MyLib\nclass C {}"})
    mods = _nodes(nodes, "Module")
    assert mods["Foundation"].properties["origin"] == "stdlib"
    assert mods["Foundation"].properties["resolved"] is False
    assert mods["MyLib"].properties["origin"] == "external"
    imports = {(f, t) for (f, t) in _edges(edges, "IMPORTS")}
    assert ("file/F.swift", "extern://swift/module/Foundation") in imports
    assert ("file/F.swift", "extern://swift/module/MyLib") in imports


def test_external_method_call_is_placeholder():
    # A method call on a known stdlib type surfaces as a Method placeholder (ADR 0004).
    nodes, edges = _resolve({
        "F.swift": "struct W { var s: String\n  func describe() -> String { return s.uppercased() } }",
    })
    up = _nodes(nodes, "Method")["uppercased"]
    assert up.key["id"] == "extern://swift/String.uppercased"
    assert up.properties["resolved"] is False and up.properties["origin"] == "stdlib"
    edge = _edges(edges, "CALLS")[("~.struct.w.method.describe()", "extern://swift/String.uppercased")]
    assert edge["resolution"] == "external" and edge["receiver_type"] == "String"


def test_public_callables_carry_cross_repo_linkage_key():
    nodes, _ = _resolve({
        "F.swift": (
            "public func compute() {}\n"
            "func hidden() {}\n"
            "public struct S {\n"
            "  public func make() -> S { return self }\n"
            "}\n"
        ),
    })
    fns = _nodes(nodes, "Function")
    assert fns["compute"].properties["linkage_key"] == "extern://swift/demo.compute"
    assert "linkage_key" not in fns["hidden"].properties  # internal -> not externally visible
    assert _nodes(nodes, "Method")["make"].properties["linkage_key"] == "extern://swift/S.make"


def test_depends_on_param_return_and_property_types():
    _, edges = _resolve({
        "F.swift": (
            "struct Store {}\n"
            "struct Holder { var store: Store }\n"
            "func make(x: Store) -> Store { return x }\n"
        ),
    })
    dep = _edges(edges, "DEPENDS_ON")
    assert ("~.struct.holder.property.store", "~.struct.store") in dep
    assert ("~.func.make(store)", "~.struct.store") in dep


def test_doc_property_reaches_nodes():
    nodes, _ = _resolve({
        "F.swift": (
            "/// A store.\n"
            "public class Store {\n"
            "  /// Puts a value.\n"
            "  public func put() {}\n"
            "}\n"
            "/// A free helper.\n"
            "func helper() {}\n"
        ),
    })
    assert _nodes(nodes, "Class")["Store"].properties["doc"] == "A store."
    assert _nodes(nodes, "Method")["put"].properties["doc"] == "Puts a value."
    assert _nodes(nodes, "Function")["helper"].properties["doc"] == "A free helper."


def test_nested_types_use_has_nested_type():
    _, edges = _resolve({"F.swift": "struct Outer {\n  struct Inner {}\n}"})
    assert ("~.struct.outer", "~.struct.outer.struct.inner") in _edges(edges, "HAS_NESTED_TYPE")


def _picked(definitions: str, call: str) -> list[str]:
    """The ids, below the module, that `call` in a free function links to, given `definitions`."""
    _, edges = _resolve({"a.swift": f"{definitions}\nfunc caller(n: N) {{\n    {call}\n}}\n"})
    return sorted(to.removeprefix("~.") for frm, to in _edges(edges, "CALLS") if frm == "~.func.caller(n)")


_F = """class N {
    func f(_ a: Int, _ b: Int) {}
    func f(_ a: Int) {}
    func f(x: Int) {}
    func f(_ a: Int, x: Int, y: Int = 0) {}
    func f(_ a: Int, done: () -> Void) {}
    func f(_ a: Int, start: Handler, end: Handler) {}
    func f(all: Int..., last: Int) {}
}"""


@pytest.mark.parametrize("call, signature", [
    ("n.f(1)", "int"),
    ("n.f(1, 2)", "int,int"),
    ("n.f(1, x: 2)", "int,int,int"),
    ("n.f(1, x: 2, y: 3)", "int,int,int"),
    ("n.f(1, done: g)", "int,() -> void"),
    ("n.f(1) { }", "int,() -> void"),
    ("n.f(1) { } end: { }", "int,handler,handler"),
    ("n.f(1, start: g) { }", "int,handler,handler"),
    ("n.f(all: 1, 2, 3, last: 4)", "int,int"),  # shares its id with `f(_:_:)`
    ("n.f(last: 4)", "int,int"),
    ("n.f(1, 2, 3)", None),
    ("n.f(z: 1)", None),
])
def test_a_call_links_to_the_overload_its_arguments_fit(call, signature):
    assert _picked(_F, call) == ([f"class.n.method.f({signature})"] if signature else [])


def test_initializers_and_free_functions_are_picked_by_arguments():
    inits = "class N {\n    init(_ a: Int, _ b: Int) {}\n    init(_ a: Int) {}\n}"
    assert _picked(inits, "_ = N(1)") == ["class.n.method.init(int)"]
    assert _picked(inits, "_ = N(1, 2)") == ["class.n.method.init(int,int)"]
    frees = "func g(_ a: Int, _ b: Int) {}\nfunc g(_ a: Int) {}"
    assert _picked(frees, "g(1)") == ["func.g(int)"]
    assert _picked(frees, "g(1, 2)") == ["func.g(int,int)"]
    # none of a struct's own initializers fits: it's the memberwise one, which has no node
    point = "struct P {\n    var x: Int\n}\nextension P {\n    init(polar: Int) {}\n}"
    assert _picked(point, "_ = P(x: 1)") == []


def test_overloads_that_differ_only_in_a_label_share_a_node():
    twins = "class N {\n    func f(x: Int) {}\n    func f(y: Int) {}\n}"
    assert _picked(twins, "n.f(x: 1)") == _picked(twins, "n.f(y: 1)") == ["class.n.method.f(int)"]


def test_a_trailing_closure_is_not_passed_as_a_project_type_or_a_metatype():
    overloads = """class N {
    func f(_ a: Int, as b: T.Type) {}
    func f(_ a: Int, m: Mode) {}
    func f(_ a: Int, z: (Int) -> Void) {}
}
struct Mode {
}"""
    assert _picked(overloads, "n.f(1) { }") == ["class.n.method.f(int,(int) -> void)"]


@pytest.mark.parametrize("overloads, call, signature", [
    ("func f(done: Handler<Int>) {}", "f { }", "handler<int>"),
    ("func f(_ a: Int /* none */ = 0) {}", "f()", "int"),
    ("func f(a: Swift.Int) {}", "f { }", None),
    ("func f(a: UInt8) {}", "f { }", None),
    ("func f(body: [() -> Void]) {}\nfunc f(body: Handler) {}", "f { }", "handler"),
    ("func f(start: Handler, end: Bool) {}\nfunc f(start: Handler, end: Handler) {}", "f { } end: { }",
     "handler,handler"),
    # `Handler` is a project type too, but the parameter may mean the typealias
    ("struct Handler {}\nenum Callbacks {\n    typealias Handler = () -> Void\n}\nfunc f(_ a: Callbacks.Handler) {}",
     "f { }", "callbacks.handler"),
    ("struct Handler {}\nfunc f(_ a: Library.Handler) {}", "f { }", "library.handler"),
    ("struct S {\n    struct Mode {}\n}\nfunc f(_ a: S.Mode) {}", "f { }", None),
])
def test_what_a_parameter_takes(overloads, call, signature):
    assert _picked(overloads, call) == ([f"func.f({signature})"] if signature else [])


def test_an_overload_with_unreadable_parameters_is_the_fallback():
    # the grammar can't read an editor's placeholder, so nothing is known of what that `check` takes
    overloads = "func check(_ a: Int, at: Location = <#default#>) {\n}\nfunc check(x: Int) {\n}"
    assert _picked(overloads, "check(x: 1)") == ["func.check(int)"]
    (other,) = _picked(overloads, "check(1)")
    assert other != "func.check(int)"


def test_an_own_method_hides_a_function_even_when_no_overload_fits():
    _, edges = _resolve({"a.swift": (
        "func g(_ x: Int) {}\nclass N {\n    func g(x: Int) {}\n    func own() { g(x: 1) }\n    func hidden() { g(1) }\n}\n"
    )})
    assert sorted((e.from_key["id"].rsplit(".", 1)[-1], e.to_key["id"].split("module/")[-1].split(".", 1)[-1])
                  for e in edges if e.rel_type == "CALLS") == [
        ("own()", "class.n.method.g(int)")]


def test_two_call_shapes_to_one_target_union_into_one_edge():
    # `helper()`, `self.helper()` and a call whose callee is on a continuation line, plus a call under
    # `return a + helper()` (tree-sitter-swift hangs the call suffix on the whole `a + helper`): all
    # resolve to ONE method, so ONE edge whose `lines` is every site, sorted.
    _, edges = _resolve({
        "a.swift": (
            "struct S {\n"
            "    func helper() -> Int { 1 }\n"
            "    func run() -> Int {\n"
            "        let a = helper()\n"            # 4
            "        let b = self.helper()\n"       # 5
            "        let c = self\n"
            "            .helper()\n"               # 7
            "        return a + helper()\n"         # 8
            "    }\n"
            "}\n"
        ),
    })
    calls = [e for e in edges if e.rel_type == "CALLS"]
    assert len(calls) == 1
    assert calls[0].properties["lines"] == [4, 5, 7, 8]


def test_a_method_defined_in_two_files_gets_no_lines():
    # The same Method id from two files is emitted once, but a line means nothing without its file,
    # so its CALLS edge carries an explicit `lines: None` (as every other ingestor does).
    _, edges = _resolve({
        "a.swift": "struct S {\n    func helper() {}\n    func run() {\n        helper()\n    }\n}\n",
        "b.swift": "struct S {\n    func helper() {}\n\n\n    func run() {\n        helper()\n    }\n}\n",
    })
    calls = [e for e in edges if e.rel_type == "CALLS"]
    assert len(calls) == 1
    assert "lines" in calls[0].properties and calls[0].properties["lines"] is None


def test_an_actor_is_a_class_with_members_conformances_and_calls():
    nodes, edges = _resolve({
        "Store.swift": "protocol Cache {}\nactor Store: Cache {\n  func put() { trim() }\n  func trim() {}\n}\n",
        "Ext.swift": "extension Store { func size() {} }\nfunc go(s: Store) async { await s.put() }\nclass Plain {}\n",
    })
    by_name = _nodes(nodes, "Class")
    assert by_name["Store"].properties["is_actor"] is True
    assert by_name["Plain"].properties["is_actor"] is False
    store = by_name["Store"].key["id"]
    assert {str(e.to_key["id"]).split(".method.")[-1] for e in edges
            if e.rel_type == "HAS_METHOD" and e.from_key["id"] == store} == {"put()", "trim()", "size()"}
    assert [e.from_key["id"] for e in edges if e.rel_type == "IMPLEMENTS"] == [store]
    calls = {(e.from_key["id"].rsplit(".", 1)[-1], e.to_key["id"].rsplit(".", 1)[-1])
             for e in edges if e.rel_type == "CALLS"}
    assert {("put()", "trim()"), ("go(store)", "put()")} <= calls
