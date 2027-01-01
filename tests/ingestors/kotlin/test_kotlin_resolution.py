"""Unit tests for the project-wide Kotlin resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Exercises the package tier, top-level Function/Field emission, EXTENDS/IMPLEMENTS to
project types only, DEPENDS_ON type references, and CALLS resolution (receiver-typed field method,
bare same-type, top-level function, constructor via a receiver-less type call, imports, overloads by
argument count, and ADR 0004 external placeholders + linkage keys)."""

from __future__ import annotations

from auryn.ingestors.kotlin import resolution
from auryn.ingestors.kotlin.file_parser import parse_source
from auryn.ingestors.kotlin.ids import project_id

_PROJ = project_id("demo")
# The fixtures below are root-level files (no `<module>/src/main/kotlin/` subproject layout), so they
# hang off the Project directly -- NO Module tier (that appears only when there are real subprojects).
# `tail` renders the Project root as `~`, so a packaged type reads `p.class.widget` and a default-
# package type reads `~.class.t`. See test_kotlin_modules.py for the multi-module collision coverage.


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
        "com/acme/model/Store.kt": "package com.acme.model\nclass Store",
        "com/acme/app/Main.kt": "package com.acme.app\nclass Main",
    })
    assert _edges(edges, "HAS_PACKAGE") == {("~", "com"): {}}
    subs = set(_edges(edges, "HAS_SUBPACKAGE"))
    assert ("com", "com.acme") in subs
    assert ("com.acme", "com.acme.model") in subs
    assert ("com.acme", "com.acme.app") in subs


def test_default_package_types_hang_off_project():
    _, edges = _resolve({"T.kt": "class T"})
    assert ("~", "~.class.t") in _edges(edges, "HAS_TYPE")  # root-level, no package -> Project HAS_TYPE


def test_extends_implements_project_types_only():
    _, edges = _resolve({
        "p/Base.kt": "package p\nabstract class Base",
        "p/Named.kt": "package p\ninterface Named",
        "p/Widget.kt": "package p\nclass Widget : Base(), Named",
        "p/Orphan.kt": "package p\nclass Orphan : Thread(), Runnable",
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
        "p/Base.kt": "package p\ninterface Base",
        "p/Sub.kt": "package p\ninterface Sub : Base",
    })
    assert ("p.interface.sub", "p.interface.base") in _edges(edges, "EXTENDS")
    assert _edges(edges, "IMPLEMENTS") == {}


def test_object_implements_interface():
    _, edges = _resolve({
        "p/Named.kt": "package p\ninterface Named",
        "p/Registry.kt": "package p\nobject Registry : Named",
    })
    assert ("p.class.registry", "p.interface.named") in _edges(edges, "IMPLEMENTS")


def test_extends_implements_uses_generic_arity():
    """#1339: a generic base resolves by arity, never to a same-named non-generic type."""
    _, edges = _resolve({
        "p/Types.kt": (
            "package p\n"
            "interface IBar\n"
            "interface IBar<T>\n"
            "open class Base\n"
            "open class Base<T>\n"
            "class Foo<T> : Base<T>(), IBar<T>\n"
            "class Bar : Base(), IBar\n"
        ),
    })
    assert set(_edges(edges, "IMPLEMENTS")) == {
        ("p.class.foo`1", "p.interface.ibar`1"),
        ("p.class.bar", "p.interface.ibar"),
    }
    assert set(_edges(edges, "EXTENDS")) == {
        ("p.class.foo`1", "p.class.base`1"),
        ("p.class.bar", "p.class.base"),
    }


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
    assert resolution._generic_arity('Base<@A(")") String, Int>') == 2
    assert resolution._generic_arity("Base<@A(',') String, Int>") == 2


def test_generic_arity_ignores_commas_in_comments():
    assert resolution._generic_arity("Base<String /* left, right */>") == 1
    assert resolution._generic_arity("Base</* left, right */ String, Int>") == 2
    assert resolution._generic_arity("Base<String // left, right\n>") == 1


def test_depends_on_param_return_and_field_types():
    _, edges = _resolve({
        "p/Store.kt": "package p\nclass Store",
        "p/Main.kt": (
            "package p\n"
            "class Main {\n"
            "  private val s: Store? = null\n"
            "  fun make(x: Store): Store { return x }\n"
            "}\n"
        ),
    })
    dep = _edges(edges, "DEPENDS_ON")
    assert ("p.class.main.field.s", "p.class.store") in dep
    assert ("p.class.main.method.make(store)", "p.class.store") in dep


def test_calls_receiver_typed_bare_and_constructor():
    _, edges = _resolve({
        "p/Store.kt": "package p\nclass Store { fun put(v: String) {} }",
        "p/Widget.kt": (
            "package p\n"
            "class Widget(private val store: Store) {\n"
            "  fun save() { store.put(render()) }\n"
            "  private fun render(): String { return \"\" }\n"
            "}\n"
        ),
        "p/Main.kt": "package p\nclass Main { fun make(s: Store): Widget { return Widget(s) } }",
    })
    calls = _edges(edges, "CALLS")
    # receiver-typed: store (field: Store) -> Store.put
    put = next(((f, t) for (f, t), p in calls.items() if t.endswith("store.method.put(string)")), None)
    assert put is not None and calls[put].get("receiver_type") == "Store"
    # bare same-type: save -> render
    assert ("p.class.widget.method.save()", "p.class.widget.method.render()") in calls
    # Widget(s) -> Widget's (primary) constructor (Kotlin has no `new`)
    assert any(t.endswith("widget.method.widget(store)") for (_f, t) in calls)


def test_top_level_function_calls_resolve():
    nodes, edges = _resolve({
        "p/Top.kt": "package p\nfun main() { greet() }\nfun greet() {}\n",
    })
    functions = {n.properties["name"] for n in nodes if n.label == "Function"}
    assert {"main", "greet"} <= functions
    assert ("p.fn.main()", "p.fn.greet()") in _edges(edges, "CALLS")
    # top-level funs hang off their Package via HAS_FUNCTION.
    assert ("p", "p.fn.greet()") in _edges(edges, "HAS_FUNCTION")
    assert "p.fn.greet()" in {frm for frm, _file in _edges(edges, "DEFINED_IN")}  # and name their file


