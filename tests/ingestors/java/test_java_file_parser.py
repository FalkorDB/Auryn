"""Unit tests for the Java tree-sitter parser (no FalkorDB). Confirms the empirically-derived
grammar handling: package/imports (incl. static + wildcard), class heritage (single superclass
vs interface list), modifiers + annotations as anon/named children, fields (incl. multi-
declarator), methods (return type, params, varargs, throws), constructors, enums, records with
components, nested types, and call/`new` extraction with receivers."""

from __future__ import annotations

from auryn.ingestors.java.file_parser import parse_source


def _parse(src: str, path: str = "T.java"):
    return parse_source(src.encode(), path)


def test_package_and_imports():
    rf = _parse(
        """
        package com.acme.app;
        import java.util.List;
        import static java.lang.Math.max;
        import com.acme.other.*;
        class T {}
        """
    )
    assert rf.package == "com.acme.app"
    by_name = {i.name: i for i in rf.imports}
    assert by_name["java.util.List"].is_static is False and by_name["java.util.List"].is_wildcard is False
    assert by_name["java.lang.Math.max"].is_static is True
    assert by_name["com.acme.other"].is_wildcard is True


def test_class_heritage_modifiers_annotations():
    rf = _parse(
        """
        package p;
        @Service
        public abstract class Widget<T> extends Base<T> implements Named, Comparable<T> {
        }
        """
    )
    (c,) = rf.types
    assert c.kind == "Class" and c.name == "Widget"
    assert c.accessibility == "public" and set(c.modifiers) >= {"public", "abstract"}
    assert c.type_parameters == ["T"]
    assert c.superclass == "Base"  # generic args stripped
    assert c.interfaces == ["Named", "Comparable"]
    assert [a.name for a in c.annotations] == ["Service"]


def test_fields_including_multi_declarator():
    rf = _parse(
        """
        class C {
          private final Store store;
          public static final int MAX = 10;
          int a, b;
        }
        """
    )
    (c,) = rf.types
    fields = {f.name: f for f in c.fields}
    assert set(fields) == {"store", "MAX", "a", "b"}  # `int a, b;` -> two fields
    assert fields["store"].accessibility == "private" and "final" in fields["store"].modifiers
    assert fields["MAX"].type == "int" and "static" in fields["MAX"].modifiers
    assert fields["a"].accessibility == "package"  # no modifier -> package-private


def test_methods_params_varargs_throws_and_constructor():
    rf = _parse(
        """
        class C {
          public C(Store store) { }
          public List<String> f(Map<String,Integer> m, int... rest) throws IOException { return null; }
          @Override
          void g() {}
        }
        """
    )
    (c,) = rf.types
    methods = {m.name: m for m in c.methods}
    assert methods["C"].kind == "CONSTRUCTOR" and methods["C"].return_type is None
    f = methods["f"]
    assert f.return_type == "List<String>"
    assert [(p.name, p.is_varargs) for p in f.parameters] == [("m", False), ("rest", True)]
    assert f.throws == ["IOException"]
    assert [a.name for a in methods["g"].annotations] == ["Override"]


