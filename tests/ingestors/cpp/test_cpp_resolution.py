"""Unit tests for the project-wide C++ resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Exercises the namespace tier, EXTENDS to project types only (and the deliberate
absence of IMPLEMENTS), out-of-line `Owner::method` definitions merging into the owning class,
template-arity ids that don't collide, DEPENDS_ON type references, CALLS resolution
(receiver-typed obj./ptr->, `Class::static`, `new` -> constructor, bare -> free function), and
the C-family INCLUDES/macro edges."""

from __future__ import annotations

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
    " struct Store { Store(); void put(); };"
    " Store makeStore();"
    "}"
)


def _calls_from(edges, caller_fragment: str) -> dict:
    """{callee tail: CALLS props} for every call out of the callable whose id contains `caller_fragment`."""
    return {t: p for (f, t), p in _edges(edges, "CALLS").items() if caller_fragment in f}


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
        "namespace p { void run() {"
        " Store* raw = nullptr; raw->put();"
        " std::unique_ptr<Store> up; up->put(); up.reset();"
        " lib::Client* c = nullptr; c->send();"
        " Store notptr; notptr->put();"           # `->` on a non-pointer: unknowable, no guess
        "} }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "p.struct.store.method.put()" in calls
    assert "extern://cpp/std::unique_ptr::reset" in calls  # `.` on the smart pointer is ITS member
    assert "extern://cpp/lib::Client::send" in calls
    assert not any("unique_ptr::put" in t or t.endswith("::put") for t in calls)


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
        "namespace p { void run() {"
        " auto a = new Store(); a->put();"
        " auto u = std::make_unique<Store>(); u->put();"
        " auto s = std::make_shared<lib::Client>(); s->send();"
        " auto v = Store(); v.put();"            # `auto x = T(..)` -- T is a project type: trusted
        " auto w = lib::Widget{}; w.draw();"      # `T{..}` is unambiguously a type
        " const auto& r = v; r.put();"            # copies v's type
        "} }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "p.struct.store.method.put()" in calls
    assert "extern://cpp/lib::Client::send" in calls
    assert "extern://cpp/lib::Widget::draw" in calls
    assert "extern://cpp/lib::Widget::Widget" in calls


def test_constructor_calls_of_external_and_project_types():
    _, edges = _resolve({"h.hpp": _LIB, "c.cpp": (
        "namespace p { void run() {"
        " lib::Client a(1); lib::Client b{2}; lib::Pool* q = new lib::Pool(3);"
        " Store s(); Store t{};"
        " lib::Quiet quiet;"                      # default construction isn't recorded (no call written)
        "} }"
    )})
    calls = _calls_from(edges, "func.run()")
    assert "extern://cpp/lib::Client::Client" in calls
    assert "extern://cpp/lib::Pool::Pool" in calls
    assert calls["p.struct.store.method.store()"] == {"resolution": "name"}  # the project ctor, as `new`
    assert not any("Quiet" in t for t in calls)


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
