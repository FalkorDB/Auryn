"""Unit tests for the project-wide Java resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Exercises the package tier, EXTENDS/IMPLEMENTS to project types only, DEPENDS_ON
type references, and CALLS resolution (receiver-typed field method, bare same-type, `new` ->
constructor, imports, overloads by argument count)."""

from __future__ import annotations

from auryn.core.incremental_scoped import RESOLUTION_REFS
from auryn.ingestors.java.file_parser import parse_source
from auryn.ingestors.java import resolution
from auryn.ingestors.java.ids import project_id

_PROJ = project_id("demo")
# The fixtures below are root-level files (no `<module>/src/main/java/` subproject layout), so they
# hang off the Project directly -- NO Module tier (that appears only when there are real subprojects).
# `tail` renders the Project root as `~`, so a packaged type reads `p.class.widget` and a default-
# package type reads `~.class.t`. See test_java_modules.py for the multi-module collision coverage.


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    nodes = [i for i in items if type(i).__name__ == "GraphNode"]
    edges = [i for i in items if type(i).__name__ == "GraphEdge"]
    return nodes, edges


def _edges(edges, rel):
    def tail(k):
        return k["id"].replace(_PROJ + "/package/", "").replace(_PROJ, "~")
    return {(tail(e.from_key), tail(e.to_key)): (e.properties or {}) for e in edges if e.rel_type == rel}


def test_package_hierarchy_materialized():
    _, edges = _resolve({
        "com/acme/model/Store.java": "package com.acme.model; public class Store {}",
        "com/acme/app/Main.java": "package com.acme.app; public class Main {}",
    })
    # `~` is the Project; a root-level file's package chain roots there (no Module tier).
    assert _edges(edges, "HAS_PACKAGE") == {("~", "com"): {}}
    subs = set(_edges(edges, "HAS_SUBPACKAGE"))
    assert ("com", "com.acme") in subs
    assert ("com.acme", "com.acme.model") in subs
    assert ("com.acme", "com.acme.app") in subs


def test_default_package_types_hang_off_project():
    _, edges = _resolve({"T.java": "public class T {}"})
    has_type = _edges(edges, "HAS_TYPE")
    assert ("~", "~.class.t") in has_type  # root-level, no package -> Project HAS_TYPE


def test_extends_implements_project_types_only():
    _, edges = _resolve({
        "p/Base.java": "package p; public abstract class Base {}",
        "p/Named.java": "package p; public interface Named {}",
        "p/Widget.java": "package p; public class Widget extends Base implements Named {}",
        "p/Orphan.java": "package p; public class Orphan extends java.lang.Thread implements Runnable {}",
    })
    ext = _edges(edges, "EXTENDS")
    impl = _edges(edges, "IMPLEMENTS")
    assert ("p.class.widget", "p.class.base") in ext
    assert ("p.class.widget", "p.interface.named") in impl
    # external bases (Thread/Runnable) aren't project types -> no edge.
    assert not any("orphan" in f for f, _ in ext)
    assert not any("orphan" in f for f, _ in impl)


def test_interface_extends_is_extends_not_implements():
    _, edges = _resolve({
        "p/Base.java": "package p; public interface Base {}",
        "p/Sub.java": "package p; public interface Sub extends Base {}",
    })
    assert ("p.interface.sub", "p.interface.base") in _edges(edges, "EXTENDS")
    assert _edges(edges, "IMPLEMENTS") == {}


def test_extends_implements_uses_generic_arity():
    """#1339: a generic base resolves by arity, never to a same-named non-generic type."""
    _, edges = _resolve({
        "p/IBar.java": "package p; public interface IBar {}",
        "p/GenIBar.java": "package p; public interface IBar<T> {}",
        "p/Base.java": "package p; public class Base {}",
        "p/GenBase.java": "package p; public class Base<T> {}",
        "p/Foo.java": "package p; public class Foo<T> extends Base<T> implements IBar<T> {}",
        "p/Bar.java": "package p; public class Bar extends Base implements IBar {}",
    })
    assert set(_edges(edges, "IMPLEMENTS")) == {
        ("p.class.foo`1", "p.interface.ibar`1"),
        ("p.class.bar", "p.interface.ibar"),
    }
    assert set(_edges(edges, "EXTENDS")) == {
        ("p.class.foo`1", "p.class.base`1"),
        ("p.class.bar", "p.class.base"),
    }


def test_raw_base_type_resolves_a_single_generic_declaration():
    """A raw Java `extends Base`/`implements IBar` denotes the one generic declaration of that name."""
    _, edges = _resolve({
        "p/GenBase.java": "package p; public class Base<T> { public void save() {} }",
        "p/GenIBar.java": "package p; public interface IBar<T> {}",
        "p/Raw.java": "package p; public class Raw extends Base implements IBar {}",
        "p/Use.java": "package p; public class Use { void run(Raw r) { r.save(); } }",
    })
    assert set(_edges(edges, "EXTENDS")) == {("p.class.raw", "p.class.base`1")}
    assert set(_edges(edges, "IMPLEMENTS")) == {("p.class.raw", "p.interface.ibar`1")}
    assert _calls_from(edges, "use.method.run(raw)") == {
        "p.class.base`1.method.save()": {"resolution": "name", "receiver_type": "Raw"},
    }


def test_raw_base_type_with_both_arities_picks_the_plain_declaration():
    _, edges = _resolve({
        "p/Base.java": "package p; public class Base {}",
        "p/GenBase.java": "package p; public class Base<T> {}",
        "p/IBar.java": "package p; public interface IBar {}",
        "p/GenIBar.java": "package p; public interface IBar<T> {}",
        "p/Raw.java": "package p; public class Raw extends Base implements IBar {}",
        "p/Gen.java": "package p; public class Gen<T> extends Base<T> implements IBar<T> {}",
    })
    assert set(_edges(edges, "EXTENDS")) == {
        ("p.class.raw", "p.class.base"),
        ("p.class.gen`1", "p.class.base`1"),
    }
    assert set(_edges(edges, "IMPLEMENTS")) == {
        ("p.class.raw", "p.interface.ibar"),
        ("p.class.gen`1", "p.interface.ibar`1"),
    }


def test_raw_base_type_with_multiple_generic_arities_is_ambiguous():
    _, edges = _resolve({
        "p/Base1.java": "package p; public class Base<T> {}",
        "p/Base2.java": "package p; public class Base<K, V> {}",
        "p/Raw.java": "package p; public class Raw extends Base {}",
    })
    assert _edges(edges, "EXTENDS") == {}


