"""Unit tests for the Swift tree-sitter parser (no FalkorDB). Confirms the empirically-derived
grammar handling (tree-sitter-swift 0.7.3): imports; the four type kinds (class/struct/enum are
one `class_declaration` discriminated by `declaration_kind`, protocol is `protocol_declaration`);
inheritance clauses; functions/methods with Swift argument labels (`to name:`, `_ count:`);
stored vs computed properties (var/let/static); initializers; enum cases (multi-per-line +
associated/raw values); extensions (members + added conformances); call extraction of every
shape (bare / method / self / static / construction / chain); and doc comments."""

from __future__ import annotations

from auryn.ingestors.swift.file_parser import parse_source


def _parse(src: str, path: str = "T.swift"):
    return parse_source(src.encode(), path)


def test_imports():
    rf = _parse("import Foundation\nimport UIKit\nimport struct Combine.Just\n")
    assert [i.name for i in rf.imports] == ["Foundation", "UIKit", "Combine"]


def test_type_kinds_and_inheritance():
    rf = _parse(
        """
        class Animal {}
        class Dog: Animal, Named {}
        struct Point: Shape {}
        enum Direction: String { case north }
        protocol Shape: Named {}
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Animal"].kind == "Class"
    assert by_name["Dog"].kind == "Class" and by_name["Dog"].inherits == ["Animal", "Named"]
    assert by_name["Point"].kind == "Struct" and by_name["Point"].inherits == ["Shape"]
    assert by_name["Direction"].kind == "Enum" and by_name["Direction"].inherits == ["String"]
    assert by_name["Shape"].kind == "Interface" and by_name["Shape"].inherits == ["Named"]


def test_functions_and_argument_labels():
    rf = _parse(
        """
        func greet(to name: String, _ count: Int, plain: Bool) -> [Int] {
            return []
        }
        func noReturn() {}
        """
    )
    by_name = {f.name: f for f in rf.functions}
    greet = by_name["greet"]
    assert greet.kind == "FUNCTION" and greet.return_type == "[Int]"
    labelled = [(p.name, p.label, p.type) for p in greet.parameters]
    assert labelled == [("name", "to", "String"), ("count", "", "Int"), ("plain", "plain", "Bool")]
    assert by_name["noReturn"].return_type is None


def test_methods_and_static():
    rf = _parse(
        """
        struct Point {
            func describe() -> String { return "p" }
            static func origin() -> Point { return Point() }
        }
        """
    )
    (pt,) = rf.types
    methods = {m.name: m for m in pt.methods}
    assert methods["describe"].kind == "METHOD" and methods["describe"].is_static is False
    assert methods["origin"].is_static is True and methods["origin"].return_type == "Point"


def test_properties_stored_computed_static_access():
    rf = _parse(
        """
        class C {
            var legs: Int = 4
            let species: String
            var area: Double { return 1.0 }
            static let shared = C()
            private var hidden: [String: Int] = [:]
        }
        """
    )
    (c,) = rf.types
    props = {p.name: p for p in c.properties}
    assert props["legs"].type == "Int" and props["legs"].is_constant is False and props["legs"].is_computed is False
    assert props["species"].type == "String" and props["species"].is_constant is True
    assert props["area"].is_computed is True and props["area"].type == "Double"
    assert props["shared"].is_static is True and props["shared"].is_constant is True
    assert props["hidden"].accessibility == "private" and props["hidden"].type == "[String: Int]"


def test_initializers():
    rf = _parse(
        """
        class C {
            init(species: String) {}
            convenience init() {}
        }
        """
    )
    (c,) = rf.types
    inits = [m for m in c.methods if m.name == "init"]
    assert len(inits) == 2
    assert all(m.kind == "INITIALIZER" and m.return_type is None for m in inits)
    assert any([p.name for p in m.parameters] == ["species"] for m in inits)
    assert any(m.parameters == [] for m in inits)


def test_enum_cases_multi_associated_raw():
    rf = _parse(
        """
        enum E: String {
            case a, b
            case named(Int, label: String)
            case raw = "R"
        }
        """
    )
    (e,) = rf.types
    cases = {m.name: m for m in e.enum_members}
    assert set(cases) == {"a", "b", "named", "raw"}
    assert cases["named"].associated_values  # captured the associated value payload
    assert cases["raw"].raw_value == '"R"'


def test_protocol_requirements():
    rf = _parse(
        """
        protocol Shape {
            var area: Double { get }
            func describe() -> String
        }
        """
    )
    (p,) = rf.types
    assert p.kind == "Interface"
    assert [m.name for m in p.methods] == ["describe"]
    assert p.methods[0].has_body is False
    assert [pr.name for pr in p.properties] == ["area"]


def test_extension_members_and_conformance():
    rf = _parse(
        """
        extension Point: Named {
            var name: String { return "pt" }
            func moved(by delta: Double) -> Point { return self }
        }
        """
    )
    assert rf.types == []
    (ext,) = rf.extensions
    assert ext.type_name == "Point" and ext.conformances == ["Named"]
    assert [m.name for m in ext.methods] == ["moved"]
    assert [p.name for p in ext.properties] == ["name"]
    # the argument label on the extension method's parameter is captured
    (delta,) = ext.methods[0].parameters
    assert (delta.name, delta.label, delta.type) == ("delta", "by", "Double")


def test_nested_types():
    rf = _parse(
        """
        struct Outer {
            struct Inner { var x: Int }
            enum Kind { case a }
        }
        """
    )
    (outer,) = rf.types
    assert outer.name == "Outer"
    nested = {t.name: t.kind for t in outer.nested_types}
    assert nested == {"Inner": "Struct", "Kind": "Enum"}


def test_call_extraction_shapes():
    rf = _parse(
        """
        func run(store: Store) {
            doThing()
            self.helper()
            store.put(1)
            Point(x: 0, y: 0)
            Logger.shared()
            a.b.deep()
        }
        """
    )
    (run,) = rf.functions
    calls = {(c.name, c.receiver) for c in run.calls}
    assert ("doThing", None) in calls          # bare call
    assert ("helper", "self") in calls          # self.method()
    assert ("put", "store") in calls            # receiver.method()
    assert ("Point", None) in calls             # construction (bare capitalized)
    assert ("shared", "Logger") in calls        # Type.static()
    assert ("deep", "b") in calls               # chain -> last segment before the call


def test_call_arguments():
    rf = _parse(
        """
        func run() async {
            none()
            labels(1, x: 2, `in`: 3)
            trailing(1) { 2 }
            onlyClosure { 1 }
            several(x: 1) { 2 } then: { 3 } _: { 4 }
            let a = await awaited(x: 1) { 2 }
            let b = 1 + added(1) { 2 }
            let c = try outer(inner(1)) { 2 }
            if condition(1) { none() }
            let d = reference(x:_:)
            subscripted[1]
        }
        """
    )
    (run,) = rf.functions
    # {}: a trailing closure, whose label is None when it's the first
    shown = {c.name: c.arguments and [f"{a.label}{{}}" if a.is_trailing_closure else a.label for a in c.arguments]
             for c in run.calls}
    assert shown == {
        "none": (),
        "labels": ["", "x", "in"],
        "trailing": ["", "None{}"],
        "onlyClosure": ["None{}"],
        "several": ["x", "None{}", "then{}", "{}"],
        "awaited": ["x", "None{}"],  # the grammar hangs these closures on the whole `await ...` or `1 + ...`
        "added": ["", "None{}"],
        "outer": ["", "None{}"],
        "inner": [""],
        "condition": [""],
        "reference": ["x", ""],
        "subscripted": None,
    }


def test_parameter_labels_and_defaults():
    rf = _parse(
        """
        func f(_ a: Int, _: Int, `in` b: Int, c: Int /* one */ = 1, d: () -> Void = {}) {
        }
        func unreadable(_ a: Int, at: Location = <#default#>) {
        }
        """
    )
    f, unreadable = rf.functions
    assert [(p.label, p.has_default) for p in f.parameters] == [
        ("", False), ("", False), ("in", False), ("c", True), ("d", True)]
    assert f.parameters_known
    assert not unreadable.parameters_known


def test_which_types_may_hold_a_closure():
    types = {
        "() -> Void": "->",
        "((Int) -> Void)?": "->",
        "(@Sendable () -> Void)!": "->",
        "@escaping @MainActor () async throws -> Void": "->",
        "Optional<() -> Void>": "->",
        "Swift.Optional<Handler>": "Handler",
        "P.Protocol": None,
        "Handler": "Handler",  # each may be a typealias of a function type
        "(Handler)?": "Handler",
        "Handler<Int>": "Handler",
        "Callbacks.Handler": "Callbacks.Handler",
        "Swift.Int": "Int",
        "sending Result<A, B>": "Result",
        "[() -> Void]": None,
        "[Int: () -> Void]": None,
        "(Int, () -> Void)": None,
        "(() -> Void).Type": None,
        "T.Type": None,
        "any P": None,
    }
    rf = _parse("\n".join(f"func f(a: {t}) {{\n}}" for t in types))
    assert {t: f.parameters[0].closure_type for t, f in zip(types, rf.functions, strict=True)} == types


def test_typealiases_at_every_level():
    rf = _parse(
        """
        typealias A = () -> Void
        struct S {
            typealias B<T> = (T) -> Void
        }
        extension S {
            typealias C = Int
        }
        """
    )
    assert rf.typealiases == ["A", "B", "C"]


def test_call_under_a_prefix_operator():
    """tree-sitter-swift 0.7.4 puts the call suffix of `!x.m(y)` on the prefix expression; the call
    must still be found, with its receiver."""
    rf = _parse(
        """
        func check(text: MIMEType, json: MIMEType) -> Bool {
            if !text.matches(json) { return false }
            report(.failure(json))
            return !isEmpty()
        }
        """
    )
    (check,) = rf.functions
    calls = {(c.name, c.receiver) for c in check.calls}
    assert ("matches", "text") in calls
    assert ("isEmpty", None) in calls
    assert ("failure", None) not in calls  # an implicit member (enum case), not a call to resolve


def test_a_deep_prefix_chain_does_not_overflow():
    """Thousands of stacked prefix operators are unwrapped in a loop, not by recursion."""
    rf = _parse("func f() {\n    if " + "! " * 3000 + "x.m() {}\n}\n")
    (f,) = rf.functions
    assert ("m", "x") in {(c.name, c.receiver) for c in f.calls}


def test_doc_comments():
    rf = _parse(
        """
        /// A drawable shape.
        /// Second line.
        class Shape {
            /// Computes the area.
            func area() -> Double { return 0 }
        }

        // not a doc for the next thing

        func loose() {}
        """
    )
    (shape,) = rf.types
    assert shape.doc == "A drawable shape.\nSecond line."
    assert shape.methods[0].doc == "Computes the area."
    assert next(f for f in rf.functions if f.name == "loose").doc == ""


def test_block_doc_comment():
    rf = _parse(
        """
        /** Widget is a drawable thing. */
        struct Widget {}
        """
    )
    (w,) = rf.types
    assert w.doc == "Widget is a drawable thing."


def test_actors_are_classes_marked_as_actors():
    rf = _parse(
        """
        public actor Store: Cache {
            var items: [Int] = []
            init(size: Int) {}
            func put(_ x: Int) { trim() }
            nonisolated func trim() {}
            actor Lock {}
        }
        distributed actor Node<S>: Peer { distributed func ping() {} }
        class Plain {}
        """
    )
    store, node, plain = rf.types
    assert [(t.name, t.kind, t.is_actor) for t in rf.types] == [
        ("Store", "Class", True), ("Node", "Class", True), ("Plain", "Class", False),
    ]
    assert store.accessibility == "public"
    assert store.inherits == ["Cache"]
    assert [p.name for p in store.properties] == ["items"]
    assert [m.name for m in store.methods] == ["init", "put", "trim"]
    assert [(t.name, t.is_actor) for t in store.nested_types] == [("Lock", True)]
    assert (node.modifiers, node.type_parameters) == (["distributed"], ["S"])
    assert [m.name for m in node.methods] == ["ping"]


def test_an_unknown_kind_of_type_is_skipped_not_fatal(monkeypatch):
    # a newer grammar can name a declaration kind this table doesn't have
    from auryn.ingestors.swift import file_parser

    monkeypatch.delitem(file_parser._TYPE_KIND, "struct")
    rf = _parse(
        """
        struct Lost { func gone() {} }
        class Kept { struct AlsoLost {}
            func f() {} }
        func g() {}
        """
    )
    assert [t.name for t in rf.types] == ["Kept"]
    assert rf.types[0].nested_types == []
    assert [m.name for m in rf.types[0].methods] == ["f"]
    assert [f.name for f in rf.functions] == ["g"]
