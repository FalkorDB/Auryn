"""Unit tests for the project-wide C++ resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Exercises the namespace tier, EXTENDS to project types only (and the deliberate
absence of IMPLEMENTS), out-of-line `Owner::method` definitions merging into the owning class,
template-arity ids that don't collide, DEPENDS_ON type references, CALLS resolution
(receiver-typed obj./ptr->, `Class::static`, `new` -> constructor, bare -> free function), and
the C-family INCLUDES/macro edges."""

from __future__ import annotations

import re

import pytest

from auryn.core.incremental_scoped import RESOLUTION_REFS
from auryn.ingestors.cpp import resolution
from auryn.ingestors.cpp.file_parser import parse_source
from auryn.ingestors.cpp.ids import project_id

_PROJ = project_id("demo")


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    nodes = [i for i in items if type(i).__name__ == "GraphNode"]
    edges = [i for i in items if type(i).__name__ == "GraphEdge"]
    return nodes, edges


def _tail(k):
    return k["id"].replace(_PROJ + "/namespace/", "").replace(_PROJ + "/", "").replace(_PROJ, "~")


def _edges(edges, rel):
    return {(_tail(e.from_key), _tail(e.to_key)): (e.properties or {}) for e in edges if e.rel_type == rel}


def _nodes(nodes, label):
    return [n for n in nodes if n.label == label]


def _by_name(nodes, label, name):
    return next(n for n in nodes if n.label == label and n.properties.get("name") == name)


def test_namespace_hierarchy_materialized():
    _, edges = _resolve({
        "a.hpp": "namespace geo { class A {}; }",
        "b.hpp": "namespace geo::detail { class B {}; }",
    })
    assert _edges(edges, "HAS_NAMESPACE") == {("~", "geo"): {}}
    subs = set(_edges(edges, "HAS_SUBNAMESPACE"))
    assert ("geo", "geo::detail") in subs


def test_global_types_and_functions_hang_off_project():
    nodes, edges = _resolve({"t.cpp": "class T {}; int freefn() { return 0; }"})
    has_type = _edges(edges, "HAS_TYPE")
    has_func = _edges(edges, "HAS_FUNCTION")
    assert ("~", "~.class.t") in has_type            # no namespace -> Project HAS_TYPE
    assert any(f == "~" for f, _ in has_func)          # free function -> Project HAS_FUNCTION


def test_extends_project_types_only_and_no_implements():
    _, edges = _resolve({
        "base.hpp": "namespace p { class Base {}; struct Mixin {}; }",
        "der.hpp": "namespace p { class Derived : public Base, private Mixin {}; }",
        "orphan.hpp": "namespace p { class Orphan : public std::runtime_error {}; }",
    })
    ext = _edges(edges, "EXTENDS")
    assert ("p.class.derived", "p.class.base") in ext
    assert ext[("p.class.derived", "p.class.base")].get("access") == "public"
    assert ("p.class.derived", "p.struct.mixin") in ext  # multiple inheritance -> one edge per base
    assert ext[("p.class.derived", "p.struct.mixin")].get("access") == "private"
    # external bases (std::runtime_error) aren't project types -> no edge.
    assert not any("orphan" in f for f, _ in ext)
    # C++ has no interfaces: there is no IMPLEMENTS edge type at all.
    assert not any(e.rel_type == "IMPLEMENTS" for e in edges)


def test_out_of_line_member_definition_merges_into_class():
    nodes, edges = _resolve({
        "s.hpp": "namespace geo { class Shape { public: Shape(); virtual double area() const; }; }",
        "s.cpp": "namespace geo { Shape::Shape() {} double Shape::area() const { return 0.0; } }",
    })
    # The in-class declaration and the out-of-line definition collapse into ONE Method node.
    areas = [n for n in _nodes(nodes, "Method") if n.properties["name"] == "area"]
    assert len(areas) == 1
    assert areas[0].properties["defined"] is True       # the out-of-line body marks it defined
    assert areas[0].properties["is_virtual"] is True     # virtuality kept from the declaration
    # HAS_METHOD from the class points at that single merged method.
    hm = _edges(edges, "HAS_METHOD")
    assert any(f == "geo.class.shape" and t.endswith("method.area()") for f, t in hm)
    ctors = [n for n in _nodes(nodes, "Method") if n.properties["kind"] == "CONSTRUCTOR"]
    assert len(ctors) == 1 and ctors[0].properties["defined"] is True


def test_template_arity_ids_do_not_collide():
    nodes, _ = _resolve({
        "b.hpp": "namespace p { class Box {}; template <typename T> class Box2 {}; }",
    })
    ids = {n.key["id"] for n in _nodes(nodes, "Class")}
    # a plain type and a template are distinct; the template's arity is folded into the id.
    assert f"{_PROJ}/namespace/p.class.box" in ids
    assert f"{_PROJ}/namespace/p.class.box2`1" in ids
    box2 = next(n for n in _nodes(nodes, "Class") if n.properties["name"] == "Box2")
    assert box2.properties["is_template"] is True and box2.properties["type_parameters"] == ["T"]


def test_depends_on_param_return_and_field_types():
    _, edges = _resolve({
        "p.hpp": "namespace p { struct Store {}; class Main { Store s_; public: Store make(Store x); }; }",
    })
    dep = _edges(edges, "DEPENDS_ON")
    assert any(f.endswith("field.s_") and t == "p.struct.store" for f, t in dep)
    assert any(f.endswith("method.make(store)") and t == "p.struct.store" for f, t in dep)


def test_depends_on_reads_no_parameter_name_as_a_type():
    _, edges = _resolve({
        "a.cpp": (
            "struct Wide {};\n"
            "void wrap(const Wide& value) {}\n"
            "void visit(void (*cb)(int count, Wide& value)) {}\n"
            "class Main { void put(Wide&& value); Wide& count(int /* value */ n); };\n"
        ),
        "b.hpp": "namespace q { struct value { int x; }; struct count { int y; }; }",
    })
    assert set(_edges(edges, "DEPENDS_ON")) == {
        ("~.func.wrap(const wide&)", "~.struct.wide"),
        ("~.func.visit(void (*)(int, wide&))", "~.struct.wide"),
        ("~.class.main.method.put(wide&&)", "~.struct.wide"),
        ("~.class.main.method.count(int)", "~.struct.wide"),
    }