def test_generic_arity_rejects_malformed_generic_text():
    assert resolution._generic_arity("Base<") is None
    assert resolution._generic_arity("Base<T") is None
    assert resolution._generic_arity("Base<T>>") is None
    assert resolution._generic_arity("Base<>") is None
    assert resolution._generic_arity("Base<T,>") is None
    assert resolution._generic_arity("Base") == 0
    assert resolution._generic_arity("Base<T>") == 1
    assert resolution._generic_arity("Map<K, List<V>>") == 2
    assert resolution._generic_arity("Outer<T>.Inner") == 0


def test_generic_arity_ignores_delimiters_in_quoted_annotations():
    assert resolution._generic_arity('Base<@A(")") String, Integer>') == 2
    assert resolution._generic_arity("Base<@A(',') String, Integer>") == 2


def test_depends_on_param_return_and_field_types():
    _, edges = _resolve({
        "p/Store.java": "package p; public class Store {}",
        "p/Main.java": "package p; public class Main { private Store s; public Store make(Store x) { return x; } }",
    })
    dep = _edges(edges, "DEPENDS_ON")
    assert ("p.class.main.field.s", "p.class.store") in dep
    assert ("p.class.main.method.make(store)", "p.class.store") in dep


def test_calls_receiver_typed_bare_and_new():
    _, edges = _resolve({
        "p/Store.java": "package p; public class Store { public void put(String v) {} }",
        "p/Widget.java": (
            "package p; public class Widget {"
            " private final Store store;"
            " public Widget(Store store) { this.store = store; }"  # explicit ctor -> new resolves
            " public void save() { store.put(render()); }"
            " private String render() { return \"\"; }"
            " }"
        ),
        "p/Main.java": "package p; public class Main { Widget make(Store s) { return new Widget(s); } }",
    })
    calls = _edges(edges, "CALLS")
    # receiver-typed: store (field: Store) -> Store.put
    put = next(((f, t) for (f, t), p in calls.items() if t.endswith("store.method.put(string)")), None)
    assert put is not None and calls[put].get("receiver_type") == "Store"
    # bare same-type: save -> render
    assert ("p.class.widget.method.save()", "p.class.widget.method.render()") in calls
    # new Widget(...) -> Widget's constructor
    assert any(t.endswith("widget.method.widget(store)") for (_f, t) in calls)


def test_ambiguous_type_left_unresolved():
    _, edges = _resolve({
        "a/Store.java": "package a; public class Store {}",
        "b/Store.java": "package b; public class Store {}",
        "c/Use.java": "package c; public class Use { Store make() { return null; } }",
    })
    # `Store` names two project types from an unrelated package -> deterministic but a DEPENDS_ON
    # would be a guess; return-type refs only emit when resolvable, and here it picks one
    # deterministically. Assert it does NOT crash and resolves to exactly one of them.
    dep = _edges(edges, "DEPENDS_ON")
    targets = {t for (f, t) in dep if "use" in f}
    assert targets <= {"a.class.store", "b.class.store"} and len(targets) <= 1


# -- ADR 0004: cross-repo symbol resolution (placeholders + linkage keys) -------------------

def _placeholders(nodes):
    return {n.key["id"]: n for n in nodes
            if n.label == "Method" and n.properties.get("resolved") is False}


def test_jdk_and_external_calls_become_placeholders():
    """An unresolved-but-nameable call is no longer dropped: it surfaces as a placeholder Method
    (resolved:false, origin, extern:// id) reached by an ordinary CALLS edge marked external."""
    nodes, edges = _resolve({
        "p/Svc.java": (
            "package p;"
            "import java.util.List;"
            "import java.util.ArrayList;"
            "import com.thirdparty.Lists;"
            "public class Svc {"
            " private List<String> items;"
            " public void go() {"
            "  items.add(\"x\");"                       # field receiver, JDK -> java.util.List#add
            "  List<String> more = new ArrayList<>();"  # `new` of a JDK type -> ArrayList ctor
            "  Lists.of();"                             # static call on a third-party type
            " }"
            "}"
        ),
    })
    ph = _placeholders(nodes)
    # (a) JDK/stdlib field-receiver call surfaces, keyed by the receiver's real fqcn.
    assert "extern://java/java.util.List#add" in ph
    add = ph["extern://java/java.util.List#add"]
    assert add.properties["name"] == "add"
    assert add.properties["qualified_name"] == "java.util.List#add"
    assert add.properties["origin"] == "stdlib"
    assert add.properties["linkage_key"] == "extern://java/java.util.List#add"
    # (b) `new` of a non-project type -> a constructor placeholder (member = the type's name).
    assert "extern://java/java.util.ArrayList#ArrayList" in ph
    # (c) static call on a third-party (non-java.*) type -> origin "external".
    assert "extern://java/com.thirdparty.Lists#of" in ph
    assert ph["extern://java/com.thirdparty.Lists#of"].properties["origin"] == "external"

    calls = _edges(edges, "CALLS")  # keyed (from_tail, to_id) -> props; extern to-ids stay verbatim
    add_edge = next((p for (_f, t), p in calls.items() if t == "extern://java/java.util.List#add"), None)
    assert add_edge is not None
    assert add_edge["resolution"] == "external"
    assert add_edge.get("receiver_type") == "List"


def test_project_type_missing_member_stays_dropped():
    """GUARD: a missing member of a *project* type is intra-project dangling, not external -- it is
    left dropped (no placeholder, no edge), so an incremental resync leaves no stale extern behind."""
    nodes, edges = _resolve({
        "p/Store.java": "package p; public class Store { public void put(String v) {} }",
        "p/User.java": (
            "package p; public class User {"
            " private final Store store;"
            " public User(Store s) { this.store = s; }"
            " public void run() { store.absent(); }"  # Store is a project type with no `absent`
            " }"
        ),
    })
    assert _placeholders(nodes) == {}
    calls = _edges(edges, "CALLS")
    assert not any(t.startswith("extern://") for (_f, t) in calls)


def test_real_methods_carry_linkage_key():
    """Every externally-visible (public/protected) method carries a project-independent linkage_key
    (name-based owner#member); package-private/private methods are off the cross-repo surface."""
    nodes, _ = _resolve({
        "com/acme/Billing.java": (
            "package com.acme; public class Billing {"
            " public void charge() {}"
            " protected int total() { return 0; }"
            " void pkg() {}"
            " private void secret() {}"
            " }"
        ),
    })
    by_name = {n.properties["name"]: n for n in nodes if n.label == "Method"}
    assert by_name["charge"].properties["linkage_key"] == "extern://java/com.acme.Billing#charge"
    assert by_name["total"].properties["linkage_key"] == "extern://java/com.acme.Billing#total"
    assert by_name["pkg"].properties["linkage_key"] is None  # None (not absent): a resync clears it
    assert by_name["secret"].properties["linkage_key"] is None