def test_top_level_property_becomes_field():
    nodes, edges = _resolve({"p/Consts.kt": "package p\nval VERSION: String = \"1.0\"\n"})
    field = next((n for n in nodes if n.label == "Field" and n.properties["name"] == "VERSION"), None)
    assert field is not None
    assert ("p", "p.field.version") in _edges(edges, "HAS_FIELD")


def test_ambiguous_type_left_unresolved():
    _, edges = _resolve({
        "a/Store.kt": "package a\nclass Store",
        "b/Store.kt": "package b\nclass Store",
        "c/Use.kt": "package c\nclass Use { fun make(): Store? { return null } }",
    })
    dep = _edges(edges, "DEPENDS_ON")
    targets = {t for (f, t) in dep if "use" in f}
    assert targets <= {"a.class.store", "b.class.store"} and len(targets) <= 1


# -- ADR 0004: cross-repo symbol resolution (placeholders + linkage keys) -------------------

def _placeholders(nodes):
    return {n.key["id"]: n for n in nodes
            if n.label == "Method" and n.properties.get("resolved") is False}


def test_stdlib_and_external_calls_become_placeholders():
    """An unresolved-but-nameable call surfaces as a placeholder Method (resolved:false, origin,
    extern:// id) reached by an ordinary CALLS edge marked external."""
    nodes, edges = _resolve({
        "p/Svc.kt": (
            "package p\n"
            "import com.thirdparty.Lists\n"
            "class Svc {\n"
            "  private var items: MutableList<String> = ArrayList()\n"
            "  fun go() {\n"
            "    items.add(\"x\")\n"   # field receiver, Kotlin stdlib -> kotlin.collections.MutableList#add
            "    Lists.of()\n"        # static call on an imported third-party type
            "    Widget()\n"          # receiver-less call of a non-project type -> external constructor
            "  }\n"
            "}\n"
        ),
    })
    ph = _placeholders(nodes)
    # (a) stdlib field-receiver call, keyed by the receiver's real fqcn.
    add_key = "extern://kotlin/kotlin.collections.MutableList#add"
    assert add_key in ph
    assert ph[add_key].properties["name"] == "add"
    assert ph[add_key].properties["qualified_name"] == "kotlin.collections.MutableList#add"
    assert ph[add_key].properties["origin"] == "stdlib"
    assert ph[add_key].properties["linkage_key"] == add_key
    # (b) static call on an imported third-party type -> origin "external".
    assert "extern://kotlin/com.thirdparty.Lists#of" in ph
    assert ph["extern://kotlin/com.thirdparty.Lists#of"].properties["origin"] == "external"
    # (c) receiver-less constructor of a non-project type -> a constructor placeholder.
    assert "extern://kotlin/Widget#Widget" in ph

    calls = _edges(edges, "CALLS")
    add_edge = next((p for (_f, t), p in calls.items() if t == add_key), None)
    assert add_edge is not None
    assert add_edge["resolution"] == "external"
    assert add_edge.get("receiver_type") == "MutableList"


def test_project_type_missing_member_stays_dropped():
    """GUARD: a missing member of a *project* type is intra-project dangling, not external -- it is
    left dropped (no placeholder, no edge)."""
    nodes, edges = _resolve({
        "p/Store.kt": "package p\nclass Store { fun put(v: String) {} }",
        "p/User.kt": (
            "package p\n"
            "class User(private val store: Store) {\n"
            "  fun run() { store.absent() }\n"  # Store is a project type with no `absent`
            "}\n"
        ),
    })
    assert _placeholders(nodes) == {}
    assert not any(t.startswith("extern://") for (_f, t) in _edges(edges, "CALLS"))


def test_real_callables_carry_linkage_key():
    """Every externally-visible (public/protected) method/function carries a project-independent
    linkage_key; private/internal ones are off the cross-repo surface."""
    nodes, _ = _resolve({
        "com/acme/Billing.kt": (
            "package com.acme\n"
            "class Billing {\n"
            "  fun charge() {}\n"                  # public (default) -> linkage
            "  protected fun total(): Int = 0\n"   # protected -> linkage
            "  internal fun helper() {}\n"         # internal (module-visible only) -> no linkage
            "  private fun secret() {}\n"          # private -> no linkage
            "}\n"
        ),
        "com/acme/util/Util.kt": "package com.acme.util\nfun compute() {}\n",  # top-level fun
    })
    methods = {n.properties["name"]: n for n in nodes if n.label == "Method"}
    assert methods["charge"].properties["linkage_key"] == "extern://kotlin/com.acme.Billing#charge"
    assert methods["total"].properties["linkage_key"] == "extern://kotlin/com.acme.Billing#total"
    assert "linkage_key" not in methods["helper"].properties
    assert "linkage_key" not in methods["secret"].properties
    compute = next(n for n in nodes if n.label == "Function" and n.properties["name"] == "compute")
    assert compute.properties["linkage_key"] == "extern://kotlin/com.acme.util.compute"


def test_doc_property_reaches_nodes():
    nodes, _ = _resolve({
        "p/Store.kt": (
            "package p\n"
            "/** Store persists widgets. */\n"
            "class Store {\n"
            "  /** Puts a value. */\n"
            "  fun put(v: String) {}\n"
            "}\n"
        ),
    })
    store = next(n for n in nodes if n.label == "Class" and n.properties["name"] == "Store")
    put = next(n for n in nodes if n.label == "Method" and n.properties["name"] == "put")
    assert store.properties["doc"] == "Store persists widgets."
    assert put.properties["doc"] == "Puts a value."