def test_declaration_and_definition_naming_a_reference_differently_are_one_node():
    nodes, _ = _resolve({
        "s.hpp": "struct Wide {}; class S { void put(const Wide& w); }; void run(const Wide& w);",
        "s.cpp": '#include "s.hpp"\nvoid S::put(const Wide& value) {}\nvoid run(const Wide& value) {}\n',
    })
    assert [n.properties["defined"] for n in _nodes(nodes, "Method")] == [True]
    assert len(_nodes(nodes, "Function")) == 1
    assert {n.properties["name"] for n in _nodes(nodes, "Parameter")} == {"value"}


def test_calls_receiver_scope_new_and_bare_free_function():
    _, edges = _resolve({
        "h.hpp": (
            "namespace p {"
            " struct Store { void put(); };"
            " Store makeStore();"
            " class Widget {"
            "   Store store_;"
            "  public:"
            "   Widget(Store s);"
            "   void save(Store* other);"
            "   static int limit();"
            " };"
            "}"
        ),
        "c.cpp": (
            "namespace p {"
            " Store makeStore() { return Store(); }"
            " Widget::Widget(Store s) : store_(s) {}"
            " void Widget::save(Store* other) {"
            "   store_.put();"          # obj.method(): field store_ (Store) -> Store::put
            "   other->put();"          # ptr->method(): param other (Store*) -> Store::put
            "   Widget::limit();"       # Class::static() -> Widget::limit
            "   Store* z = new Store();"  # new Class() -> Store's ctor (none declared -> no edge)
            "   makeStore();"           # bare -> free function
            " }"
            "}"
        ),
    })
    calls = _edges(edges, "CALLS")
    save_calls = {(f, t): p for (f, t), p in calls.items() if "widget.method.save" in f}
    assert any(t.endswith("store.method.put()") for _f, t in save_calls)           # obj. and ptr-> both -> Store::put
    assert any(save_calls[k].get("receiver_type") == "Store" for k in save_calls)
    assert any(t.endswith("widget.method.limit()") for _f, t in save_calls)         # Class::static()
    assert any(t.endswith("func.makestore()") for _f, t in save_calls)              # bare -> free function


def test_includes_and_macros():
    _, edges = _resolve({
        "geometry.hpp": "#define MAX 10\nnamespace g { class A {}; }",
        "main.cpp": "#include \"geometry.hpp\"\n#include <vector>\nint main() { return 0; }",
    })
    inc = _edges(edges, "INCLUDES")
    assert any(f.endswith("file/main.cpp") and t.endswith("file/geometry.hpp") for f, t in inc)
    # <vector> is a system header outside the project -> no File node, no INCLUDES edge.
    assert not any("vector" in t for _f, t in inc)
    defines = _edges(edges, "DEFINES")
    assert any(t.endswith("macro.MAX") for _f, t in defines)


def test_doc_property_reaches_nodes():
    nodes, _ = _resolve({
        "store.hpp": (
            "// Store persists widgets.\n"
            "class Store {\n"
            "public:\n"
            "    // put stores a value.\n"
            "    void put(int v);\n"
            "};\n"
            "// make builds a Store.\n"
            "Store make() { return Store(); }\n"
        ),
    })
    assert _by_name(nodes, "Class", "Store").properties["doc"] == "Store persists widgets."
    assert _by_name(nodes, "Method", "put").properties["doc"] == "put stores a value."
    assert _by_name(nodes, "Function", "make").properties["doc"] == "make builds a Store."


# -- receiver typing: member + constructor calls on locals/params, into and out of the project ----

_LIB = (
    "namespace p {"
    " struct Store { Store(...); void put(); };"
    " Store makeStore();"
    "}"
)


def _calls_from(edges, caller_fragment: str) -> dict:
    """{callee tail: CALLS props} for every call out of the callable whose id contains `caller_fragment`.
    The props leave out the call-site `lines`, which the call-line tests pin (#950)."""
    return {t: {k: v for k, v in p.items() if k != "lines"}
            for (f, t), p in _edges(edges, "CALLS").items() if caller_fragment in f}


def _extern(nodes, qualified: str):
    return next((n for n in nodes if n.key["id"] == f"extern://cpp/{qualified}"), None)


def test_member_call_on_local_of_project_type():
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": "namespace p { void run() { Store s; s.put(); } }"})
    calls = _calls_from(edges, "func.run()")
    assert calls["p.struct.store.method.put()"] == {"resolution": "name", "receiver_type": "Store"}


def test_member_call_on_external_type_names_its_class():
    nodes, edges = _resolve({"c.cpp": (
        "#include <string>\n"
        "void run() { lib::Client c; c.send(); std::string s; s.size(); }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert calls["extern://cpp/lib::Client::send"] == {"resolution": "external", "receiver_type": "Client"}
    assert calls["extern://cpp/std::string::size"] == {"resolution": "external", "receiver_type": "string"}
    send = _extern(nodes, "lib::Client::send")
    assert send.label == "Function"  # the same placeholder shape as a `lib::Client::send()` call names
    assert send.properties == {"name": "send", "qualified_name": "lib::Client::send", "resolved": False,
                               "origin": "external", "linkage_key": "extern://cpp/lib::Client::send"}
    assert _extern(nodes, "std::string::size").properties["origin"] == "stdlib"


def test_pointer_arrow_and_smart_pointers():
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p {"
        " void raw() { Store* raw = nullptr; raw->put(); }"
        " void uniq() { std::unique_ptr<Store> up; up->put(); up.reset(); }"
        " void ext() { lib::Client* c = nullptr; c->send(); }"
        " void notptr() { Store s; s->put(); }"   # `->` on a non-pointer: unknowable, no guess
        "}"
    )})
    put = "p.struct.store.method.put()"
    assert set(_calls_from(edges, "func.raw()")) == {put}
    # `->` reaches the pointee; `.` on the smart pointer is ITS member
    assert set(_calls_from(edges, "func.uniq()")) == {put, "extern://cpp/std::unique_ptr::reset"}
    assert set(_calls_from(edges, "func.ext()")) == {"extern://cpp/lib::Client::send"}
    assert set(_calls_from(edges, "func.notptr()")) == set()


def test_reference_and_pointer_parameters():
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p {"
        " void a(const Store& s) { s.put(); }"
        " void b(Store&& s) { s.put(); }"
        " void c(const lib::Client& cl, lib::Client* cp) { cl.send(); cp->close(); }"
        "}"
    )})
    assert "p.struct.store.method.put()" in _calls_from(edges, "func.a(")
    assert "p.struct.store.method.put()" in _calls_from(edges, "func.b(")
    assert set(_calls_from(edges, "func.c(")) == {"extern://cpp/lib::Client::send", "extern://cpp/lib::Client::close"}