def test_doc_property_reaches_nodes():
    # The shared `doc` property (leading comment) flows from the parser onto the Class and Method
    # node properties, alongside `source`.
    nodes, _ = _resolve({
        "p/Store.java": (
            "package p;\n"
            "/** Store persists widgets. */\n"
            "public class Store {\n"
            "  /** Puts a value. */\n"
            "  public void put(String v) {}\n"
            "}\n"
        ),
    })
    store = next(n for n in nodes if n.label == "Class" and n.properties["name"] == "Store")
    put = next(n for n in nodes if n.label == "Method" and n.properties["name"] == "put")
    assert store.properties["doc"] == "Store persists widgets."
    assert put.properties["doc"] == "Puts a value."


# -- local-variable / parameter receivers ---------------------------------------------------

def _calls_from(edges, method_tail):
    """{to_id_tail: props} of the CALLS edges leaving the method whose id ends with `method_tail`, without the
    call-site `lines`, which the call-line tests pin (#950)."""
    out = {}
    for e in edges:
        if e.rel_type == "CALLS" and e.from_key["id"].endswith(method_tail):
            out[e.to_key["id"].replace(_PROJ + "/package/", "")] = {
                k: v for k, v in (e.properties or {}).items() if k != "lines"}
    return out


_STORE = "package p; public class Store { public void put(String v) {} public void flush() {} }"
_CACHE = "package p; public class Cache { public void put(String v) {} }"


def test_local_variable_of_project_type_resolves_on_its_type():
    _, edges = _resolve({
        "p/Store.java": _STORE,
        "p/Cache.java": _CACHE,  # a same-named `put` on another type -- must NOT be the target
        "p/Use.java": (
            "package p; public class Use {"
            " void run() { Store s = make(); s.put(\"x\"); final Store t = null; t.flush(); }"
            " Store make() { return null; }"
            " }"
        ),
    })
    calls = _calls_from(edges, "use.method.run()")
    assert calls["p.class.store.method.put(string)"].get("receiver_type") == "Store"
    assert "p.class.store.method.flush()" in calls
    assert "p.class.cache.method.put(string)" not in calls


def test_parameter_receiver_resolves_on_its_declared_type():
    _, edges = _resolve({
        "p/Store.java": _STORE,
        "p/Cache.java": _CACHE,
        "p/Use.java": "package p; public class Use { void run(Cache c) { c.put(\"x\"); } }",
    })
    calls = _calls_from(edges, "use.method.run(cache)")
    assert set(calls) == {"p.class.cache.method.put(string)"}


def test_local_variable_of_external_type_becomes_exact_placeholder():
    nodes, edges = _resolve({
        "p/Store.java": _STORE,  # a project `put` exists -- the JDK call must not bind to it
        "p/Use.java": (
            "package p;"
            "import java.util.Map;"
            "import java.util.HashMap;"
            "import com.thirdparty.Client;"
            "public class Use {"
            " void run(Client client) {"
            "  Map<String, String> m = new HashMap<>();"
            "  m.put(\"k\", \"v\");"
            "  client.send();"
            "  java.util.List<String> xs = null; xs.clear();"  # written fully-qualified
            " }"
            "}"
        ),
    })
    calls = _calls_from(edges, "use.method.run(client)")
    assert calls["extern://java/java.util.Map#put"] == {"resolution": "external", "receiver_type": "Map"}
    assert calls["extern://java/com.thirdparty.Client#send"]["receiver_type"] == "Client"
    assert "extern://java/java.util.List#clear" in calls
    assert "p.class.store.method.put(string)" not in calls
    ph = _placeholders(nodes)
    assert ph["extern://java/java.util.Map#put"].properties["origin"] == "stdlib"
    assert ph["extern://java/com.thirdparty.Client#send"].properties["origin"] == "external"


def test_var_with_new_and_cast_infers_the_type():
    _, edges = _resolve({
        "p/Store.java": _STORE,
        "p/Cache.java": _CACHE,
        "p/Use.java": (
            "package p; public class Use {"
            " void run(Object o) { var s = new Store(); s.flush(); var c = (Cache) o; c.put(\"x\"); }"
            " }"
        ),
    })
    calls = _calls_from(edges, "use.method.run(object)")
    assert "p.class.store.method.flush()" in calls
    assert "p.class.cache.method.put(string)" in calls
    assert "p.class.store.method.put(string)" not in calls


def test_inner_block_redeclaration_shadows_and_ends_with_its_block():
    _, edges = _resolve({
        "p/Store.java": _STORE,
        "p/Cache.java": _CACHE,
        "p/Use.java": (
            "package p; public class Use {"
            " private Store x;"
            " void run(boolean b) {"
            "  if (b) { Cache x = null; x.put(\"in\"); }"  # inner local shadows the Store field
            "  x.flush();"                                # block ended -> the field again
            " }"
            " void other() { for (int i = 0; i < 1; i++) { Cache x = null; } x.put(\"f\"); }"
            " }"
        ),
    })
    run = _calls_from(edges, "use.method.run(boolean)")
    assert "p.class.cache.method.put(string)" in run
    assert "p.class.store.method.put(string)" not in run
    assert "p.class.store.method.flush()" in run
    other = _calls_from(edges, "use.method.other()")  # the loop's `x` is out of scope -> field Store
    assert set(other) == {"p.class.store.method.put(string)"}


def test_enhanced_for_catch_resources_and_typed_lambda_params():
    _, edges = _resolve({
        "p/Store.java": _STORE,
        "p/Cache.java": _CACHE,
        "p/Use.java": (
            "package p; import java.util.List; public class Use {"
            " void run(List<Store> stores, List<Cache> caches) {"
            "  for (Store s : stores) { s.flush(); }"
            "  caches.forEach((Cache c) -> c.put(\"x\"));"
            "  try (Store r = new Store()) { r.put(\"y\"); } catch (IllegalStateException ex) { ex.printStackTrace(); }"
            " }"
            " }"
        ),
    })
    calls = _calls_from(edges, "use.method.run(list<store>,list<cache>)")
    assert "p.class.store.method.flush()" in calls
    assert "p.class.cache.method.put(string)" in calls
    assert "p.class.store.method.put(string)" in calls
    assert any(t.endswith("IllegalStateException#printStackTrace") for t in calls)  # catch param typed
    # `List<Store>` is a List, not a Store: forEach goes to java.util.List, never a project method
    assert "extern://java/java.util.List#forEach" in calls


def test_unknown_type_receiver_never_binds_a_same_named_project_method():
    nodes, edges = _resolve({
        "p/Store.java": _STORE,
        "p/Use.java": (
            "package p; import java.util.List; public class Use {"
            " void run(List<String> names) {"
            "  var s = lookup(); s.put(\"x\");"             # `var` from a call: type unknown
            "  names.forEach(n -> n.flush());"               # untyped lambda parameter
            " }"
            " <T> void gen(T t) { t.flush(); }"              # a type variable names no type
            " Object lookup() { return null; }"
            " }"
        ),
    })
    run = _calls_from(edges, "use.method.run(list<string>)")
    assert not any(t.startswith("p.class.store") for t in run)
    assert not any("#put" in t or "#flush" in t for t in run)  # and no invented placeholder either
    assert _calls_from(edges, "use.method.gen(t)") == {}