def test_a_calls_edge_carries_every_call_site_line_of_its_target():
    # #950: one edge per (caller, target) with the line of each site's callee identifier -- a member name on
    # a continuation line, and a bare call plus two receivers' calls (distinct call shapes) unioned.
    _, edges = _resolve({
        "G.kt": (
            "class G {\n"                                    # 1
            "    fun run(): Int = 1\n"                       # 2
            "    fun caller(a: G): Int {\n"                  # 3
            "        val x = a\n"                            # 4
            "            .run()\n"                           # 5
            "        return x + run() + this.run() + a.run()\n"  # 6
            "    }\n"
            "}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert calls[("~.class.g.method.caller(g)", "~.class.g.method.run()")]["lines"] == [5, 6]


def test_a_caller_id_defined_in_several_files_carries_no_call_site_lines():
    # Two files' top-level `fun main()` in one package share one id; their CALLS merge onto one edge, and a
    # line without its file would be last-writer-wins, so the edge carries no `lines`.
    _, edges = _resolve({
        "a.kt": "package p\nfun helper() {}\nfun main() {\n    helper()\n}\n",
        "b.kt": "package p\nfun main() {\n\n    helper()\n}\nfun other() {\n    helper()\n}\n",
    })
    calls = _edges(edges, "CALLS")
    main = next(v for k, v in calls.items() if k[0].endswith("fun.main()") or ".main(" in k[0])
    assert main["lines"] is None  # present and None, not omitted: a resync must clear a stale value
    other = next(v for k, v in calls.items() if ".other(" in k[0])
    assert other["lines"] == [7]


_OVERLOADS = """package app
class N(val v: String, val b: Boolean) {
    constructor(v: String) : this(v, true)
    fun f(v: String) {}
    fun f(v: String, b: Boolean) {}
}
class D(val a: Int, val b: Int = 0)
fun h(a: Int) {}
fun h(a: Int, b: Int) {}
fun w(a: Int, block: () -> Unit) {}
fun w(block: () -> Unit) {}
fun v(vararg xs: Int) {}
interface B {
    fun pad(p: Int = 0)
}
class C : B {
    override fun pad(p: Int) {}
}
"""


def _overload_targets(body: str) -> list[str]:
    _, edges = _resolve({"N.kt": _OVERLOADS, "T.kt": f"package app\nfun go(n: N, c: C) {{\n{body}\n}}\n"})
    return sorted(e.to_key["id"].split("/app.")[-1] for e in edges
                  if e.rel_type == "CALLS" and e.from_key["id"].endswith(".fn.go(n,c)"))


def test_a_call_binds_to_the_overload_its_argument_count_fits():
    assert _overload_targets('N("1")') == ["class.n.method.n(string)"]
    assert _overload_targets('N("1", true)') == ["class.n.method.n(string,boolean)"]
    assert _overload_targets('n.f("1")\nn.f("1", true)') == ["class.n.method.f(string)", "class.n.method.f(string,boolean)"]
    assert _overload_targets("h(1, 2)") == ["fn.h(int,int)"]
    assert _overload_targets("h(1, 2, 3)\nN()") == []


def test_defaults_varargs_and_a_trailing_lambda_count():
    assert _overload_targets("D(1)") == ["class.d.method.d(int,int)"]
    assert _overload_targets("w(1) { }") == ["fn.w(int,() -> unit)"]
    assert _overload_targets("w { }") == ["fn.w(() -> unit)"]
    assert _overload_targets("v()\nv(1, 2, 3)") == ["fn.v(int)"]


def test_a_spread_array_reaches_only_a_vararg():
    _, edges = _resolve({"a.kt": (
        "package app\nfun f(a: Array<Int>) {}\nfun f(vararg xs: Int) {}\nfun g(a: Int) {}\n"
        "fun h(head: Boolean, vararg xs: Int) {}\n"
        "fun go(xs: IntArray) { f(*xs)\n g(*xs) }\n"
        "fun rest(xs: IntArray) { h(*xs) }\nfun head(xs: IntArray) { h(true, *xs) }\n")})
    assert set(_edges(edges, "CALLS")) == {
        ("app.fn.go(intarray)", "app.fn.f(int)"), ("app.fn.head(intarray)", "app.fn.h(boolean,int)")}


def test_a_top_level_function_the_arguments_do_not_fit_hides_other_types_members():
    """`log(1)` is no call of `Other.log`, which isn't in scope, nor `Build()` one of a library class."""
    _, edges = _resolve({"a.kt": (
        "package app\nfun log(a: Int, b: Int) {}\nfun Build(x: Int) {}\nclass Other {\n    fun log(x: Int) {}\n}\n"
        "fun go() { log(1)\n Build() }\n"
        "class Own {\n    fun log(x: Int) {}\n    fun run() { log(1) }\n}\n"
        "open class Base {\n    fun log(x: Int) {}\n}\nclass Sub : Base() {\n    fun run() { log(1) }\n}\n")})
    calls = _edges(edges, "CALLS")
    assert {(f, t) for f, t in calls if ".base" not in t or "sub" not in f} == {
        ("app.class.own.method.run()", "app.class.own.method.log(int)")}
    assert ("app.class.sub.method.run()", "app.class.base.method.log(int)") in calls  # inherited: in scope


def test_an_override_is_called_with_its_bases_defaults():
    """An `override` (like an `actual`) can't restate them: `c.pad()` is legal and calls it."""
    assert _overload_targets("c.pad()") == ["class.c.method.pad(int)"]


def test_a_multiplatform_actual_constructor_is_called_with_the_expect_defaults():
    _, edges = _resolve({"a.kt": "package app\nactual class L actual constructor(a: Int, b: Int)\n",
                         "t.kt": "package app\nfun go() { L(1) }\n"})
    assert [e.to_key["id"].split("package/app.")[1] for e in edges if e.rel_type == "CALLS"] == ["class.l.method.l(int,int)"]


def _targets_of(files: dict[str, str]) -> dict[str, str]:
    """{caller function: the callable it calls} over the `go*` functions, as (lowercased) ids without the package."""
    _, edges = _resolve(files)
    return {e.from_key["id"].split(".fn.")[1].split("(")[0]: e.to_key["id"].split("/app.")[-1]
            for e in edges if e.rel_type == "CALLS" and ".fn.go" in e.from_key["id"]}


def test_an_override_needs_the_arguments_its_base_gives_no_default():
    files = {
        "b.kt": ("package app\ninterface Root {\n    fun f(a: Int)\n    fun g(a: Int, b: Int = 0)\n}\n"
                 "open class Mid : Root {\n    override fun f(a: Int) {}\n    override fun g(a: Int, b: Int) {}\n}\n"),
        "c.kt": ("package app\nclass C : Mid() {\n    override fun f(a: Int) {}\n    fun f(a: Int = 0, b: Int = 0) {}\n"
                 "    override fun g(a: Int, b: Int) {}\n}\n"),
        "t.kt": ("package app\nfun go0(c: C) { c.f() }\nfun go1(c: C) { c.f(1) }\n"
                 "fun goG(c: C) { c.g(1) }\nfun goNone(c: C) { c.g() }\n"),
    }
    assert _targets_of(files) == {
        "go0": "class.c.method.f(int,int)",  # the overload with two defaults, not the override of f(a)
        "go1": "class.c.method.f(int)",
        "gog": "class.c.method.g(int,int)",  # the default is Root's, two levels up
    }


def test_an_overrides_defaults_are_not_read_from_another_overload():
    assert _targets_of({"a.kt": (
        "package app\ninterface I<T> {\n    fun f(x: String = \"\")\n    fun g(x: T, y: Int = 0)\n}\n"
        "interface J {\n    fun f(x: Int)\n}\n"
        "class C : I<Long>, J {\n    override fun f(x: String) {}\n    override fun f(x: Int) {}\n"
        "    override fun g(x: Long, y: Int) {}\n}\n"
        "fun goF(c: C) { c.f() }\nfun goG(c: C) { c.g(1) }\nfun goNone(c: C) { c.g() }\n"
    )}) == {"gof": "class.c.method.f(string)", "gog": "class.c.method.g(long,int)"}


def test_defaults_are_read_once_through_a_shared_ancestor():
    """Two interfaces a level, each extending both above it: 2^40 paths lead to Root."""
    text = "package app\ninterface A0 {\n    fun f(x: Int = 0)\n    fun g(x: Int)\n}\ninterface B0 : A0\n"
    for i in range(1, 41):
        text += f"interface A{i} : A{i - 1}, B{i - 1}\ninterface B{i} : B{i - 1}, A{i - 1}\n"
    text += ("class C : A40, B40 {\n    override fun f(x: Int) {}\n    override fun g(x: Int) {}\n}\n"
             "fun goF(c: C) { c.f() }\nfun goG(c: C) { c.g() }\n")
    assert _targets_of({"a.kt": text}) == {"gof": "class.c.method.f(int)"}


def test_defaults_are_read_through_a_hierarchy_thousands_of_levels_deep():
    """A 1,500-level interface chain and class chain, the subtype written first so nothing is looked up
    ahead of it: the walk up to the defaults doesn't run out of stack."""
    depth = 1500
    text = (f"package app\nclass C : K{depth}(), I{depth} {{\n    override fun f(x: Int) {{}}\n"
            f"    override fun g(y: Int) {{}}\n}}\nfun goF(c: C) {{ c.f() }}\nfun goG(c: C) {{ c.g() }}\n")
    for i in range(depth, 0, -1):
        text += (f"interface I{i} : I{i - 1} {{\n    override fun f(x: Int)\n}}\n"
                 f"interface J{i} : J{i - 1}\nopen class K{i} : K{i - 1}() {{\n    override fun g(y: Int) {{}}\n}}\n")
    text += ("interface I0 {\n    fun f(x: Int = 0)\n}\ninterface J0 {\n    fun h(z: Int = 0)\n}\n"
             f"open class K0 {{\n    open fun g(y: Int = 1) {{}}\n}}\nclass D : J{depth} {{\n    override fun h(z: Int) {{}}\n}}\n"
             "fun goH(d: D) { d.h() }\n")
    assert _targets_of({"a.kt": text}) == {
        "gof": "class.c.method.f(int)", "gog": "class.c.method.g(int)", "goh": "class.d.method.h(int)"}


def test_a_method_named_like_its_class_is_not_the_constructor():
    assert _targets_of({"a.kt": (
        "package app\nclass Foo(a: Int) {\n    fun Foo(x: Int, y: Int = 0) {}\n}\nfun go(f: Foo) { f.Foo(1) }\nfun goNew() { Foo(1) }\n"
    )}) == {"go": "class.foo.method.foo(int,int)", "gonew": "class.foo.method.foo(int)"}


def test_an_override_of_a_base_outside_the_project_may_need_no_argument():
    assert _targets_of({
        "c.kt": "package app\nclass C : org.lib.Base() {\n    override fun f(a: Int) {}\n}\n",
        "t.kt": "package app\nfun go(c: C) { c.f() }\n",
    }) == {"go": "class.c.method.f(int)"}


def test_an_actual_needs_the_arguments_its_expect_gives_no_default():
    files = {
        "common.kt": (
            "package app\nexpect class L(a: Int, b: Int = 0) {\n    fun m(a: Int, b: Int = 0)\n"
            "    companion object {\n        fun of(a: Int, b: Int = 0): L\n    }\n}\n"
            "expect fun top(a: Int, b: Int = 0)\n"
        ),
        "jvm.kt": (
            "package app\nactual class L actual constructor(a: Int, b: Int) {\n"
            "    internal constructor(a: Int, b: Int, c: Int) : this(a, b)\n"
            "    actual fun m(a: Int, b: Int) {}\n"
            "    actual companion object {\n        actual fun of(a: Int, b: Int): L = L(a, b)\n    }\n}\n"
            "actual fun top(a: Int, b: Int) {}\n"
        ),
    }
    calls = {
        "goM1(l: L) { l.m(1) }": "class.l.method.m(int,int)", "goM0(l: L) { l.m() }": None,
        "goTop1() { top(1) }": "fn.top(int,int)", "goTop0() { top() }": None,
        "goNew1() { L(1) }": "class.l.method.l(int,int)", "goNew0() { L() }": None,
    }
    files["t.kt"] = "package app\n" + "".join(f"fun {c}\n" for c in calls)
    assert _targets_of(files) == {c.split("(")[0].lower(): t for c, t in calls.items() if t}
    # the actual side alone in reach of the pick (its file sorts first): the same answers
    files = {"a_jvm.kt": files["jvm.kt"], "common.kt": files["common.kt"], "t.kt": files["t.kt"]}
    assert _targets_of(files) == {c.split("(")[0].lower(): t for c, t in calls.items() if t}


def test_imported_name_is_the_named_declaration_not_a_namesake():
    _, edges = _resolve({
        "app/Util.kt": "package app\nfun build(n: Int) {}\nfun local() {}\nclass Client(val a: Int) { fun send() {} }",
        "model/Order.kt": (
            "package model\nclass Order(val a: Int) { fun ship() {} }\nfun price() {}\n"
            "object Reg {\n    fun find() {}\n}\n"
        ),
        "app/Main.kt": (
            "package app\n"
            "import org.lib.build\nimport org.lib.Client\nimport org.lib.fetch as get\n"
            "import model.Order\nimport model.price as cost\nimport model.Reg.find\nimport model.missing\n"
            "fun run(c: Client, o: Order) { build(1); Client(1); get(); Order(1); cost(); find(); missing(); local()\n"
            "    c.send(); o.ship() }\n"
        ),
        "app/Wild.kt": "package app\nimport model.*\nfun wild() { Order(1); price(); println(1) }\n",
    })
    calls = _edges(edges, "CALLS")
    assert {t for f, t in calls if f == "app.fn.run(client,order)"} == {
        "extern://kotlin/org.lib.build", "extern://kotlin/org.lib.Client#Client", "extern://kotlin/org.lib.fetch",
        "extern://kotlin/org.lib.Client#send",
        "model.class.order.method.order(int)", "model.fn.price()", "model.class.reg.method.find()",
        "model.class.order.method.ship()", "app.fn.local()",
    }  # and no edge for model.missing: the package is the project's, the declaration isn't there
    assert {t for f, t in calls if f == "app.fn.wild()"} >= {"model.class.order.method.order(int)", "model.fn.price()"}


def test_own_member_shadows_an_import_and_a_chained_call_ignores_it():
    _, edges = _resolve({
        "app/A.kt": (
            "package app\nimport org.lib.build\nclass A {\n    fun build() {}\n    fun run() { build() }\n}\n"
            "class B {\n    fun run(x: Any) { x.toString().build() }\n}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert {t for f, t in calls if f == "app.class.a.method.run()"} == {"app.class.a.method.build()"}
    assert "app.class.a.method.build()" in {t for f, t in calls if f == "app.class.b.method.run(any)"}


def test_an_import_reaches_only_an_overload_that_takes_the_arguments():
    _, edges = _resolve({
        "lib/Lib.kt": (
            "package lib\nfun f(a: Int) {}\nfun f(a: Int, b: Int) {}\n"
            "class Client(val b: Boolean, val a: Int) {\n    constructor(a: Int) : this(true, a)\n}\n"
            "object Reg {\n    fun find(a: Int) {}\n    fun find(a: Int, b: Int = 0, c: Int) {}\n}\n"
        ),
        "app/Util.kt": "package app\nfun f(a: Int, b: Int, c: Int) {}\n",
        "app/Main.kt": (
            "package app\nimport lib.f as g\nimport lib.f\nimport lib.Client\nimport lib.Reg.find\n"
            "fun one() { f(1) }\nfun two() { g(1, 2) }\nfun three() { f(1, 2, 3) }\n"
            "fun make() { Client(1) }\nfun unfit() { Client() }\nfun member() { find(1, 2) }\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert {(f.removeprefix("app.fn."), t) for f, t in calls} >= {
        ("one()", "lib.fn.f(int)"), ("two()", "lib.fn.f(int,int)"),
        ("make()", "lib.class.client.method.client(int)"), ("member()", "lib.class.reg.method.find(int,int,int)"),
    }
    assert not {f for f, _ in calls} & {"app.fn.three()", "app.fn.unfit()"}  # nor app's own f(a, b, c)


def test_an_inherited_enclosing_or_companion_member_comes_before_an_import():
    imports = "package app\nimport org.lib.build\nimport org.lib.make\nimport org.lib.free\n"
    _, edges = _resolve({
        "app/Root.kt": "package app\nopen class Root {\n    fun build() {}\n}\nopen class Base : Root()\n",
        "app/Main.kt": imports + (
            "class Main : Base() {\n    fun run() { build(); make(); free() }\n"
            "    inner class In {\n        fun inside() { build(); make() }\n    }\n"
            "    companion object {\n        fun make() {}\n    }\n}\n"
        ),
        "app/Lib.kt": imports + "import org.lib.Root\nclass Other : Root() {\n    fun other() { build() }\n}\n",
    })
    calls = _edges(edges, "CALLS")
    root, make, x = "app.class.root.method.build()", "app.class.main.class.companion.method.make()", "extern://kotlin/org.lib."
    assert {t for f, t in calls if f.endswith(".run()")} == {root, make, x + "free"}
    assert {t for f, t in calls if f.endswith(".inside()")} == {root, make}
    assert {t for f, t in calls if f.endswith(".other()")} == {x + "build"}  # its Root is the library's


def test_a_nested_class_has_no_outer_instance_and_a_constructor_is_no_member():
    _, edges = _resolve({
        "app/Root.kt": "package app\nopen class Root(val n: Int)\nopen class Mid : Root(0)\n",
        "app/Main.kt": (
            "package app\nimport org.lib.build\nimport org.lib.Root\n"
            "class Outer {\n    fun build() {}\n"
            "    class Nested {\n        fun nested() { build() }\n    }\n"
            "    inner class In {\n        fun inner() { build() }\n    }\n}\n"
            "object Single {\n    fun build() {}\n"
            "    class Nested {\n        fun single() { build() }\n    }\n}\n"
            "class Child : Mid() {\n    fun ctor() { Root(1) }\n}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert {t for f, t in calls if f.endswith(".nested()")} == {"extern://kotlin/org.lib.build"}
    assert {t for f, t in calls if f.endswith(".inner()")} == {"app.class.outer.method.build()"}
    assert {t for f, t in calls if f.endswith(".single()")} == {"app.class.single.method.build()"}
    assert {t for f, t in calls if f.endswith(".ctor()")} == {"extern://kotlin/org.lib.Root#Root"}


def test_calling_a_parameter_property_or_local_is_no_call_of_a_namesake():
    _, edges = _resolve({
        "app/Util.kt": "package app\nfun mine() {}\n",
        "app/Main.kt": (
            "package app\nimport org.lib.build\n"
            "fun param(build: () -> Unit, mine: suspend String.(Int) -> Unit) { build(); mine(1) }\n"
            "fun local() {\n    val build = { 1 }\n    val mine: () -> Unit = other\n    build(); mine()\n}\n"
            "fun nested() {\n    fun build() {}\n    build()\n}\n"
            "class Prop(val build: () -> Unit) {\n    fun prop() { build() }\n}\n"
            "fun value(mine: Map<String, () -> Unit>) {\n    val build = build()\n    mine()\n}\n"  # neither is callable
        ),
    })
    assert set(_edges(edges, "CALLS")) == {
        ("app.fn.value(map<string, () -> unit>)", "extern://kotlin/org.lib.build"),
        ("app.fn.value(map<string, () -> unit>)", "app.fn.mine()"),
    }


def test_a_method_comes_before_a_property_of_its_name_that_holds_a_function():
    _, edges = _resolve({"app/Main.kt": (
        "package app\n"
        "class C(val build: () -> Unit) {\n    fun build(n: Int) {}\n"
        "    fun method() { build(1) }\n    fun property() { build() }\n}\n"
        "class D(val build: () -> Unit) {\n    fun build() {}\n"
        "    fun both() { build() }\n    fun parameter(build: () -> Unit) { build() }\n}\n"
    )})
    assert set(_edges(edges, "CALLS")) == {
        ("app.class.c.method.method()", "app.class.c.method.build(int)"),
        ("app.class.d.method.both()", "app.class.d.method.build()"),
    }


def test_an_inherited_method_comes_before_a_property_of_its_name_that_holds_a_function():
    _, edges = _resolve({"app/Main.kt": (
        "package app\n"
        "open class Base {\n    fun build(n: Int) {}\n    private fun hidden(n: Int) {}\n}\n"
        "class C(val build: () -> Unit, val hidden: () -> Unit) : Base() {\n"
        "    fun inherited() { build(1) }\n    fun property() { build() }\n    fun private() { hidden(1) }\n}\n"
        "class Outer {\n    fun build() {}\n    inner class In(val build: () -> Unit) {\n        fun nearer() { build() }\n    }\n}\n"
    )})
    assert set(_edges(edges, "CALLS")) == {("app.class.c.method.inherited()", "app.class.base.method.build(int)")}


def test_a_class_nested_in_an_object_calls_what_the_object_inherits():
    source = ("package app\nimport lib.build\nopen class Base {\n    fun build() {}\n}\n"
              "%s Single : Base() {\n    class Nested {\n        fun run() { build() }\n    }\n}\n")
    for kind, target in (("object", "app.class.base.method.build()"), ("class", "lib.fn.build()")):  # no outer instance
        _, edges = _resolve({"lib/Lib.kt": "package lib\nfun build() {}\n", "app/Main.kt": source % kind})
        assert set(_edges(edges, "CALLS")) == {("app.class.single.class.nested.method.run()", target)}


def test_a_qualified_type_is_not_the_import_of_its_last_name():
    _, edges = _resolve({
        "model/Client.kt": "package model\nclass Client {\n    fun send() {}\n}\n",
        "app/Main.kt": ("package app\nimport vendor.Client\n"
                        "fun own(c: model.Client) { c.send() }\nfun library(c: Client) { c.send() }\n"),
    })
    assert set(_edges(edges, "CALLS")) == {
        ("app.fn.own(model.client)", "model.class.client.method.send()"),
        ("app.fn.library(client)", "extern://kotlin/vendor.Client#send"),
    }


def test_an_imported_member_is_the_node_a_call_on_its_type_reaches():
    _, edges = _resolve({
        "app/A.kt": "package app\nimport vendor.Registry.find\nfun a() { find() }\n",
        "app/B.kt": "package app\nimport vendor.Registry\nfun b() { Registry.find() }\n",
    })
    assert {t for _f, t in _edges(edges, "CALLS")} == {"extern://kotlin/vendor.Registry#find"}


def test_a_member_type_in_scope_comes_before_an_imported_one():
    _, edges = _resolve({
        "app/Base.kt": "package app\nopen class Base {\n    class Bar(val n: Int) {\n        fun use() {}\n    }\n}\n",
        "app/Main.kt": (
            "package app\nimport org.lib.Foo\nimport org.lib.Bar\n"
            "class Outer : Base() {\n    class Foo(val n: Int) {\n        fun use() {}\n    }\n"
            "    fun run(f: Foo, b: Bar) { Foo(1); Bar(1); f.use(); b.use() }\n}\n"
            "fun top() { Foo(1) }\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    foo, bar = "app.class.outer.class.foo.method.", "app.class.base.class.bar.method."
    assert {t for f, t in calls if f.startswith("app.class.outer.method.run")} == {
        foo + "foo(int)", foo + "use()", bar + "bar(int)", bar + "use()"}
    assert {t for f, t in calls if f == "app.fn.top()"} == {"extern://kotlin/org.lib.Foo#Foo"}


def test_a_local_function_value_hides_only_calls_in_its_own_block():
    _, edges = _resolve({
        "app/Util.kt": "package app\nfun mine() {}\n",
        "app/Main.kt": (
            "package app\nimport org.lib.build\n"
            "fun after(f: Boolean) {\n    if (f) {\n        val build = {}\n        val mine = {}\n        build(); mine()\n    }\n"
            "    build(); mine()\n}\n"
            "fun inside(f: Boolean) {\n    val build = {}\n    fun mine() {}\n    if (f) {\n        listOf(1).forEach { build(); mine() }\n    }\n}\n"
        ),
    })
    calls = [(f, t) for f, t in _edges(edges, "CALLS") if "kotlin.collections" not in t]
    assert set(calls) == {("app.fn.after(boolean)", "extern://kotlin/org.lib.build"), ("app.fn.after(boolean)", "app.fn.mine()")}


def test_a_supertypes_private_member_does_not_hide_an_import():
    _, edges = _resolve({
        "app/Base.kt": (
            "package app\nopen class Base {\n    private fun build() {}\n    private class Foo(val n: Int)\n"
            "    private companion object {\n        fun make() {}\n    }\n}\n"
        ),
        "app/Main.kt": (
            "package app\nimport org.lib.build\nimport org.lib.Foo\nimport org.lib.make\nimport org.lib.own\n"
            "class Main : Base() {\n    fun run() { build(); Foo(1); make(); own() }\n    private fun own() {}\n"
            "    inner class In {\n        fun inside() { own() }\n    }\n}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    own, x = "app.class.main.method.own()", "extern://kotlin/org.lib."
    assert {t for f, t in calls if f.endswith(".run()")} == {x + "build", x + "Foo#Foo", x + "make", own}
    assert {t for f, t in calls if f.endswith(".inside()")} == {own}


def test_a_nested_class_hides_an_import_alias():
    _, edges = _resolve({"app/Main.kt": (
        "package app\nimport vendor.Remote as Foo\n"
        "class Outer {\n    class Foo(val n: Int)\n    fun run() { Foo(1) }\n}\nfun top() { Foo(1) }\n"
    )})
    assert set(_edges(edges, "CALLS")) == {
        ("app.class.outer.method.run()", "app.class.outer.class.foo.method.foo(int)"),
        ("app.fn.top()", "extern://kotlin/vendor.Remote#Remote"),
    }


def test_calling_an_inherited_or_enclosing_property_is_no_call_of_an_import():
    _, edges = _resolve({"app/Main.kt": (
        "package app\nimport org.lib.build\nimport org.lib.done\n"
        "open class Base(val build: () -> Unit, val done: Int)\n"
        "class Child : Base({}, 1) {\n    fun run() { build(); done() }\n"  # an Int isn't callable
        "    inner class In {\n        fun inside() { build() }\n    }\n}\n"
    )})
    assert set(_edges(edges, "CALLS")) == {("app.class.child.method.run()", "extern://kotlin/org.lib.done")}


def test_the_overload_that_leaves_out_the_fewest_defaults_is_called():
    _, edges = _resolve({"app/Main.kt": (
        "package app\n"
        "fun f(a: Int, b: Int = 0, c: Int = 0) {}\nfun f(a: Int, b: String = \"\") {}\n"
        "fun g(a: Int, b: Int = 0) {}\nfun g(a: Int, vararg b: Int) {}\n"
        "fun v(a: Int = 0, b: Int = 0, vararg s: String) {}\nfun v(a: Int = 0, vararg s: String) {}\n"
        "class C {\n    fun h(a: Int, b: Int = 0, c: Int = 0) {}\n    fun h(a: Int, b: String = \"\") {}\n}\n"
        "fun t(vararg xs: Int, tail: Int = 0) {}\nfun t(vararg xs: Int) {}\n"
        "fun l(vararg xs: Int, done: () -> Unit) {}\nfun l(vararg xs: Int) {}\n"
        "fun run(c: C) { f(1); g(1); v(); c.h(1) }\n"
        "fun plain(a: IntArray) { t(1, 2); t(1, *a); l(1, 2) }\n"
        "fun named() { t(1, tail = 2); l(1) { } }\n"
    )})
    calls = _edges(edges, "CALLS")  # checked with Kotlin 2.1.0
    assert {t for f, t in calls if f.startswith("app.fn.run(")} == {
        "app.fn.f(int,string)", "app.fn.g(int,int)", "app.fn.v(int,string)", "app.class.c.method.h(int,string)"}
    # only a name or a trailing lambda reaches a parameter after a `vararg`
    assert {t for f, t in calls if f.startswith("app.fn.plain(")} == {"app.fn.t(int)", "app.fn.l(int)"}
    assert {t for f, t in calls if f.startswith("app.fn.named(")} == {"app.fn.t(int,int)", "app.fn.l(int,() -> unit)"}


def test_an_override_with_unknown_defaults_comes_after_an_overload_that_fits():
    _, edges = _resolve({"app/Main.kt": (
        "package app\nimport org.lib.Base\n"
        "class S : Base() {\n    override fun f(a: Int, b: Int) {}\n    fun f(a: Int, b: String = \"\", c: Int = 0) {}\n"
        "    override fun g(a: Int, b: Int) {}\n}\n"
        "fun one(s: S) { s.f(1); s.g(1) }\nfun two(s: S) { s.f(1, 2) }\n"
    )})
    calls, s = _edges(edges, "CALLS"), "app.class.s.method."
    assert {t for f, t in calls if f == "app.fn.one(s)"} == {s + "f(int,string,int)", s + "g(int,int)"}  # g may have a default
    assert {t for f, t in calls if f == "app.fn.two(s)"} == {s + "f(int,int)"}


def test_an_override_matches_a_base_type_that_is_spelled_differently():
    other = "    fun {0}(x: Int = 0, y: Int = 0) {{}}\n"
    assert _targets_of({"a.kt": (
        "package app\ninterface Base {\n    fun f(x: kotlin.String = \"\")\n"
        "    fun g(x: Map<out kotlin.String,Int> = emptyMap())\n    fun h(x: my.kotlin.String = z)\n}\n"
        "class C : Base {\n    override fun f(x: String) {}\n    override fun g(x: Map<out String, Int>) {}\n"
        "    override fun h(x: my.String) {}\n" + "".join(other.format(n) for n in "fgh") + "}\n"
        "fun goF(c: C) { c.f() }\nfun goG(c: C) { c.g() }\nfun goH(c: C) { c.h() }\n"
    )}) == {"gof": "class.c.method.f(string)", "gog": "class.c.method.g(map<out string, int>)",
            "goh": "class.c.method.h(int,int)"}  # `my.kotlin.String` is another type


def test_an_override_takes_its_exact_bases_defaults_and_a_collection_is_spelled_either_way():
    assert _targets_of({"a.kt": (
        "package app\ninterface I<T> {\n    fun f(x: T? = null)\n    fun f(x: Int)\n"
        "    fun g(x: kotlin.collections.List<Int> = emptyList())\n}\nclass Z\n"
        "class C : I<String> {\n    override fun f(x: String?) {}\n    override fun f(x: Int) {}\n"
        "    override fun g(x: List<Int>) {}\n    fun g(x: Z? = null, y: Z? = null) {}\n}\n"
        "fun goF(c: C) { c.f() }\nfun goG(c: C) { c.g() }\n"
    )}) == {"gof": "class.c.method.f(string?)", "gog": "class.c.method.g(list<int>)"}


def test_a_qualified_receiver_type_is_matched_by_its_whole_name():
    nodes, edges = _resolve({
        "app/Types.kt": ("package app\nclass Cursor {\n    fun close() {}\n}\n"
                         "class Can {\n    class Lid {\n        fun close() {}\n    }\n}\n"
                         "class Jar {\n    class Lid {\n        fun close() {}\n    }\n}\n"),
        "app/Main.kt": ("package app\nfun can(l: Can.Lid) { l.close() }\nfun jar(l: Jar.Lid?) { l?.close() }\n"
                        "fun full(l: app.Jar.Lid) { l.close() }\nfun library(c: okio.Buffer.Cursor) { c.close() }\n"),
        "ui/Ui.kt": "package ui\nimport app.Jar\nimport app.Jar as J\nfun imported(l: Jar.Lid) { l.close() }\nfun alias(l: J.Lid) { l.close() }\n",
    })
    can, jar = "app.class.can.class.lid.method.close()", "app.class.jar.class.lid.method.close()"
    assert sorted((f.split("(")[0], t) for f, t in _edges(edges, "CALLS")) == [
        ("app.fn.can", can), ("app.fn.full", jar), ("app.fn.jar", jar),
        ("app.fn.library", "extern://kotlin/okio.Buffer.Cursor#close"), ("ui.fn.alias", jar), ("ui.fn.imported", jar)]
    # the key another project's call to it has
    assert {n.properties["linkage_key"] for n in nodes if n.label == "Method" and "lid" in str(n.key)} == {
        "extern://kotlin/app.Can.Lid#close", "extern://kotlin/app.Jar.Lid#close"}


def test_the_first_name_of_a_qualified_receiver_type_decides():
    entry = " {\n    class Entry {\n        fun close() {}\n    }\n}\n"
    _, edges = _resolve({
        "p/Map.kt": "package p\nclass Map" + entry, "p/Use.kt": "package p\nfun own(e: Map.Entry) { e.close() }\n",
        "x/Use.kt": "package x\nfun builtin(e: Map.Entry<String, Int>) { e.close() }\n",
        "s/Outer.kt": "package shadow.vendor\nclass Outer" + entry,
        "u/Use.kt": "package u\nfun full(e: vendor.Outer.Entry) { e.close() }\nfun own(e: shadow.vendor.Outer.Entry) { e.close() }\n",
        "o/shadow.kt": "package other\nclass shadow\n", "Outer.kt": "class Outer" + entry,  # neither is meant anywhere
        "v/Use.kt": "package v\nimport vendor.Outer\nfun imported(e: Outer.Entry) { e.close() }\n",
    })
    assert sorted((f.split("(")[0], t) for f, t in _edges(edges, "CALLS")) == [
        ("p.fn.own", "p.class.map.class.entry.method.close()"), ("u.fn.full", "extern://kotlin/vendor.Outer.Entry#close"),
        ("u.fn.own", "shadow.vendor.class.outer.class.entry.method.close()"),
        ("v.fn.imported", "extern://kotlin/vendor.Outer.Entry#close"),
        ("x.fn.builtin", "extern://kotlin/kotlin.collections.Map.Entry#close")]


def test_a_receivers_type_is_the_outer_type_not_a_type_argument():
    _, edges = _resolve({
        "model/Client.kt": "package model\nclass Client {\n    fun clear() {}\n    fun flush() {}\n    fun getValue() {}\n}\n",
        "app/Main.kt": (
            "package app\nimport model.Client\n"
            "class Box<T> {\n    fun clear() {}\n    class Lid {\n        fun clear() {}\n    }\n}\n"
            "class Holder(val xs: MutableList<Client>) {\n    fun field() { xs.clear() }\n}\n"
            "fun list(c: MutableList<Client>) { c.clear() }\nfun map(c: Map<String, Client>?) { c?.clear() }\n"
            "fun entry(c: Map.Entry<String, Client>) { c.getValue() }\nfun written(c: java.util.Vector<Client>) { c.clear() }\n"
            "fun callback(c: (Client) -> Unit) { c.clear() }\nfun later(c: (suspend (Client) -> Unit)?) { c?.clear() }\n"
            "fun screen(c: @Composable (Client) -> Unit) { c.clear() }\n"
            "fun wrapped(c: (MutableList<Map<Int, () -> Unit>>)?) { c?.clear() }\nfun inner(c: Box<() -> Unit>.Lid) { c.clear() }\n"
            "fun own(c: Box<Client>) { c.clear(); c.flush() }\nfun nested(c: Box.Lid) { c.clear() }\n"
            "fun plain(c: @Suppress(\"x\") Client?) { c?.clear() }\nfun annotated(c: @Tag(arrayOf(\"x\")) Client) { c.clear() }\n"
            "fun escaped(c: `Client`) { c.clear() }\nfun arrow(c: @Tag(\"->\") Client) { c.clear() }\nfun qualified(c: model.Client) { c.clear() }\n"
        ),
    })
    calls = sorted((f.split("(")[0].split(".")[-1], t) for f, t in _edges(edges, "CALLS"))
    x, client = "extern://kotlin/", "model.class.client.method.clear()"
    assert calls == sorted({
        "field": x + "kotlin.collections.MutableList#clear", "list": x + "kotlin.collections.MutableList#clear",
        "map": x + "kotlin.collections.Map#clear", "entry": x + "kotlin.collections.Map.Entry#getValue",
        "wrapped": x + "kotlin.collections.MutableList#clear", "inner": "app.class.box`1.class.lid.method.clear()",
        "written": x + "java.util.Vector#clear",  # none for a function type: it has no name
        "own": "app.class.box`1.method.clear()",  # and Box has no `flush`
        "nested": "app.class.box`1.class.lid.method.clear()", "plain": client, "annotated": client, "escaped": client, "arrow": client, "qualified": client,
    }.items())
    assert ("app.fn.list(mutablelist<client>)", "model.class.client") in _edges(edges, "DEPENDS_ON")


def test_base_ref_preserves_line_comment_boundary_from_parser():
    _, edges = _resolve({
        "Base.kt": "open class Base\nopen class Base<T>\n",
        "Child.kt": "class Child : Base<String // note\n>()\n",
    })
    assert list(_edges(edges, "EXTENDS")) == [("~.class.child", "~.class.base`1")]