def test_auto_from_new_and_smart_pointer_factories():
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p {"
        " void a() { auto a = new Store(); a->put(); }"
        " void u() { auto u = std::make_unique<Store>(); u->put(); }"
        " void s() { auto s = std::make_shared<lib::Client>(); s->send(); }"
        " void v() { auto v = Store(); v.put(); }"            # `auto x = T(..)`, T a project type: trusted
        " void w() { auto w = lib::Widget{}; w.draw(); }"      # `T{..}` is unambiguously a type
        " void r(Store& v) { const auto& r = v; r.put(); }"   # copies v's type
        " void mine() { auto m = mine::make_unique<Store>(); m->put(); }"  # not std's: may return anything
        "}"
    )})
    put, ctor = "p.struct.store.method.put()", "p.struct.store.method.store()"
    assert set(_calls_from(edges, "func.a()")) == {put, ctor}
    assert put in _calls_from(edges, "func.u()")
    assert "extern://cpp/lib::Client::send" in _calls_from(edges, "func.s()")
    assert set(_calls_from(edges, "func.v()")) == {put, ctor}  # `Store()` constructs, as `new Store()` does
    assert set(_calls_from(edges, "func.w()")) == {"extern://cpp/lib::Widget::draw", "extern://cpp/lib::Widget::Widget"}
    assert set(_calls_from(edges, "func.r(")) == {put}
    assert put not in _calls_from(edges, "func.mine()")


def test_constructor_calls_of_external_and_project_types():
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p {"
        " void run() {"
        "  lib::Client a(1); lib::Client b{2}; lib::Pool* q = new lib::Pool(3);"
        "  lib::Quiet quiet;"                     # default construction isn't recorded (no call written)
        " }"
        " void braces() { Store t{}; }"
        " void parens(Slice buf) { Store k(buf); }"  # tree-sitter reads `(buf)` as a parameter list
        " void call() { Store c(lib::seed()); }"      # ... and `(f())` as a function-typed parameter
        "}"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "extern://cpp/lib::Client::Client" in calls
    assert "extern://cpp/lib::Pool::Pool" in calls
    assert not any("Quiet" in t for t in calls)
    ctor = "p.struct.store.method.store()"
    assert _calls_from(edges, "func.braces()") == {ctor: {"resolution": "name"}}  # the project ctor, as `new`
    assert set(_calls_from(edges, "func.parens(")) == {ctor}
    assert ctor in _calls_from(edges, "func.call()")


def test_a_function_declaration_constructs_nothing():
    # The most vexing parse: each of these DECLARES a function returning Store; none builds one.
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p { void run() { Store s(); Store f(int); Store g(Store other); Store h(const Store&); } }"
    )})
    assert _calls_from(edges, "func.run()") == {}


def test_constructor_temporaries_of_project_types():
    # `Foo(..)` names a project class: its constructor, not an `extern://cpp/Foo` placeholder.
    _, edges = _resolve({"h.hpp": _LIB + "namespace p { struct Plain { void go(); }; int helper(); }", "c.cpp": (
        "namespace p {"
        " void temp() { use(Store(1)); }"
        " void qualified() { use(p::Store(1)); }"
        " void implicit() { Plain(); auto x = Plain(); x.go(); }"  # no declared ctor: nothing to call
        " void fn() { helper(); }"                                 # a free function stays a function
        "}"
    )})
    ctor = "p.struct.store.method.store()"
    assert ctor in _calls_from(edges, "func.temp()")
    assert ctor in _calls_from(edges, "func.qualified()")
    assert set(_calls_from(edges, "func.implicit()")) == {"p.struct.plain.method.go()"}
    assert set(_calls_from(edges, "func.fn()")) == {"p.func.helper()"}


def test_inner_declaration_shadows_param_and_field():
    _, edges = _resolve({"h.hpp": (
        "namespace p {"
        " struct Store { void put(); };"
        " class Owner { Store store_; void work(Store s); };"
        "}"
    ), "c.cpp": (
        "namespace p {"
        " void Owner::work(Store s) {"
        "   { lib::Client s; s.put(); }"          # block-local s shadows the Store param
        "   lib::Client store_; store_.put();"     # local shadows the Store field
        " }"
        "}"
    )})
    calls = _calls_from(edges, "method.work(")
    assert set(calls) == {"extern://cpp/lib::Client::put"}  # never Store::put


def test_untyped_receiver_binds_nothing():
    nodes, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p { void run(Holder h) {"
        " auto x = make(); x.put();"              # `make` may return anything
        " auto y = lib::build(); y.put();"         # qualified, still maybe a function
        " h.inner.put(); makeStore().put();"       # receiver expressions
        "} }"
    )})
    calls = _calls_from(edges, "func.run(")
    assert not any(t.endswith("method.put()") for t in calls)  # no edge to the same-named project method
    assert not any(t.endswith("::put") or t == "extern://cpp/put" for t in calls)  # and no invented type
    assert "extern://cpp/Holder::put" not in calls and "extern://cpp/make::put" not in calls


def test_template_parameter_receiver_is_not_a_class():
    _, edges = _resolve({"c.cpp": (
        "template <typename T> void run(T t, T* p) { t.put(); p->put(); }"
        "template <typename T> class Box { T* item_; void go() { item_->put(); } };"
    )})
    assert not any("put" in t for _f, t in _edges(edges, "CALLS"))