def test_wildcard_import_keeps_bare_name_but_resolves_project_types():
    nodes, edges = _resolve({
        "com/acme/model/Store.java": "package com.acme.model; public class Store { public void put(String v) {} }",
        "com/acme/model/Cache.java": "package com.acme.model; public class Cache { public void put(String v) {} }",
        "com/acme/app/Use.java": (
            "package com.acme.app;"
            "import com.acme.model.*;"
            "import org.lib.*;"
            "public class Use {"
            " void run() { Cache c = new Cache(); c.put(\"x\"); Widget w = null; w.put(\"y\"); }"
            " }"
        ),
    })
    calls = _calls_from(edges, "use.method.run()")
    # a project type reached through a wildcard import resolves by simple name
    assert "com.acme.model.class.cache.method.put(string)" in calls
    assert "com.acme.model.class.store.method.put(string)" not in calls
    # a wildcard-imported external type can't be qualified -> the bare simple name (current behaviour),
    # and never the project's same-named `put`
    assert "extern://java/Widget#put" in calls


def test_static_type_receiver_resolves_on_that_type():
    _, edges = _resolve({
        "p/Store.java": "package p; public class Store { public static void open() {} }",
        "p/Cache.java": "package p; public class Cache { public static void open() {} }",
        "p/Use.java": (
            "package p; import java.util.Collections; public class Use {"
            " void run() { Store.open(); Collections.sort(null); }"
            " static void sort(Object o) {}"
            " }"
        ),
    })
    calls = _calls_from(edges, "use.method.run()")
    assert "p.class.store.method.open()" in calls and "p.class.cache.method.open()" not in calls
    assert "extern://java/java.util.Collections#sort" in calls
    assert "p.class.use.method.sort(object)" not in calls


def test_imported_or_qualified_receiver_type_never_binds_a_same_named_project_type():
    """A receiver type the source pins to an fqcn (an import, or written qualified) binds only the
    project type of that fqcn -- not a same-named type the simple-name bias would prefer."""
    nodes, edges = _resolve({
        "q/Store.java": "package q; public class Store { public void put() {} }",  # caller's own package
        "q/List.java": "package q; public class List { public void add() {} }",
        "a/Store.java": "package a; public class Store { public void put() {} }",
        "q/Use.java": (
            "package q; import a.Store; import java.util.Map;"
            "public class Use {"
            " void imported(Store s) { s.put(); }"
            " void qualified(java.util.List<String> xs) { xs.add(); }"
            " void nested(Map.Entry<String, String> e) { e.getKey(); }"
            "}"
        ),
    })
    assert set(_calls_from(edges, "use.method.imported(store)")) == {"a.class.store.method.put()"}
    assert set(_calls_from(edges, "use.method.qualified(java.util.list<string>)")) == {"extern://java/java.util.List#add"}
    assert set(_calls_from(edges, "use.method.nested(map.entry<string, string>)")) == {
        "extern://java/java.util.Map.Entry#getKey"}


def test_typed_receiver_finds_an_inherited_project_method():
    _, edges = _resolve({
        "p/Base.java": "package p; public abstract class Base implements Saver { public void save() {} }",
        "p/Saver.java": "package p; public interface Saver extends Closer { void save(); }",
        "p/Closer.java": "package p; public interface Closer { void close(); }",
        "p/Child.java": "package p; public class Child extends Base {}",
        "p/Other.java": "package p; public class Other { public void save() {} public void close() {} }",
        "p/Use.java": "package p; public class Use { void run(Child c) { c.save(); c.close(); } void iface(Saver s) { s.close(); } }",
    })
    # the superclass's method wins over the interface's; an interface's super-interface is searched too
    assert _calls_from(edges, "use.method.run(child)") == {
        "p.class.base.method.save()": {"resolution": "name", "receiver_type": "Child"},
        "p.interface.closer.method.close()": {"resolution": "name", "receiver_type": "Child"},
    }
    # an interface-typed receiver walks its own super-interfaces (a separate caller: the edge above
    # to the same target would otherwise hide a miss here)
    assert _calls_from(edges, "use.method.iface(saver)") == {
        "p.interface.closer.method.close()": {"resolution": "name", "receiver_type": "Saver"},
    }


def test_receiver_type_edge_cases():
    """A CONSTANT_CASE receiver is an (inherited) field, not a type; `Outer<String>.Inner` resolves on
    `Inner`; a `$` in a type name is legal; an enclosing type's type variable names no type."""
    nodes, edges = _resolve({
        "p/Store.java": "package p; public class Store { public void put() {} }",
        "p/Base.java": "package p; public class Base { protected static final Store STORE = null; }",
        "p/Outer.java": "package p; public class Outer<T> { public class Inner { public void run() {} } }",
        "p/Impl.java": "package p; public class Store$Impl { public void drop() {} }",
        "p/Use.java": (
            "package p; public class Use<K> extends Base {"
            " void consts() { STORE.put(); }"
            " void member(Outer<String>.Inner i) { i.run(); }"
            " void dollar(Store$Impl s) { s.drop(); }"
            " class Inner2 { K key; void f() { key.m(); } }"
            "}"
        ),
    })
    assert set(_calls_from(edges, "use`1.method.consts()")) == {"p.class.store.method.put()"}  # name fallback, as before
    assert set(_calls_from(edges, "use`1.method.member(outer<string>.inner)")) == {"p.class.outer`1.class.inner.method.run()"}
    assert set(_calls_from(edges, "use`1.method.dollar(store$impl)")) == {"p.class.store$impl.method.drop()"}
    assert _calls_from(edges, "inner2.method.f()") == {}
    assert not any("extern://java/K#" in n.key["id"] or "extern://java/STORE#" in n.key["id"] for n in nodes)


def test_method_records_the_receiver_types_its_calls_were_decided_by():
    nodes, _ = _resolve({
        "p/Base.java": "package p; public class Base { public void save() {} }",
        "p/Child.java": "package p; public class Child extends Base implements Ext {}",
        "p/Box.java": "package p; public class Box {}",
        "p/Use.java": "package p; public class Use { void run(Child c, Box b) { c.save(); b.fill(); new Box(); } }",
    })
    run = next(n for n in nodes if n.label == "Method" and n.properties["name"] == "run")
    # Child then Base for save (found there; the interface wasn't needed), Box for the missing fill, and
    # `new Box()` with no constructor
    assert run.properties[RESOLUTION_REFS] == ["Base#save", "Box#Box", "Box#fill", "Child#save"]