def test_interface_enum_record():
    rf = _parse(
        """
        package p;
        interface Named extends Base { void greet(String who); default int size() { return 0; } }
        enum Color implements Named { RED, GREEN, BLUE; }
        record Point(int x, int y) implements Shape { int sum() { return x + y; } }
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Named"].kind == "Interface" and by_name["Named"].interfaces == ["Base"]
    assert {m.name for m in by_name["Named"].methods} == {"greet", "size"}
    assert by_name["Color"].kind == "Enum"
    assert [m.name for m in by_name["Color"].enum_members] == ["RED", "GREEN", "BLUE"]
    assert by_name["Color"].interfaces == ["Named"]
    pt = by_name["Point"]
    assert pt.kind == "Record"
    assert [(p.name, p.type) for p in pt.record_components] == [("x", "int"), ("y", "int")]
    assert pt.interfaces == ["Shape"]


def test_nested_types():
    rf = _parse("class Outer { class Inner {} static class SNested {} }")
    (outer,) = rf.types
    assert {t.name for t in outer.nested_types} == {"Inner", "SNested"}


def test_call_extraction_receiver_and_new():
    rf = _parse(
        """
        class C {
          void m(Store store) {
            foo();
            this.bar();
            store.put();
            Helper.stat();
            new Widget();
          }
        }
        """
    )
    (c,) = rf.types
    (m,) = c.methods
    calls = {(x.name, x.receiver, x.is_new) for x in m.calls}
    assert ("foo", None, False) in calls
    assert ("bar", "this", False) in calls
    assert ("put", "store", False) in calls
    assert ("stat", "Helper", False) in calls
    assert ("Widget", None, True) in calls



def test_call_receiver_local_typing_respects_scope():
    rf = _parse(
        """
        class C<K> {
          Field f;
          <T> void m(Store store, T t, K k) {
            store.put();
            { Cache store = null; store.inner(); }
            store.after();
            f.field();
            var w = new Widget<>(); w.go();
            var u = make(); u.go2();
            t.tv(); k.kv();
            for (Item it : items) it.each();
            for (var v : new Bag()) v.elem();
            list.forEach(x -> x.lam());
          }
        }
        """
    )
    (m,) = rf.types[0].methods
    got = {(c.receiver, c.name): (c.receiver_local, c.receiver_type) for c in m.calls if c.receiver}
    assert got[("store", "put")] == (True, "Store")
    assert got[("store", "inner")] == (True, "Cache")   # inner block shadows the parameter
    assert got[("store", "after")] == (True, "Store")   # ... only until its block ends
    assert got[("f", "field")] == (False, None)          # a field: typed later, in resolution
    assert got[("w", "go")] == (True, "Widget<>")
    assert got[("u", "go2")] == (True, None)             # `var` from a call: unknown
    assert got[("t", "tv")] == (True, None)              # method type variable
    assert got[("k", "kv")] == (True, None)              # class type variable
    assert got[("it", "each")] == (True, "Item")
    assert got[("v", "elem")] == (True, None)            # for-each `var`: the element type isn't written
    assert got[("x", "lam")] == (True, None)             # untyped lambda parameter


def test_call_receiver_scope_follows_java_scope_rules():
    """Each local binds only where Java puts it in scope; elsewhere the same name is the field (not a
    local), so resolution types it from the field's declaration instead of the local's."""
    rf = _parse(
        """
        class A {
          Store s; Store x; Store q; Store r; Factory second; Bag it;
          void f(Object o, Store p) {
            if (o instanceof Cache s) { s.a1(); } else { s.a2(); }
            s.a3();
            if (!(o instanceof Cache x)) return;
            x.b1();
            switch (k) { case 1: Cache q = null; q.c1(); break; }
            q.c2();
            try (Cache r = open()) { r.d1(); } catch (E e) { r.d2(); } finally { r.d3(); }
            { Cache s = null; s.e1(); } s.e1();
            Store first = second.f1(), second = null; second.f2();
            for (Item it : it.g1()) { it.g2(); }
            Runnable rr = new Runnable() { public void run() { p.h1(); } Cache p; };
            boolean b = o instanceof Cache z && z.i1();
            int w = o instanceof Cache y ? y.j1() : y.j2();
            switch (o) { case Foo ff -> ff.k1(); case Point(Bar bb, int yy) when bb.k2() -> {} default -> {} }
          }
        }
        """
    )
    (m,) = rf.types[0].methods
    got = [(c.receiver, c.name, c.receiver_local, c.receiver_type) for c in m.calls if c.receiver]
    field = (False, None)
    assert got == [
        ("s", "a1", True, "Cache"), ("s", "a2", *field), ("s", "a3", *field),  # pattern: true branch only
        ("x", "b1", True, "Cache"),            # negated pattern: in scope after the exiting `if`
        ("q", "c1", True, "Cache"), ("q", "c2", *field),  # an old-style case local ends with the switch
        ("r", "d1", True, "Cache"), ("r", "d2", *field), ("r", "d3", *field),  # resource: not in catch/finally
        ("s", "e1", True, "Cache"), ("s", "e1", *field),  # same line, different bindings: both kept
        ("second", "f1", *field), ("second", "f2", True, "Store"),  # bound at its own declarator
        ("it", "g1", *field), ("it", "g2", True, "Item"),  # for-each variable: the body, not the iterable
        ("p", "h1", True, "Cache"),            # an anonymous class's field, declared after the method
        ("z", "i1", True, "Cache"),            # `&&` right side
        ("y", "j1", True, "Cache"), ("y", "j2", *field),  # ternary: true branch only
        ("ff", "k1", True, "Foo"), ("bb", "k2", True, "Bar"),  # case patterns, incl. a record component
    ]


# -- doc comments (shared `doc` property via core.docstrings.leading_comment) ---------------


def test_class_doc_javadoc_block():
    rf = _parse(
        """
        package p;
        /**
         * Store persists widgets.
         * @author acme
         */
        public class Store {}
        """
    )
    (c,) = rf.types
    assert c.doc == "Store persists widgets.\n@author acme"


def test_method_and_constructor_doc():
    rf = _parse(
        """
        class Store {
          // Builds an empty Store.
          public Store() {}
          /** Puts a value. */
          public void put(String v) {}
          public void undocumented() {}
        }
        """
    )
    methods = {m.name: m for m in rf.types[0].methods}
    assert methods["Store"].doc == "Builds an empty Store."   # constructor, single-line //
    assert methods["put"].doc == "Puts a value."              # ordinary method, Javadoc
    assert methods["undocumented"].doc == ""


def test_doc_survives_annotation_between_comment_and_method():
    # The Javadoc sits above the method's modifiers/annotations, still a preceding sibling.
    rf = _parse(
        """
        class C {
          /** Overridden save. */
          @Override
          public void save() {}
        }
        """
    )
    (save,) = rf.types[0].methods
    assert save.doc == "Overridden save."


def test_interface_and_nested_type_doc():
    rf = _parse(
        """
        package p;
        /** A thing. */
        interface Thing {
          /** Gets it. */
          String get();
        }
        class Outer {
          /** An inner. */
          static class Inner {}
        }
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Thing"].doc == "A thing."
    (get,) = by_name["Thing"].methods
    assert get.doc == "Gets it."
    (inner,) = by_name["Outer"].nested_types
    assert inner.doc == "An inner."


def test_blank_line_between_comment_and_decl_is_not_doc():
    rf = _parse(
        """
        package p;
        // This is a stray comment, not attached.

        public class Loose {}
        """
    )
    (loose,) = rf.types
    assert loose.doc == ""


def test_colon_case_pattern_and_loop_break_scoping():
    """A colon-style case's pattern variable ends with its own group (its ordinary locals still reach
    the rest of the switch); a `break` that only leaves a nested loop/switch doesn't stop a `while`'s
    negated pattern from binding after it."""
    rf = _parse(
        """
        class A {
          Store s; Store x;
          void f(Object o, int k) {
            switch (o) { case Cache s: s.a1(); Bag n = null; break; case Integer i: s.a2(); n.a3(); break; default: s.a4(); }
            while (!(o instanceof Cache x)) { for (;;) { break; } switch (k) { case 1: break; } o = next(); }
            x.b1();
          }
          void g(Object o) {
            while (!(o instanceof Cache x)) { if (done()) break; o = next(); }
            x.b2();
          }
        }
        """
    )
    f, g = rf.types[0].methods
    got = [(c.receiver, c.name, c.receiver_local, c.receiver_type) for c in f.calls + g.calls if c.receiver]
    assert got == [
        ("s", "a1", True, "Cache"), ("s", "a2", False, None),  # the next group: the field again
        ("n", "a3", True, "Bag"),                              # an ordinary case local spans the switch
        ("s", "a4", False, None),
        ("x", "b1", True, "Cache"),   # the breaks only leave the nested for / switch
        ("x", "b2", False, None),     # a break that leaves the while: x may be unmatched after it
    ]


def test_type_variables_follow_their_declaration_and_never_shadow_a_qualified_type():
    """A local class's / generic method's own type variable is unknown in its subtree (no `T` type);
    a qualified `p.Store` is the type even where a type parameter is named `Store`."""
    rf = _parse(
        """
        class C<Store> {
          void f(p.Store q, Store s) {
            q.put(); s.put();
            class L<K> { <T extends Runnable> void g(T x, K k, p.Store y) { x.run(); k.kk(); y.yy(); } }
          }
        }
        """
    )
    (f,) = rf.types[0].methods
    got = {(c.receiver, c.name): (c.receiver_local, c.receiver_type) for c in f.calls if c.receiver}
    assert got == {
        ("q", "put"): (True, "p.Store"), ("s", "put"): (True, None),
        ("x", "run"): (True, None), ("k", "kk"): (True, None), ("y", "yy"): (True, "p.Store"),
    }


def test_an_enum_constant_body_is_a_nested_class_with_its_methods():
    """`START { int read() {...} }` is an anonymous subclass of the enum (javac's `State$1`): a
    nested Class named after the constant, extending the enum, its methods and their calls kept."""
    rf = _parse(
        """
        package org.ex;
        enum State {
            START {
                int read(int x) {
                    return helper(x) + 1;
                }
            },
            PLAIN,
            END(2) {
                int read(int x) { return x - 1; }
            };
            State() {}
            State(int n) {}
            int read(int x) { return x; }
            static int helper(int x) { return x; }
        }
        """
    )
    (state,) = rf.types
    assert [m.name for m in state.enum_members] == ["START", "PLAIN", "END"]
    bodies = {t.name: t for t in state.nested_types}
    assert sorted(bodies) == ["END", "START"]  # PLAIN has no body
    start = bodies["START"]
    assert start.kind == "Class" and start.superclass == "State"
    assert (start.line_start, start.line_end) == (4, 8)
    (read,) = start.methods
    assert (read.name, read.line_start, read.line_end) == ("read", 5, 7)
    assert [c.name for c in read.calls] == ["helper"]