def test_using_declarations_and_namespace_aliases_qualify_external_types():
    _, edges = _resolve({"c.cpp": (
        "using lib::Client;\n"
        "namespace fs = std::filesystem;\n"
        "using namespace std;\n"
        "void run() { Client c; c.send(); fs::path p; p.string(); string s; s.size(); }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "extern://cpp/lib::Client::send" in calls
    assert "extern://cpp/std::filesystem::path::string" in calls
    # A `using namespace` directive can't say where `string` comes from -> named as written.
    assert "extern://cpp/string::size" in calls


def test_qualified_external_type_never_lands_on_same_named_project_type():
    _, edges = _resolve({"c.cpp": (
        "namespace app { class string { public: int size(); }; }"
        "void run() { std::string s; s.size(); app::string t; t.size(); }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "extern://cpp/std::string::size" in calls
    assert "app.class.string.method.size()" in calls


def test_cast_and_this_member_receivers():
    _, edges = _resolve({"h.hpp": (
        "namespace p {"
        " struct Store { void put(); };"
        " class Owner { Store store_; Store* next_; void work(void* raw); };"
        "}"
    ), "c.cpp": (
        "namespace p {"
        " void Owner::work(void* raw) {"
        "   static_cast<Store*>(raw)->put();"     # a cast names its target type
        "   this->store_.put(); this->next_->put();"  # `this->f` is the field, whatever a local is called
        "   reinterpret_cast<lib::Ctx*>(raw)->bind();"
        " }"
        "}"
    )})
    calls = _calls_from(edges, "method.work(")
    assert set(calls) == {"p.struct.store.method.put()", "extern://cpp/lib::Ctx::bind"}


def test_declarations_bind_in_source_order():
    _, edges = _resolve({"h.hpp": (
        "namespace p {"
        " struct Item { void go(); };"
        " struct Bag { Item* items(); };"
        " struct Widget { int m(); Widget(); Widget(int); };"
        "}"
    ), "c.cpp": (
        "namespace p {"
        " void loop(Bag& x) { for (Item x : x.items()) { x.go(); } }"  # the range sees the Bag parameter
        " void pair() { Widget a{}, b{a.m()}; }"                       # `a` is in scope in `b`'s initializer
        "}"
    )})
    assert set(_calls_from(edges, "func.loop(")) == {"p.struct.bag.method.items()", "p.struct.item.method.go()"}
    assert "p.struct.widget.method.m()" in _calls_from(edges, "func.pair()")


def test_body_using_declarations_are_block_scoped():
    _, edges = _resolve({"c.cpp": (
        "namespace a { struct Widget { void go(); }; }"
        "namespace b { struct Widget { void go(); }; }"
        "struct Client { void send(); };"
        "namespace lib { struct Client { void send(); }; }"
        "void two() { { using a::Widget; Widget x; x.go(); } { using b::Widget; Widget y; y.go(); } }"
        "void later() { Client c; c.send(); { using lib::Client; } Client d; d.send(); }"
        "void decl() { Client c; using lib::Client; c.send(); }"  # c's type was named before the using
    )})
    assert set(_calls_from(edges, "func.two()")) == {"a.struct.widget.method.go()", "b.struct.widget.method.go()"}
    assert set(_calls_from(edges, "func.later()")) == {"~.struct.client.method.send()"}
    assert set(_calls_from(edges, "func.decl()")) == {"~.struct.client.method.send()"}


def test_field_type_resolves_in_the_class_context_not_the_methods():
    _, edges = _resolve({"h.hpp": (
        "struct Client { void send(); };"
        "namespace lib { struct Client { void send(); }; }"
        "class Owner { Client field; void work(); };"
    ), "c.cpp": "using lib::Client;\nvoid Owner::work() { field.send(); Client local; local.send(); }"})
    assert set(_calls_from(edges, "method.work(")) == {"~.struct.client.method.send()",  # the field: global Client
                                                        "lib.struct.client.method.send()"}  # the local


def test_globally_qualified_type_skips_the_callers_namespace():
    _, edges = _resolve({"c.cpp": (
        "struct Client { void send(); };"
        "namespace app { struct Client { void send(); };"
        " void g(::Client& c) { c.send(); }"
        " void l(Client& c) { c.send(); } }"
        "void x(::lib::Remote& r) { r.ping(); }"
    )})
    assert set(_calls_from(edges, "func.g(")) == {"~.struct.client.method.send()"}
    assert set(_calls_from(edges, "func.l(")) == {"app.struct.client.method.send()"}
    assert set(_calls_from(edges, "func.x(")) == {"extern://cpp/lib::Remote::ping"}  # `::` isn't part of the key


def test_template_parameters_shadow_imports_and_defaults_count():
    _, edges = _resolve({"c.cpp": (
        "namespace lib { struct T { void go(); }; }"
        "using lib::T;\n"
        "template <class T> void dep(T x) { x.go(); }"
        "template <class U = int> void dflt(U u) { u.go(); }"
        "template <typename... Us> void pack(Us... us) { }"
        "void plain(T t) { t.go(); }"  # not a template: the import applies
    )})
    assert _calls_from(edges, "func.dep(") == {}
    assert _calls_from(edges, "func.dflt(") == {}
    assert set(_calls_from(edges, "func.plain(")) == {"lib.struct.t.method.go()"}


def test_namespace_alias_names_placeholders_by_their_real_scope():
    _, edges = _resolve({"c.cpp": (
        "namespace fs = std::filesystem;\n"
        "void run() { fs::exists(); auto g = fs::path(3); }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "extern://cpp/std::filesystem::exists" in calls
    assert "extern://cpp/std::filesystem::path" in calls


def test_callables_record_the_types_their_calls_resolve_through():
    # The hidden resolution refs name every project class a call went through -- even one lacking the member --
    # so a resync can find the caller when that class gains, loses or leaves members. It is bookkeeping, not
    # graph structure: no DEPENDS_ON beyond the signature's.
    nodes, edges = _resolve({"h.hpp": _LIB + "namespace p { struct Other { }; }", "c.cpp": (
        "namespace p {"
        " void run(Store s) { Other o; o.missing(); Store t{}; s.put(); }"
        " void none() { int x = 1; }"
        "}"
    )})
    run = next(n for n in nodes if n.label == "Function" and n.properties.get("name") == "run")
    refs = RESOLUTION_REFS
    assert [_tail({"id": t}) for t in run.properties[refs]] == ["p.struct.other", "p.struct.store"]
    assert next(n for n in nodes if n.properties.get("name") == "none").properties[refs] is None
    assert {t for (f, t) in _edges(edges, "DEPENDS_ON") if "func.run(" in f} == {"p.struct.store"}  # signature only
    assert not any(t.endswith("missing") or "missing()" in t for t in _calls_from(edges, "func.run("))


def test_a_method_records_types_but_not_its_own_class():
    nodes, _ = _resolve({"h.hpp": _LIB + "namespace p { struct Self { void a(); void b(); Store s_; }; }",
                         "c.cpp": "namespace p { void Self::a() { Self other; other.b(); s_.put(); } }"})
    a = next(n for n in nodes if n.label == "Method" and n.properties.get("name") == "a")
    assert [_tail({"id": t}) for t in a.properties[RESOLUTION_REFS]] == ["p.struct.store"]


def test_placeholder_keys_use_the_whole_qualifier_and_using_declarations():
    _, edges = _resolve({"c.cpp": (
        "using lib::helper;\n"
        "using lib::Client;\n"
        "void run(Client::Handle& h) { lib::net::Client::create(); helper(); Client::create(); h.send(); }"
    )})
    calls = set(_calls_from(edges, "func.run("))
    assert calls == {"extern://cpp/lib::net::Client::create",  # not `Client::create`
                     "extern://cpp/lib::helper",               # the using-declaration names the bare call
                     "extern://cpp/lib::Client::create",       # ...and the head of a qualified one
                     "extern://cpp/lib::Client::Handle::send"}  # ...and the head of a qualified type


def test_lambda_and_catch_parameters_see_the_body_alias():
    _, edges = _resolve({"c.cpp": (
        "void run() { namespace fs = std::filesystem;"
        " [](fs::path x) { x.stem(); };"
        " try {} catch (const fs::filesystem_error& e) { e.what(); } }"
    )})
    calls = set(_calls_from(edges, "func.run()"))
    assert {"extern://cpp/std::filesystem::path::stem", "extern://cpp/std::filesystem::filesystem_error::what"} <= calls


def test_structured_binding_elements_are_untyped():
    _, edges = _resolve({"c.cpp": (
        "struct Leaf { void go(); };"
        "struct Pair { Leaf a; Leaf b; void go(); };"
        "void elems(Pair p) { auto [x, y] = p; x.go(); y.go(); }"
        "void whole(Pair p) { auto q = p; q.go(); }"
    )})
    assert _calls_from(edges, "func.elems(") == {}                               # an element isn't a Pair
    assert set(_calls_from(edges, "func.whole(")) == {"~.struct.pair.method.go()"}  # a whole-object copy is


def test_reopened_namespace_keeps_its_alias_and_alias_chains_expand():
    _, edges = _resolve({"c.cpp": (
        "namespace app { namespace svc = lib; }"
        "namespace app { void run(svc::Client* c) { c->send(); } }"
        "namespace other { void run(svc::Client* c) { c->send(); } }"  # the alias stays inside `app`
        "namespace a = std;\n"
        "namespace b = a::filesystem;\n"
        "namespace c = b;\n"
        "void chain(b::path p, c::path q) { p.stem(); q.stem(); }"
    )})
    assert set(_calls_from(edges, "app.func.run(")) == {"extern://cpp/lib::Client::send"}
    assert set(_calls_from(edges, "other.func.run(")) == {"extern://cpp/svc::Client::send"}
    assert set(_calls_from(edges, "func.chain(")) == {"extern://cpp/std::filesystem::path::stem"}


def test_template_parameter_construction_binds_nothing():
    _, edges = _resolve({"c.cpp": (
        "struct T { T(); };"
        "template <class T> void dep() { consume(T()); }"
        "void concrete() { consume(T()); }"
    )})
    assert set(_calls_from(edges, "func.dep(")) == {"extern://cpp/consume"}
    assert "~.struct.t.method.t()" in _calls_from(edges, "func.concrete(")


def test_qualified_call_names_its_class_by_the_whole_qualifier():
    _, edges = _resolve({"c.cpp": (
        "namespace app { struct string { static void size(); };"
        " struct Client { static void create(); };"
        " void f() { std::string::size(); lib::net::Client::create(); string::size(); } }"
    )})
    assert set(_calls_from(edges, "app.func.f(")) == {
        "extern://cpp/std::string::size", "extern://cpp/lib::net::Client::create",  # not app::string / app::Client
        "app.struct.string.method.size()"}                                            # the unqualified one is


def test_relative_qualifier_resolves_from_the_callers_scopes_then_global():
    _, edges = _resolve({"c.cpp": (
        "namespace vendor { namespace std { struct string { void size(); }; }"
        " void inner(std::string& s) { s.size(); } }"     # inside vendor: vendor::std::string
        "void outer(std::string& s) { s.size(); }"         # global: the real std::string
    )})
    assert set(_calls_from(edges, "vendor.func.inner(")) == {"vendor::std.struct.string.method.size()"}
    assert set(_calls_from(edges, "func.outer(")) == {"extern://cpp/std::string::size"}


def test_a_call_through_a_local_never_guesses_a_constructor():
    _, edges = _resolve({"c.cpp": (
        "struct Foo { Foo(); void go(); };"
        "void run(Factory Foo) { auto x = Foo(); x.go(); Foo(); }"
        "void plain() { auto y = Foo(); y.go(); }"
    )})
    assert _calls_from(edges, "func.run(") == {}
    assert set(_calls_from(edges, "func.plain(")) == {"~.struct.foo.method.foo()", "~.struct.foo.method.go()"}


def test_using_declaration_through_a_namespace_alias_is_expanded():
    _, edges = _resolve({"c.cpp": (
        "namespace fs = std::filesystem;\n"
        "using fs::path;\n"
        "void run(path p) { p.empty(); }"
    )})
    assert set(_calls_from(edges, "func.run(")) == {"extern://cpp/std::filesystem::path::empty"}


def test_field_type_keeps_the_class_template_scope():
    _, edges = _resolve({"h.hpp": (
        "struct T { void go(); };"
        "struct Owner { T field; template <class T> void run(); };"
    ), "c.cpp": "template <class T> void Owner::run() { field.go(); }"})
    assert set(_calls_from(edges, "method.run(")) == {"~.struct.t.method.go()"}


def test_compact_nested_namespace_sees_the_outer_alias():
    _, edges = _resolve({"c.cpp": (
        "namespace lib { struct Client { void send(); }; }"
        "namespace app { namespace svc = lib; }"
        "namespace app::ui { void run(svc::Client& c) { c.send(); } }"
    )})
    assert set(_calls_from(edges, "app::ui.func.run(")) == {"lib.struct.client.method.send()"}


def test_constructor_fallback_records_its_name():
    from auryn.ingestors.cpp.resolution import constructor_name_key

    nodes, _ = _resolve({"c.cpp": "struct Widget { Widget(int); };\nnamespace app { void run() { Widget(1); } }"})
    run = next(n for n in nodes if n.label == "Function" and n.properties.get("name") == "run")
    assert constructor_name_key("Widget") in run.properties[RESOLUTION_REFS]


def test_dependent_qualified_call_binds_nothing():
    _, edges = _resolve({"c.cpp": "void go();\ntemplate <class T> void run() { T::go(); }"})
    assert _calls_from(edges, "func.run(") == {}  # neither ::go nor extern://cpp/T::go


def test_qualified_call_never_binds_by_bare_name():
    _, edges = _resolve({"c.cpp": (
        "namespace other { void size(); void create(); }"
        "struct Client { void send(); };"
        "void f() { std::string::size(); Client::create(); other::size(); }"
    )})
    assert set(_calls_from(edges, "func.f(")) == {  # Client has no create(): nothing, not other::create
        "extern://cpp/std::string::size", "other.func.size()"}


def test_this_call_stops_at_the_class():
    _, edges = _resolve({"c.cpp": "void m();\nstruct A { void run() { this->m(); } };"})
    assert _calls_from(edges, "method.run(") == {}  # not ::m, not extern://cpp/m


_TWO_LIBS = ("namespace lib { struct Client { static void make(); void send(); }; }"
             "namespace app { namespace lib { struct Client { static void make(); void send(); }; } }")


def test_leading_scope_operator_call_is_global():
    _, edges = _resolve({"c.cpp": _TWO_LIBS + "namespace app { void run() { ::lib::Client::make(); } }"})
    assert set(_calls_from(edges, "app.func.run(")) == {"lib.struct.client.method.make()"}


def test_leading_scope_operator_using_declaration_is_global():
    _, edges = _resolve({"c.cpp": _TWO_LIBS + "namespace app { using ::lib::Client; void use(Client& c) { c.send(); } }"})
    assert set(_calls_from(edges, "app.func.use(")) == {"lib.struct.client.method.send()"}


def test_namespace_alias_is_looked_up_where_it_is_declared():
    _, edges = _resolve({"c.cpp": (
        "namespace lib { struct Client { void send(); }; }"
        "namespace svc = lib;"
        "namespace app { namespace lib { struct Client { void send(); }; }"
        " void run(svc::Client& c) { c.send(); } }"
    )})
    assert set(_calls_from(edges, "app.func.run(")) == {"lib.struct.client.method.send()"}  # not app::lib's


def test_unqualified_type_searches_enclosing_scopes_first():
    _, edges = _resolve({"c.cpp": (
        "namespace aaa { struct Client { void send(); }; }"
        "namespace app { struct Client { void send(); }; namespace ui { void run(Client& c) { c.send(); } } }"
        "struct Client { void send(); };"
        "namespace x { void amb(Client& c) { c.send(); } }"
    )})
    assert set(_calls_from(edges, "app::ui.func.run(")) == {"app.struct.client.method.send()"}
    assert set(_calls_from(edges, "x.func.amb(")) == {"~.struct.client.method.send()"}  # the global one


def test_ambiguous_unqualified_type_binds_nothing():
    _, edges = _resolve({"c.cpp": (
        "namespace aaa { struct Client { void send(); }; }"
        "namespace bbb { struct Client { void send(); }; }"
        "namespace app { void run(Client& c) { c.send(); } }"
    )})
    assert _calls_from(edges, "app.func.run(") == {}


def test_auto_from_a_function_call_is_not_a_constructor_guess():
    _, edges = _resolve({"c.cpp": (
        "struct Widget { void go(); };"
        "namespace app { int Widget(int); void run() { auto x = Widget(1); x.go(); } }"
    )})
    assert set(_calls_from(edges, "app.func.run(")) == {"app.func.widget(int)"}  # no ::Widget::go


def test_vexing_parse_with_a_type_argument_declares_a_function():
    _, edges = _resolve({"c.cpp": (
        "struct Arg {}; struct Widget { Widget(int); };"
        "void decl() { Widget make(Arg); }"
        "void built(int buf) { Widget w(buf); }"
    )})
    assert _calls_from(edges, "func.decl(") == {}
    assert set(_calls_from(edges, "func.built(")) == {"~.struct.widget.method.widget(int)"}


def test_rooted_bare_call_is_global():
    _, edges = _resolve({"c.cpp": "void f();\nnamespace app { void f(); void run() { ::f(); } }"})
    assert set(_calls_from(edges, "app.func.run(")) == {"~.func.f()"}  # not app::f


def test_qualified_definition_attaches_by_its_whole_owner_scope():
    nodes, _ = _resolve({"c.cpp": (
        "struct Widget3 { Widget3(int); };"
        "namespace app { void run(); }"
        "namespace lib { struct C { void m(); }; }"
        "void app::Widget3(int n) {}"   # namespace app's function, not the unrelated ::Widget3's constructor
        "void lib::C::m() {}"
    )})
    ids_ = {_tail(n.key) for n in nodes}
    assert "app.func.widget3(int)" in ids_
    assert not any(i.startswith("~.func.widget3") for i in ids_)
    assert "lib.struct.c.method.m()" in ids_ and not any(".func.m(" in i for i in ids_)


def test_template_owner_attaches_and_unmodelled_nested_owner_stays_in_its_namespace():
    nodes, _ = _resolve({"c.h": (
        "namespace leveldb { template <class K> class Box { public: void put(); };"
        " template <class K> void Box<K>::put() {}"
        " template <class K> void Box<K>::Iter::next() {} }"
    )})
    ids_ = {_tail(n.key) for n in nodes}
    assert any(i.startswith("leveldb.class.box") and i.endswith(".method.put()") for i in ids_)
    assert "leveldb.func.next()" in ids_  # Box<K>::Iter isn't modelled: no `Box<K>::Iter` namespace
    assert not any("box" in i and ".func." in i for i in ids_)
    assert "leveldb.func.put()" not in ids_  # no duplicate free-function fallback for Box<K>::put


def test_definition_through_an_unknown_class_stays_in_its_namespace():
    nodes, _ = _resolve({"c.cpp": (
        "namespace app { void other(); }"
        "namespace app { void ExternalOuter::Inner::run() {} }"  # not a project class, not a namespace
        "void app::helper() {}"                                   # a project namespace
    )})
    ids_ = {_tail(n.key) for n in nodes}
    assert "app.func.run()" in ids_ and not any("externalouter" in i for i in ids_)
    assert "app.func.helper()" in ids_

def _calls(edges, caller_tail):
    return {_tail(e.to_key): e.properties.get("lines", "ABSENT") for e in edges
            if e.rel_type == "CALLS" and f"{caller_tail}(" in _tail(e.from_key)}


def test_calls_lines_are_at_the_callee_identifier_for_multiline_calls():
    """`ns::\\n f()` and `p\\n ->m()` anchor at the last name token's line; sites union onto one edge (#950)."""
    _nodes_, edges = _resolve({"a.cc": (
        "namespace ns { int f() { return 1; } }\n"        # 1
        "struct W { int m() { return 2; } };\n"           # 2
        "int run(W *w) {\n"                                # 3
        "  int a = ns::\n"                                 # 4
        "    f();\n"                                       # 5  identifier line
        "  return a + w\n"                                 # 6
        "    ->m() + ns::f();\n"                           # 7
        "}\n")})
    got = _calls(edges, "run")
    assert [v for k, v in got.items() if k.endswith("f()")] == [[5, 7]]
    assert [v for k, v in got.items() if k.endswith("m()")] == [[7]]


def test_out_of_line_method_call_lines_come_from_the_cc_body():
    """The header declares `go`, the .cc defines it: the lines are the .cc body's, not the header's."""
    _nodes_, edges = _resolve({
        "w.hpp": "int helper();\nclass W {\npublic:\n  int go();\n};\n",
        "w.cc": '#include "w.hpp"\n\nint helper() { return 1; }\nint W::go() {\n  helper();\n  return helper();\n}\n',
    })
    assert list(_calls(edges, "go").values()) == [[5, 6]]


def test_calls_have_no_lines_when_two_files_define_the_caller():
    """Two .cc files defining the same free function: no single body, so no `lines` (full == incremental)."""
    _nodes_, edges = _resolve({
        "a.cc": "int helper() { return 1; }\nint twice() { return helper(); }\n",
        "b.cc": "int helper();\nint twice() {\n  return helper();\n}\n",
    })
    assert list(_calls(edges, "twice").values()) == [None]


def test_method_defined_in_two_cc_files_has_no_lines():
    """An out-of-line method with bodies in two .cc files has no single body: no `lines` on its CALLS."""
    _nodes_, edges = _resolve({
        "w.hpp": "int helper();\nclass W {\npublic:\n  int go();\n};\n",
        "a.cc": '#include "w.hpp"\nint helper() { return 1; }\nint W::go() { return helper(); }\n',
        "b.cc": '#include "w.hpp"\nint W::go() {\n  return helper();\n}\n',
    })
    assert list(_calls(edges, "go").values()) == [None]


def test_inline_method_with_a_body_in_two_headers_has_no_lines():
    """A class repeated in two headers, each with an inline `W::go()` body: two type entries, one body each,
    but two bodies for the ONE method id -- so no `lines` (counted method-id-wide, not per entry)."""
    w = "int helper();\nclass W {\npublic:\n%s  int go() { return helper(); }\n};\n"
    _nodes_, edges = _resolve({"a.hpp": w % "", "b.hpp": w % "\n", "h.cc": "int helper() { return 1; }\n"})
    assert set(_calls(edges, "go").values()) == {None}


def test_method_declared_in_two_headers_with_one_body_keeps_lines():
    """Declarations do not count: a class declared in two headers with ONE out-of-line body keeps its lines."""
    w = "int helper();\nclass W {\npublic:\n  int go();\n};\n"
    _nodes_, edges = _resolve({"a.hpp": w, "b.hpp": w,
                               "w.cc": '#include "a.hpp"\nint helper() { return 1; }\nint W::go() {\n  return helper();\n}\n'})
    assert list(_calls(edges, "go").values()) == [[4]]


def test_new_expression_line_is_the_type_names_line():
    """`new ns::\\n Widget()` anchors at `Widget`'s line, not the `ns::` qualifier's."""
    raw = parse_source(b"void f() {\n  auto* p = new ns::\n    Widget();\n}\n", "a.cc")
    assert [(c.name, c.lines) for c in raw.functions[0].calls if c.is_new] == [("Widget", [3])]


def test_callable_locations_flag_callables_with_bodies_in_several_files():
    """The deep pass keeps ONE location per free-function id (and keys a repeated method to one file), so it
    flags ids with several bodies `multi_file`: their deep CALLS then carry no lines, matching the fast pass."""
    raw = [parse_source(src.encode(), path) for path, src in {
        "a.cc": "int run() { return 1; }\nint solo() { return run(); }\n",
        "b.cc": "int run() {\n  return 2;\n}\n",
        "p.hpp": "int run();\nclass W {\npublic:\n  int go() { return 1; }\n  int one();\n};\n",
        "q.hpp": "class W {\npublic:\n\n  int go() { return 1; }\n  int one();\n};\n",
        "w.cc": '#include "p.hpp"\nint W::one() { return 1; }\n',
    }.items()]
    flags = {_tail({"id": loc.id}): loc.multi_file for loc in resolution.callable_locations(raw, _PROJ)}
    assert flags["~.func.run()"] and flags["~.class.w.method.go()"]
    assert not flags["~.func.solo()"] and not flags["~.class.w.method.one()"]


def test_unnamed_array_declaration_and_named_definition_are_one_node():
    nodes, _ = _resolve({
        "s.hpp": "constexpr int N = 3; void f(int [N]); void g(void (*cb)(int [3]));",
        "s.cpp": '#include "s.hpp"\nvoid f(int values[N]) {}\nvoid g(void (*cb)(int values[3])) {}\n',
    })
    assert [fn.properties["defined"] for fn in _nodes(nodes, "Function")] == [True, True]


# -- overloads: the arguments a call passes ------------------------------------------------

def _callees(files: dict[str, str]) -> dict[str, str]:
    """{caller's name: the ids it calls, their scope left out}; one that calls nothing is absent."""
    _, edges = _resolve(files)
    out: dict[str, list[str]] = {}
    for caller, callee in _edges(edges, "CALLS"):
        out.setdefault(caller.split("(")[0].rsplit(".", 1)[-1], []).append(re.split(r"\.(?:func|method)\.", callee)[-1])
    return {k: ", ".join(sorted(v)) for k, v in out.items()}


@pytest.mark.parametrize("order", [1, -1])
def test_a_free_call_binds_the_overload_that_takes_its_arguments(order):
    overloads = ["void f(int a, int b) {}", "void f(int a) {}", "void f() {}"][::order]
    assert _callees({"a.cpp": "\n".join(overloads) + """
        void one() { f(1); }
        void two() { f(1, 2); }
        void none() { f(); }
        void three() { f(1, 2, 3); }"""}) == {"one": "f(int)", "two": "f(int,int)", "none": "f()"}


def test_a_method_call_binds_the_overload_that_takes_its_arguments():
    assert _callees({"a.cpp": """
        struct N {
            void f(int a, int b) {}
            void f(int a) {}
            static void s(int a) {}
            static void s(int a, int b) {}
            void bare() { f(1, 2); }
            void self() { this->f(1, 2); }
            void hidden() { g(1, 2); }
            void g(int a) {}
        };
        void g(int a, int b) {}
        void one(N n) { n.f(1); }
        void two(N* n) { n->f(1, 2); }
        void stat() { N::s(1, 2); }
        void three(N n) { n.f(1, 2, 3); }"""}) == {
        "bare": "f(int,int)", "self": "f(int,int)", "one": "f(int)", "two": "f(int,int)", "stat": "s(int,int)"}


def test_a_construction_binds_the_constructor_that_takes_its_arguments():
    assert _callees({"a.cpp": """
        struct N { N(int a, int b) {} N(int a) {} N() {} };
        struct L { L(std::initializer_list<int> xs) {} L(int a, int b, int c) {} L() {} };
        struct P { P(int a, int b) {} };
        struct Q { Q(std::initializer_list <int> xs) {} };
        struct R { R(std::initializer_list<int> xs, int a, int b) {} R(std::string a, std::string b) {} };
        struct S { S(char a, std::initializer_list<int> xs = {}) {} S(int a, int b, int c) {} };
        void second_is_a_list() { S s{1, 2, 3}; }
        void parens() { N n(1, 2); }
        void braces() { N n{1, 2}; }
        void heap() { auto* p = new N(1, 2); }
        void heap0() { auto* p = new N; }
        void temporary() { use(N(1, 2)); }
        void list() { L l{1, 2, 3, 4}; }
        void empty() { L l{}; }
        void empty_list() { Q q{}; }
        void not_a_list() { R r{"a", "b"}; }
        void copy(P& p) { P q(p); }"""}) == {
        "parens": "n(int,int)", "braces": "n(int,int)", "heap": "n(int,int)", "heap0": "n()",
        "temporary": "extern://cpp/use, n(int,int)", "list": "l(std::initializer_list<int>)", "empty": "l()",
        "empty_list": "q(std::initializer_list <int>)", "not_a_list": "r(std::string,std::string)",
        "second_is_a_list": "s(int,int,int)",
    }  # (`P q(p)` is the implicit copy constructor)


def test_a_declaration_that_cannot_be_read_may_have_any_default():
    assert _callees({
        "a.hpp": "#pragma once\nclass K;\nvoid f(int a, int b = 2 MACRO);\n",
        "b.hpp": "#pragma once\nclass K;\nvoid f(int a, int b);\n",
        "a.cpp": "void f(int a, int b) {}\nvoid one() { f(1); }\n"}) == {"one": "f(int,int)"}


def test_a_namespace_whose_function_does_not_fit_still_hides_the_outer_one():
    assert _callees({"a.cpp": """
        namespace api { void f(int a) {} }
        namespace app {
            namespace api { void f() {} }
            void inner() { api::f(); }
            void misfit() { api::f(1); }
            void outer() { ::api::f(1); }
        }"""}) == {"inner": "f()", "outer": "f(int)"}


def test_default_arguments_and_open_ended_overloads_count():
    assert _callees({"a.cpp": """
        void f(int a, int b, int c) {}
        void f(int a, int b = 2) {}
        void log(const char* fmt, ...) {}
        template <class... A> void all(int x, A&&... rest) {}
        void one() { f(1); }
        void three() { f(1, 2, 3); }
        void c_style() { log("a", 1, 2, 3); }
        void too_few() { log(); }
        void pack() { all(1, 2, 3); }
        template <class... A> void expansion(A... args) { all(args...); }"""}) == {
        "one": "f(int,int)", "three": "f(int,int,int)", "c_style": "log(const char*)",
        "pack": "all(int)", "expansion": "all(int)"}


def test_a_default_argument_may_stand_on_the_headers_declaration_only():
    header = """
        namespace app {
        void f(int a, int b = 2);
        void f(int a, int b, int c);
        class N { public: N(int a, int b = 2); void m(int a, int b = 2); void m(int a, int b, int c); };
        }"""
    source = """
        namespace app {
        void f(int a, int b) {}
        void f(int a, int b, int c) {}
        N::N(int a, int b) {}
        void N::m(int a, int b) {}
        void N::m(int a, int b, int c) {}
        }"""
    use = """
        void go() { app::f(1); }
        void make() { app::N n(1); }
        void call(app::N& n) { n.m(1); }"""
    assert _callees({"n.hpp": header, "n.cpp": source, "use.cpp": use}) == {
        "go": "f(int,int)", "make": "n(int,int)", "call": "m(int,int)"}


def test_a_definition_whose_header_was_not_read_may_have_defaults():
    """The macro hides the class body and the prototype, and with them the defaults."""
    assert _callees({"a.cpp": """
        class State;
        State::State(int a, int b) {}
        void f(int a, int b) {}
        static void g(int a, int b) {}
        void make() { State s(1); }
        void fewer() { f(1); }
        void more() { f(1, 2, 3); }
        void local() { g(1); }"""}) == {"make": "state(int,int)", "fewer": "f(int,int)"}
    assert _callees({"a.cpp": """
        void f(int a) {}
        void f(int a, int b) {}
        void one() { f(1); }"""}) == {"one": "f(int)"}  # only when no overload fits as written


def test_a_call_no_overload_takes_names_no_placeholder():
    """`extern://cpp/f` is the project's own f's linkage key: the linker would bind the call to it."""
    nodes, edges = _resolve({"a.hpp": "namespace n { void f(int a); }",
                             "b.cpp": "void f(); void go() { f(1, 2); n::f(1, 2); }"})
    assert not _edges(edges, "CALLS")
    assert not [n for n in nodes if n.properties.get("resolved") is False]


def test_a_class_is_constructed_when_no_function_of_its_name_takes_the_arguments():
    assert _callees({"a.cpp": """
        struct Box { Box(int a) {} };
        namespace other { void Box(int a, int b); }
        void one() { Box(1); }
        void two() { Box(1, 2); }"""}) == {"one": "box(int)", "two": "box(int,int)"}