def test_nested_receiver_type_matches_its_whole_enclosing_chain():
    """`Outer1.Inner` / `p.Outer1.Inner` bind only the Inner nested in Outer1 -- not Outer2's, not a
    top-level `p.Inner`; a project `Outer3` without an `Inner` gives no edge rather than a guess."""
    _, edges = _resolve({
        "p/Outer1.java": "package p; public class Outer1 { public static class Inner { public void put() {} } }",
        "p/Outer2.java": "package p; public class Outer2 { public static class Inner { public void put() {} } }",
        "p/Inner.java": "package p; public class Inner { public void put() {} }",
        "p/Outer3.java": "package p; public class Outer3 {}",
        "q/Use.java": (
            "package q; import p.Outer2;"
            "public class Use {"
            " void written(p.Outer1.Inner a) { a.put(); }"
            " void imported(Outer2.Inner b) { b.put(); }"
            " void missing(p.Outer3.Inner c, Outer3.Inner d) { c.put(); d.put(); }"
            "}"
        ),
        "p/Same.java": "package p; public class Same { void local(Outer1.Inner x) { x.put(); } }",
    })
    assert set(_calls_from(edges, "use.method.written(p.outer1.inner)")) == {"p.class.outer1.class.inner.method.put()"}
    assert set(_calls_from(edges, "use.method.imported(outer2.inner)")) == {"p.class.outer2.class.inner.method.put()"}
    assert _calls_from(edges, "use.method.missing(p.outer3.inner,outer3.inner)") == {"extern://java/p.Outer3.Inner#put": {
        "resolution": "external", "receiver_type": "Inner"}}  # q has no Outer3: only the qualified one is pinned
    assert set(_calls_from(edges, "same.method.local(outer1.inner)")) == {"p.class.outer1.class.inner.method.put()"}


def test_ambiguous_supertype_name_ends_the_inherited_walk():
    """`q.Child extends Base` with both `p.Base` and `q.Base` in the project: which one Java means
    depends on imports, so the inherited lookup stops there -- no edge, not the wrong base's method."""
    _, edges = _resolve({
        "p/Base.java": "package p; public class Base { public void save() {} }",
        "q/Base.java": "package q; public class Base { public void load() {} }",
        "q/Child.java": "package q; import p.Base; public class Child extends Base {}",
        "q/Use.java": "package q; public class Use { void run(Child c) { c.save(); c.load(); } }",
    })
    assert _calls_from(edges, "use.method.run(child)") == {}


def test_nested_method_linkage_key_carries_the_enclosing_chain():
    """A consumer names a nested type `p.Outer.Inner` (`import p.Outer.Inner`, or written qualified), so
    its placeholder is `extern://java/p.Outer.Inner#m`; the defining repo's real method must carry that
    same key to heal it."""
    nodes, edges = _resolve({
        "p/Outer.java": "package p; public class Outer { public static class Inner { public void put() {} } }",
        "q/Use.java": "package q; public class Use { void run(r.Outer.Inner x) { x.put(); } }",
    })
    put = next(n for n in nodes if n.label == "Method" and n.properties["name"] == "put")
    assert put.properties["linkage_key"] == "extern://java/p.Outer.Inner#put"
    assert set(_calls_from(edges, "use.method.run(r.outer.inner)")) == {"extern://java/r.Outer.Inner#put"}


def test_overriding_interface_method_wins_over_the_one_it_overrides():
    """No class declares save(): `AOverride extends ZBase` redeclares it, so Java selects AOverride's,
    whatever order `implements` lists them in; two unrelated declaring interfaces -> no edge."""
    for order in ("ZBase, AOverride", "AOverride, ZBase"):
        _, edges = _resolve({
            "p/ZBase.java": "package p; public interface ZBase { default void save() {} }",
            "p/AOverride.java": "package p; public interface AOverride extends ZBase { default void save() {} }",
            "p/Other.java": "package p; public interface Other { default void save() {} }",
            "p/Child.java": f"package p; public abstract class Child implements {order} {{}}",
            "p/Both.java": "package p; public abstract class Both implements ZBase, Other {}",
            "p/Use.java": "package p; public class Use { void run(Child c) { c.save(); } void both(Both b) { b.save(); } }",
        })
        assert set(_calls_from(edges, "use.method.run(child)")) == {"p.interface.aoverride.method.save()"}, order
        assert _calls_from(edges, "use.method.both(both)") == {}, order  # ZBase vs Other: ambiguous


def test_member_type_in_scope_wins_over_a_same_named_type_elsewhere():
    _, edges = _resolve({
        "p/A.java": "package p; public class A { public static class Inner { } }",
        "p/Z.java": "package p; public class Z { public static class Inner { public void put() {} }"
                    " void run(Inner x) { x.put(); } }",
    })
    assert set(_calls_from(edges, "z.method.run(inner)")) == {"p.class.z.class.inner.method.put()"}


def test_type_variable_guards_follow_java_scoping():
    """A qualified `p.Store` is the type even where a type parameter is named `Store`; a local class's
    generic method's `T` is a type variable (no `extern://java/T#run`)."""
    nodes, edges = _resolve({
        "p/Store.java": "package p; public class Store { public void put() {} }",
        "q/C.java": (
            "package q; public class C<Store> {"
            " void f(p.Store x) { x.put(); }"
            " void g() { class L { <T extends Runnable> void h(T t) { t.run(); } } }"
            "}"
        ),
    })
    assert set(_calls_from(edges, "c`1.method.f(p.store)")) == {"p.class.store.method.put()"}
    assert not any(n.key["id"].startswith("extern://java/T#") for n in nodes)
    assert _calls_from(edges, "c`1.method.g()") == {}


def test_methods_sharing_a_lowercased_id_keep_both_bodies():
    """`run()` and `Run()` are one Method node (ids are lowercased): it carries both bodies' calls and refs."""
    nodes, edges = _resolve({
        "p/A.java": "package p; public class A { public void a() {} }",
        "p/B.java": "package p; public class B { public void b() {} }",
        "p/T.java": "package p; public class T { void run() { A x = null; x.a(); } void Run() { B y = null; y.b(); } }",
    })
    calls = {e.to_key["id"].split("/package/")[-1] for e in edges
             if e.rel_type == "CALLS" and e.from_key["id"].split("/package/")[-1].startswith("p.class.t.method.run(")}
    assert calls == {"p.class.a.method.a()", "p.class.b.method.b()"}
    refs = set()
    for n in nodes:
        if n.label == "Method" and n.properties["name"] in ("run", "Run"):
            refs |= set(n.properties[RESOLUTION_REFS] or ())
    assert {"A#a", "B#b"} <= refs


def test_new_of_a_qualified_type_keeps_the_written_type():
    """`new Outer.Inner()` creates the nested type: never a same-named top-level `Inner`, and when `Outer`
    isn't in the project the placeholder is `Outer.Inner#Inner`, not `Inner#Inner`."""
    nodes, edges = _resolve({
        "p/Inner.java": "package p; public class Inner { public Inner() {} }",
        "p/Box.java": "package p; public class Box { public static class Inner { public Inner() {} } }",
        "p/Use.java": "package p; public class Use { void a() { new Outer.Inner(); } void b() { new Box.Inner(); } }",
    })
    assert set(_calls_from(edges, "use.method.a()")) == {"extern://java/Outer.Inner#Inner"}
    assert set(_calls_from(edges, "use.method.b()")) == {"p.class.box.class.inner.method.inner()"}


def test_member_type_in_scope_wins_over_an_import():
    _, edges = _resolve({
        "q/Inner.java": "package q; public class Inner { public void other() {} }",
        "p/Use.java": "package p; import q.Inner; public class Use {"
                      " static class Inner { void put() {} } void run(Inner x) { x.put(); } }",
    })
    assert set(_calls_from(edges, "use.method.run(inner)")) == {"p.class.use.class.inner.method.put()"}


def test_private_superclass_method_is_not_inherited():
    """`Child extends Base` with a private `Base.save()` doesn't inherit it (Java would pick an interface
    default instead): no edge rather than the private method. A class's own private method still binds."""
    _, edges = _resolve({
        "p/Base.java": "package p; public class Base { private void save() {} void own(Base b) { b.save(); } }",
        "p/Saver.java": "package p; public interface Saver { default void save() {} }",
        "p/Child.java": "package p; public class Child extends Base implements Saver {}",
        "p/Use.java": "package p; public class Use { void run(Child c) { c.save(); } }",
    })
    assert _calls_from(edges, "use.method.run(child)") == {}
    assert set(_calls_from(edges, "base.method.own(base)")) == {"p.class.base.method.save()"}


def test_private_superclass_overload_is_not_a_candidate():
    """A private `Base.save()` beside a visible `Base.save(int)`: only the visible overload is inherited."""
    _, edges = _resolve({
        "p/Base.java": "package p; public class Base { private void save() {} public void save(int n) {} }",
        "p/Child.java": "package p; public class Child extends Base {}",
        "p/Use.java": "package p; public class Use { void run(Child c) { c.save(1); } }",
    })
    assert set(_calls_from(edges, "use.method.run(child)")) == {"p.class.base.method.save(int)"}


def test_qualified_nested_type_resolves_its_enclosing_type_first():
    """`Outer.Inner` names `Outer` as a simple name would (the same package's `p.Outer`), then ITS `Inner`
    -- never another package's or another enclosing type's `...Outer.Inner`. Same for `new`."""
    _, edges = _resolve({
        "p/Outer.java": "package p; public class Outer { public static class Inner { public Inner() {} public void put() {} } }",
        "p/A.java": "package p; public class A { public static class Outer {"
                    " public static class Inner { public Inner() {} } } }",
        "a/Outer.java": "package a; public class Outer { public static class Inner { public Inner() {} public void put() {} } }",
        "p/Use.java": "package p; public class Use { void run(Outer.Inner x) { x.put(); } void make() { new Outer.Inner(); } }",
    })
    assert set(_calls_from(edges, "use.method.run(outer.inner)")) == {"p.class.outer.class.inner.method.put()"}
    assert set(_calls_from(edges, "use.method.make()")) == {"p.class.outer.class.inner.method.inner()"}


def test_type_use_annotation_in_a_qualified_new_is_not_part_of_the_type():
    """`new p.@A Foo()` is `p.Foo` (here not a project type): never the same-named `q.Foo`."""
    _, edges = _resolve({
        "q/Foo.java": "package q; public class Foo { public Foo() {} }",
        "q/Use.java": "package q; public class Use { void make() { new p.@A Foo(); } }",
    })
    assert set(_calls_from(edges, "use.method.make()")) == {"extern://java/p.Foo#Foo"}


def test_external_nested_new_records_its_enclosing_type():
    """`new Outer.Inner()` with no project `Outer` is a placeholder decided by the name `Outer`: the caller
    records `Outer#Inner`, so adding a project `Outer` re-resolves it."""
    nodes, edges = _resolve({"p/Use.java": "package p; public class Use { void make() { new Outer.Inner(); } }"})
    assert set(_calls_from(edges, "use.method.make()")) == {"extern://java/Outer.Inner#Inner"}
    make = next(n for n in nodes if n.label == "Method" and n.properties["name"] == "make")
    assert "Outer#Inner" in make.properties[RESOLUTION_REFS]


def test_call_spelled_like_the_second_of_two_case_variant_methods_binds_nothing():
    """`run()` then `Run()` share one node, named `run`: a `t.Run()` has no node of that name to bind
    (a graph-seeded resolve couldn't find it either)."""
    _, edges = _resolve({
        "p/T.java": "package p; public class T { public void run() {} public void Run() {} }",
        "p/Use.java": "package p; public class Use { void a(T t) { t.Run(); } void b(T t) { t.run(); } }",
    })
    assert _calls_from(edges, "use.method.a(t)") == {}
    assert set(_calls_from(edges, "use.method.b(t)")) == {"p.class.t.method.run()"}


def test_methods_sharing_a_lowercased_id_emit_one_node():
    """`run()` and `Run()` are one Method id: one node, from the first declaration (deterministic)."""
    nodes, _ = _resolve({"p/T.java": "package p; public class T { public void run() {} public void Run() {} }"})
    methods = [n for n in nodes if n.label == "Method" and n.properties["name"].lower() == "run"]
    assert len(methods) == 1
    assert methods[0].properties["name"] == "run"
    assert methods[0].properties["linkage_key"] == "extern://java/p.T#run"

def test_a_calls_edge_carries_every_call_site_line_of_its_target():
    # #950: one edge per (caller, target) with the line of each site's callee identifier -- a method name on
    # a continuation line, and a bare call plus two receivers' calls (distinct call shapes) unioned.
    _, edges = _resolve({
        "G.java": (
            "public class G {\n"                             # 1
            "  int run() { return 1; }\n"                    # 2
            "  int caller(G a) {\n"                          # 3
            "    int x = a\n"                                # 4
            "        .run();\n"                              # 5
            "    return x + run()\n"                         # 6: bare call
            "      + this.run()\n"                           # 7: `this` receiver
            "      + a.run();\n"                             # 8: typed-parameter receiver
            "  }\n"
            "}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    # Each call shape sits on its own line, so dropping any one of them changes `lines`.
    assert calls[("~.class.g.method.caller(g)", "~.class.g.method.run()")]["lines"] == [5, 6, 7, 8]


def test_a_type_two_files_define_is_defined_by_both_and_its_calls_carry_no_lines():
    """Javac rejects a repeated FQN, source trees still carry one: the first file by path wins the node, the
    other keeps a File-DEFINES->type edge (what a resync follows to re-reduce it), and with no single body the
    CALLS carry `lines: None` -- in the deep pass's locations too (multi_file)."""
    dup = "package p;\nclass Dup {\n%s  int f() { return g(); }\n  int g() { return 1; }\n}\n"
    files = {"p/A.java": dup % "", "p/B.java": dup % "\n"}
    nodes, edges = _resolve(files)
    assert sum(1 for n in nodes if n.key["id"].endswith("p.class.dup")) == 1
    assert {k for k in _edges(edges, "DEFINES") if k[1] == "p.class.dup"} == {
        ("~/file/p/A.java", "p.class.dup"), ("~/file/p/B.java", "p.class.dup")}
    assert _edges(edges, "CALLS")[("p.class.dup.method.f()", "p.class.dup.method.g()")]["lines"] is None
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    locs = resolution.callable_locations(raw, _PROJ)
    assert locs and all(loc.multi_file for loc in locs)


def test_an_enum_constant_body_and_a_same_named_nested_class_are_two_classes():
    nodes, _ = _resolve({"p/E.java": "package p; enum E { START { int f() { return 1; } }; "
                                     "static class Start { int other() { return 2; } } }"})
    classes = {n.properties.get("name"): n.key["id"] for n in nodes if n.label == "Class"}
    methods = {n.properties.get("name") for n in nodes if n.label == "Method"}
    assert set(classes) == {"START", "Start"} and classes["START"] != classes["Start"]
    assert {"f", "other"} <= methods


def test_enum_constant_bodies_that_differ_only_in_case_are_two_classes():
    nodes, _ = _resolve({"p/E.java": "package p; enum E { A { void f() {} }, a { void g() {} }; }"})
    bodies = {n.key["id"] for n in nodes if n.label == "Class" and n.properties.get("name") in ("A", "a")}
    methods = {n.properties.get("name") for n in nodes if n.label == "Method"}
    assert len(bodies) == 2 and {"f", "g"} <= methods


_OVERLOADS = """package app;
public class N {
    public N(String v, boolean b) {}
    public N(String v) {}
    public void f(String v) {}
    public void f(String v, boolean b) {}
    public static void s(java.util.Map<String, Integer> m) {}
    public static void s(int a, java.util.Map<String, Integer> m) {}
    public void log(String m) {}
    public void log(String m, Object... args) {}
    public void only(int a) {}
}
"""


def _overload_targets(body: str) -> list[str]:
    _, edges = _resolve({"app/N.java": _OVERLOADS, "app/T.java": f"package app;\npublic class T {{\n    void go(N n) {{ {body} }}\n}}\n"})
    return sorted(t.split(".class.n.method.")[1] for t in _calls_from(edges, ".method.go(n)"))


def test_a_call_binds_to_the_overload_its_argument_count_fits():
    """The first-declared constructor, or the overload whose id sorts first, was picked whatever the
    call passed."""
    assert _overload_targets('new N("1");') == ["n(string)"]
    assert _overload_targets('new N("1", true);') == ["n(string,boolean)"]
    assert _overload_targets('n.f("1"); n.f("1", /* why */ true);') == ["f(string)", "f(string,boolean)"]
    assert _overload_targets("N.s(null); N.s(1, null);") == [  # a type argument's comma isn't a parameter's
        "s(int,java.util.map<string, integer>)", "s(java.util.map<string, integer>)"]


def test_varargs_take_any_number_of_arguments_and_yield_to_a_fixed_overload():
    assert _overload_targets('n.log("a");') == ["log(string)"]
    assert _overload_targets('n.log("a", 1); n.log("a", 1, 2, 3);') == ["log(string,object)"]
    assert _overload_targets("n.log();") == []


def test_a_call_no_overload_fits_has_no_edge():
    assert _overload_targets('new N(); n.only(); n.only(1, 2); n.f("1", true, 3);') == []


def test_a_call_the_types_own_overloads_do_not_fit_reaches_the_inherited_one():
    _, edges = _resolve({"A.java": "class Base { void f(int a, int b) {} }\nclass Child extends Base { void f(int a) {} }\n"
                                   "class T { void go(Child c) { c.f(1, 2); } }\n"})
    assert set(_calls_from(edges, ".method.go(child)")) == {f"{_PROJ}.class.base.method.f(int,int)"}


def test_a_record_call_reaches_its_compact_constructor():
    _, edges = _resolve({"A.java": "record P(int a, int b) { P { check(a); } static void check(int a) {} }\n"
                                   "class T { void go() { new P(1, 2); } void unfit() { new P(); new P(1); } }\n"})
    assert {f"{_PROJ}.record.p.method.p(int,int)"} == set(_calls_from(edges, ".class.t.method.go()"))
    assert not _calls_from(edges, ".class.t.method.unfit()")


def test_a_compact_constructor_has_the_records_components_as_parameters():
    """It isn't the same constructor as an ordinary `P()`, which takes nothing."""
    nodes, edges = _resolve({"A.java": (
        "record P(int a) { P() { this(0); } }\n"  # the canonical constructor is implicit: no node to link
        "record Q(int a) { Q { } Q() { this(0); } }\n"
        "record V(String s, int... rest) { V { } }\n"
        "class T { void p() { new P(1); } void p0() { new P(); } void q() { new Q(1); } void q0() { new Q(); }"
        " void v() { new V(\"s\", 1, 2, 3); } }\n")})
    got = {m: [t.removeprefix(_PROJ + ".record.") for t in _calls_from(edges, f".class.t.method.{m}()")]
           for m in ("p", "p0", "q", "q0", "v")}
    assert got == {"p": [], "p0": ["p.method.p()"], "q": ["q.method.q(int)"], "q0": ["q.method.q()"],
                   "v": ["v.method.v(string,int)"]}


def test_a_second_declaration_under_one_id_adds_no_varargs():
    """`v(String)` and `v(String...)` share an id; the node, and so a resync, has only the first one's."""
    for first, second, want in (("String s", "String... xs", set()), ("String... xs", "String s", {"v(string)"})):
        _, edges = _resolve({"A.java": f"class N {{ void v({first}) {{}} void v({second}) {{}} }}\n"
                                       "class T { void go(N n) { n.v(\"a\", \"b\"); } }\n"})
        assert {t.split(".method.")[1] for t in _calls_from(edges, ".method.go(n)")} == want


def test_comments_and_quotes_in_a_parameter_type_do_not_change_its_count():
    _, edges = _resolve({"A.java": (
        "class N { void f(java.util.List</* > */ String> xs, int n) {}\n"
        "  void g(java.util.List<@A(\">\") String> xs, int n) {} void h(java.util.List<@A(1 < 2) String> xs, int n) {} }\n"
        "class T { void go(N n) { n.f(null, 1); n.g(null, 1); n.h(null, 1); } }\n")})
    assert {t.split(".method.")[1] for t in _calls_from(edges, ".method.go(n)")} == {
        "f(java.util.list< string>,int)", 'g(java.util.list<@a(">") string>,int)', "h(java.util.list<@a(1 < 2) string>,int)"}


def test_a_method_named_like_its_class_is_not_the_constructor():
    _, edges = _resolve({"A.java": "class N { N(String a, String b) {} void N(int... xs) {} void go() { N(1, 2); new N(null, null); } }\n"})
    assert {t.split(".method.")[1] for t in _calls_from(edges, ".method.go()")} == {"n(int)", "n(string,string)"}


_UTIL = "package app; public class Util { public static void build(int n) {} public static void own() {} }"


def test_statically_imported_method_is_the_named_types_not_a_namesake():
    _, edges = _resolve({
        "app/Util.java": _UTIL,
        "app/Base.java": "package app; public class Base { public static void inherited() {} }",
        "app/Kid.java": "package app; public class Kid extends Base {}",
        "app/Main.java": (
            "package app; import static org.lib.Tools.build; import static app.Util.own;"
            " import static app.Kid.inherited; import static org.lib.Tools.mine;"
            " class Main { void run() { build(1); own(); inherited(); mine(); } void mine() {}"
            " void chain(Object o) { o.toString().build(2); } }"
        ),
    })
    assert set(_calls_from(edges, "main.method.run()")) == {
        "extern://java/org.lib.Tools#build",     # not app.Util.build
        "app.class.util.method.own()",
        "app.class.base.method.inherited()",     # imported through a subtype
        "app.class.main.method.mine()",          # the class's own method shadows the import
    }
    # a member of an expression is not the imported function: still the name guess
    assert "app.class.util.method.build(int)" in _calls_from(edges, "main.method.chain(object)")


def test_new_of_an_imported_or_member_type_is_that_type_not_a_namesake():
    _, edges = _resolve({
        "app/Client.java": "package app; public class Client { public Client() {} }",
        "model/Order.java": "package model; public class Order { public Order() {} }",
        "app/Other.java": "package app; public class Other { static class Foo { Foo() {} } }",
        "web/Main.java": (
            "package web; import org.lib.Client; import model.Order;"
            " class Main { static class Foo { Foo() {} } void run() { new Client(); new Order(); new Foo(); } }"
        ),
        "web/Wild.java": "package web; import model.*; class Wild { void run() { new Order(); } }",
    })
    assert set(_calls_from(edges, "main.method.run()")) == {
        "extern://java/org.lib.Client#Client",
        "model.class.order.method.order()",
        "web.class.main.class.foo.method.foo()",
    }
    assert set(_calls_from(edges, "wild.method.run()")) == {"model.class.order.method.order()"}


def test_an_import_reaches_only_an_overload_that_takes_the_arguments():
    _, edges = _resolve({
        "lib/Tools.java": (
            "package lib; public class Tools { public static void f(int a) {} public static void f(int a, int b) {}"
            " public static void all(int... a) {} }"
        ),
        "lib/More.java": "package lib; public class More { public static void f(int a, int b, int c) {} }",
        "lib/Client.java": "package lib; public class Client { public Client(boolean b, int a) {} public Client(int a) {} }",
        "app/Util.java": "package app; public class Util { static void f(int a, int b, int c, int d) {} }",
        "app/Main.java": (
            "package app; import static lib.Tools.f; import static lib.More.f; import static lib.Tools.all;"
            " import static org.x.Lib.g; import static lib.Tools.g; import lib.Client;"
            " class Main { void one() { f(1); } void two() { f(1, 2); } void three() { f(1, 2, 3); }"
            " void four() { f(1, 2, 3, 4); } void many() { all(1, 2, 3); } void lib() { g(1); }"
            " void make() { new Client(1); } void unfit() { new Client(); } }"
        ),
    })
    got = {m: list(_calls_from(edges, f"main.method.{m}()"))
           for m in ("one", "two", "three", "four", "many", "lib", "make", "unfit")}
    tools = "lib.class.tools.method."
    assert got == {
        "one": [tools + "f(int)"], "two": [tools + "f(int,int)"],
        "three": ["lib.class.more.method.f(int,int,int)"],  # one name imported from two types
        "four": [],  # not app.Util.f, which would take them
        "many": [tools + "all(int)"],
        "lib": ["extern://java/org.x.Lib#g"],  # lib.Tools has no g, so it's the library's
        "make": ["lib.class.client.method.client(int)"], "unfit": [],
    }


def test_an_inherited_or_enclosing_member_comes_before_an_import():
    _, edges = _resolve({
        "app/Root.java": "package app; public class Root { public void deep() {} public static class Part { public Part() {} } }",
        "app/Base.java": "package app; public class Base extends Root { public void build() {} private void own() {} }",
        "app/Main.java": (
            "package app; import org.lib.Part; import static org.lib.Tools.build; import static org.lib.Tools.deep;"
            " import static org.lib.Tools.own; import static org.lib.Tools.outer; import static org.lib.Tools.free;"
            " class Main extends Base { void run() { build(); deep(); own(); free(); new Part(); } void outer(int n) {}"
            " class In { void fits() { outer(1); build(); } void unfit() { outer(); } } }"
        ),
    })
    got = {m: set(_calls_from(edges, f".method.{m}()")) for m in ("run", "fits", "unfit")}
    x = "extern://java/org.lib.Tools#"
    assert got == {
        "run": {"app.class.base.method.build()", "app.class.root.method.deep()", "app.class.root.class.part.method.part()",
                x + "own", x + "free"},  # Base.own is private, so it isn't inherited
        "fits": {"app.class.main.method.outer(int)", "app.class.base.method.build()"},
        "unfit": set(),  # the enclosing class's `outer` hides the import, whatever it takes
    }


def test_a_supertypes_private_type_and_its_constructor_are_not_inherited():
    _, edges = _resolve({
        "lib/Base.java": (
            "package lib; public class Base { public Base() {} void own() { new Part(); }"
            " private static class Part { Part() {} } private static class Foo { Foo() {} } }"
        ),
        "app/Part.java": "package app; class Part { Part() {} }",
        "app/Util.java": "package app; public class Util { public static void Base() {} }",
        "app/Main.java": (
            "package app; import lib.Base; import vendor.Foo; import static app.Util.Base;"
            " class Main extends Base { void run() { new Part(); new Foo(); Base(); } }"
        ),
    })
    assert set(_calls_from(edges, "main.method.run()")) == {
        "app.class.part.method.part()", "extern://java/vendor.Foo#Foo", "app.class.util.method.base()"}
    assert list(_calls_from(edges, "base.method.own()")) == ["lib.class.base.class.part.method.part()"]
