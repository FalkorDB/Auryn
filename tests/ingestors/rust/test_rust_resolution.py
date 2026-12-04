"""Unit tests for the project-wide Rust resolution pass (no FalkorDB): RawFile list -> graph
nodes/edges. Exercises the module tier (HAS_MODULE/HAS_SUBMODULE), crate-root items hanging off
their Crate (issue #5 -- the scope root is the crate, not the Project), impl-block method
attachment (inherent + `impl Trait for Type`, incl. no-self associated functions), IMPLEMENTS/
EXTENDS resolution to project types only, DEPENDS_ON type references, and CALLS resolution (self
method, receiver-typed param, `Type::new()` associated fn, and free function).

All the single-file fixtures below live at the repo root (no Cargo.toml / `src` layout), so every
item is rooted at the implicit repo-root crate. `tail()` normalizes that crate root to `~`, so the
assertions read the same as before the crate tier existed -- see test_rust_cargo.py for the
multi-crate collision/target coverage."""

from __future__ import annotations

from auryn.ingestors.rust.file_parser import parse_source
from auryn.ingestors.rust import resolution
from auryn.ingestors.rust.ids import crate_id, project_id

_PROJ = project_id("demo")
# The implicit repo-root crate every root-level `.rs` fixture maps to (cargo.KIND_LIB, name "crate").
_ROOT_CRATE = crate_id(_PROJ, "", "lib", "crate")


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = list(resolution.resolve(raw, _PROJ))
    nodes = [i for i in items if type(i).__name__ == "GraphNode"]
    edges = [i for i in items if type(i).__name__ == "GraphEdge"]
    return nodes, edges


def _edges(edges, rel):
    def tail(k):
        return k["id"].replace(_ROOT_CRATE + "/module/", "").replace(_ROOT_CRATE, "~")
    return {(tail(e.from_key), tail(e.to_key)): (e.properties or {}) for e in edges if e.rel_type == rel}


def _nodes(nodes, label):
    return {n.properties.get("name"): n for n in nodes if n.label == label}


def test_module_tier_materialized():
    _, edges = _resolve({
        "lib.rs": "pub mod geometry { pub mod shapes { pub struct C; } }",
    })
    assert ("~", "geometry") in _edges(edges, "HAS_MODULE")
    assert ("geometry", "geometry.shapes") in _edges(edges, "HAS_SUBMODULE")


def test_crate_root_items_hang_off_crate():
    # Crate-root items hang off their Crate (issue #5), which `tail` renders as `~` for the root crate.
    nodes, edges = _resolve({"lib.rs": "pub struct T; pub fn f() {} pub const K: u32 = 1;"})
    assert ("~", "~.struct.t") in _edges(edges, "HAS_TYPE")
    assert ("~", "~.fn.f()") in _edges(edges, "HAS_FUNCTION")
    assert ("~", "~.const.k") in _edges(edges, "HAS_CONST")


def test_implements_and_extends_project_types_only():
    _, edges = _resolve({
        "m.rs": (
            "mod m {"
            " pub trait Named {}"
            " pub trait Shape: Named { fn area(&self) -> f64; }"
            " pub struct Circle;"
            " impl Named for Circle {}"
            " impl Shape for Circle { fn area(&self) -> f64 { 0.0 } }"
            " pub struct Orphan;"
            " impl std::fmt::Debug for Orphan {}"  # external trait -> no IMPLEMENTS edge
            " }"
        ),
    })
    impl = _edges(edges, "IMPLEMENTS")
    ext = _edges(edges, "EXTENDS")
    assert ("m.struct.circle", "m.trait.named") in impl
    assert ("m.struct.circle", "m.trait.shape") in impl
    assert ("m.trait.shape", "m.trait.named") in ext  # supertrait bound -> EXTENDS
    # `impl Debug for Orphan` names no project trait -> no IMPLEMENTS edge from Orphan.
    assert not any("orphan" in f for f, _ in impl)


def test_associated_fn_and_methods_attached_to_type():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct Store { pub items: u32 }"
            " impl Store {"
            "   pub fn new() -> Store { Store { items: 0 } }"  # associated fn (no self)
            "   pub fn size(&self) -> u32 { self.items }"       # method
            " }"
        ),
    })
    has_method = _edges(edges, "HAS_METHOD")
    assert ("~.struct.store", "~.struct.store.method.new()") in has_method
    assert ("~.struct.store", "~.struct.store.method.size()") in has_method
    methods = _nodes(nodes, "Method")
    assert methods["new"].properties["is_associated"] is True
    assert methods["size"].properties["is_associated"] is False


def test_depends_on_param_return_and_field_types():
    _, edges = _resolve({
        "lib.rs": (
            "pub struct Store;"
            " pub struct Holder { store: Store }"
            " pub fn make(x: &Store) -> Store { x }"
        ),
    })
    dep = _edges(edges, "DEPENDS_ON")
    # field type reference
    assert ("~.struct.holder.field.store", "~.struct.store") in dep
    # param + return type references from the free function
    assert ("~.fn.make(&store)", "~.struct.store") in dep


def test_calls_self_receiver_typed_path_and_free():
    _, edges = _resolve({
        "lib.rs": (
            "pub struct Store;"
            " impl Store {"
            "   pub fn new() -> Store { Store }"
            "   pub fn put(&mut self, v: u32) {}"
            "   pub fn save(&mut self, other: &mut Store) {"
            "     other.put(seed());"   # receiver-typed: other: &mut Store -> Store::put
            "     self.put(1);"          # self.m() -> Store::put (same target, deduped)
            "   }"
            " }"
            " pub fn seed() -> u32 { 0 }"
            " pub fn build() -> Store {"
            "   let s = Store::new();"   # Type::new() -> Store::new (associated)
            "   seed();"                  # free call -> seed
            "   s"
            " }"
        ),
    })
    calls = _edges(edges, "CALLS")
    # receiver-typed / self -> Store::put
    assert ("~.struct.store.method.save(&mut store)", "~.struct.store.method.put(u32)") in calls
    # free call inside save -> seed
    assert ("~.struct.store.method.save(&mut store)", "~.fn.seed()") in calls
    # path associated fn -> Store::new
    assert ("~.fn.build()", "~.struct.store.method.new()") in calls
    # free call -> seed
    assert ("~.fn.build()", "~.fn.seed()") in calls
    assert all(p.get("resolution") == "name" for p in calls.values())


def test_stdlib_call_surfaces_as_placeholder():
    # ADR 0004: an unresolved-but-nameable call is a first-class placeholder Function reached by an
    # ordinary CALLS edge, not a dropped edge. A `std::`/`core::`/`alloc::` path -> origin "stdlib".
    nodes, edges = _resolve({
        "lib.rs": "pub fn f() { let mut a = 1; let mut b = 2; std::mem::swap(&mut a, &mut b); }",
    })
    swap = _nodes(nodes, "Function")["swap"]
    assert swap.key["id"] == "extern://rust/std::mem::swap"
    assert swap.properties["resolved"] is False
    assert swap.properties["origin"] == "stdlib"
    assert swap.properties["qualified_name"] == "std::mem::swap"
    assert swap.properties["linkage_key"] == "extern://rust/std::mem::swap"
    assert _edges(edges, "CALLS")[("~.fn.f()", "extern://rust/std::mem::swap")]["resolution"] == "external"


def test_other_crate_path_call_is_external_placeholder():
    nodes, edges = _resolve({
        "lib.rs": "pub fn g() { othercrate::helper::compute(); }",
    })
    compute = _nodes(nodes, "Function")["compute"]
    assert compute.key["id"] == "extern://rust/othercrate::helper::compute"
    assert compute.properties["origin"] == "external"
    assert ("~.fn.g()", "extern://rust/othercrate::helper::compute") in _edges(edges, "CALLS")


def test_method_call_on_external_type_is_method_placeholder():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct Wrapper { s: String }"
            " impl Wrapper { pub fn describe(&self) -> String { self.s.clone() } }"
        ),
    })
    clone = _nodes(nodes, "Method")["clone"]
    assert clone.key["id"] == "extern://rust/String::clone"
    assert clone.properties["resolved"] is False and clone.properties["origin"] == "external"
    edge = _edges(edges, "CALLS")[("~.struct.wrapper.method.describe()", "extern://rust/String::clone")]
    assert edge["resolution"] == "external" and edge["receiver_type"] == "String"


def test_intra_project_dangling_calls_are_dropped_not_placeheld():
    # A miss inside a project module/type/`crate::` path is intra-project dangling, not external:
    # left dropped (no placeholder) so a resync doesn't leave a stale node.
    nodes, edges = _resolve({
        "lib.rs": (
            "pub mod m { pub fn real() {} }"
            " pub struct T;"
            " impl T { pub fn a(&self) { self.missing(); } }"  # missing self-method -> dropped
            " pub fn caller() { m::gone(); crate::also_gone(); }"  # project module / crate-relative
        ),
    })
    ext = [n for n in nodes if n.properties.get("resolved") is False]
    assert ext == []  # nothing nameable-external here
    calls = _edges(edges, "CALLS")
    assert not any(t.startswith("extern://") for _, t in calls)


def test_real_pub_callables_carry_cross_repo_linkage_key():
    nodes, _ = _resolve({
        "lib.rs": (
            "pub fn compute() {}"                                 # crate-root free fn
            " mod util { pub fn helper() {} fn hidden() {} }"     # nested module (hidden = not pub)
            " pub struct S; impl S { pub fn make() -> S { S } }"  # method
        ),
    })
    fns = _nodes(nodes, "Function")
    assert fns["compute"].properties["linkage_key"] == "extern://rust/demo::compute"
    assert fns["helper"].properties["linkage_key"] == "extern://rust/demo::util::helper"
    assert "linkage_key" not in fns["hidden"].properties  # non-pub -> not externally visible
    assert _nodes(nodes, "Method")["make"].properties["linkage_key"] == "extern://rust/S::make"


def test_doc_property_reaches_nodes():
    # The shared `doc` (leading comment) reaches the properties of every callable and named-type
    # node, alongside `source` (docs/graph-model.md).
    nodes, _ = _resolve({
        "lib.rs": (
            "/// Store persists widgets.\n"
            "pub struct Store { items: u32 }\n"
            "/// Status of a thing.\n"
            "pub enum Status { A }\n"
            "/// A drawable shape.\n"
            "pub trait Shape { fn area(&self) -> f64; }\n"
            "/// New builds a Store.\n"
            "pub fn new_store() -> u32 { 0 }\n"
            "impl Store {\n"
            "    /// Put stores a value.\n"
            "    pub fn put(&mut self, v: u32) {}\n"
            "}\n"
        ),
    })
    assert _nodes(nodes, "Struct")["Store"].properties["doc"] == "Store persists widgets."
    assert _nodes(nodes, "Enum")["Status"].properties["doc"] == "Status of a thing."
    assert _nodes(nodes, "Interface")["Shape"].properties["doc"] == "A drawable shape."
    assert _nodes(nodes, "Function")["new_store"].properties["doc"] == "New builds a Store."
    assert _nodes(nodes, "Method")["put"].properties["doc"] == "Put stores a value."


def test_ambiguous_type_resolves_deterministically_or_not_at_all():
    _, edges = _resolve({
        "a.rs": "mod a { pub struct Store; }",
        "b.rs": "mod b { pub struct Store; }",
        "c.rs": "mod c { pub fn make() -> Store { Store } }",
    })
    dep = _edges(edges, "DEPENDS_ON")
    targets = {t for (f, t) in dep if "make" in f}
    # `Store` names two project types from unrelated modules -> a single deterministic pick, never both.
    assert targets <= {"a.struct.store", "b.struct.store"} and len(targets) <= 1


def test_unresolved_calls_flagged_on_the_function_node():
    # a resolvable intra-crate call -> 0; a generic-receiver method (type un-nameable) + a macro-internal
    # call -> counted, so the node flags that its callees may be incomplete (#792)
    nodes, _ = _resolve({
        "lib.rs": (
            "pub fn helper() -> u32 { 1 }\n"
            "pub fn clean() -> u32 { helper() }\n"
            'pub fn messy<T>(x: T) { x.mystery_method(); println!("{}", format_val()); }\n'
        )
    })
    fns = _nodes(nodes, "Function")
    assert fns["clean"].properties["unresolved_calls"] == 0
    # x.mystery_method() (generic receiver, un-nameable) + format_val() inside println! -> >= 2
    assert fns["messy"].properties["unresolved_calls"] >= 2


def test_generic_qualified_path_call_counts_as_unresolved():
    # `T::default()` is keyed by the type variable T, not a concrete impl -> incomplete (#792 finding)
    nodes, _ = _resolve({"lib.rs": "pub fn make<T: Default>() -> T { T::default() }\n"})
    assert _nodes(nodes, "Function")["make"].properties["unresolved_calls"] >= 1


def test_reference_lifetime_receiver_still_flags_generic_dispatch():
    # receiver `&'a T` must normalize to `T` (lifetime stripped) so the generic dispatch is still counted
    nodes, _ = _resolve({"lib.rs": "pub fn f<'a, T>(x: &'a T) { x.run(); }\n"})
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] >= 1


def test_impl_block_generic_receiver_is_flagged():
    # `T` is declared on the impl block, not the method -- dispatch on `x: T` is still unresolved (#792)
    nodes, _ = _resolve({"lib.rs": (
        "pub struct Holder<T> { v: T }\n"
        "impl<T> Holder<T> { pub fn f(&self, x: T) { x.run(); } }\n"
    )})
    assert _nodes(nodes, "Method")["f"].properties["unresolved_calls"] >= 1


def test_ambiguous_unknown_receiver_gets_no_edge_and_counts():
    # two project methods named `run` with the SAME arity, receiver type unknown -> arity can't
    # disambiguate, so NO edge is emitted (a pick would poison who_calls both ways, #872) and the
    # site counts as unresolved (#792).
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A; pub struct B;\n"
        "impl A { pub fn run(&self) {} }\n"
        "impl B { pub fn run(&self) {} }\n"
        "pub fn f() { let x = make(); x.run(); }\n"
    )})
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] >= 1
    calls = _edges(edges, "CALLS")
    assert ("~.fn.f()", "~.struct.a.method.run()") not in calls
    assert ("~.fn.f()", "~.struct.b.method.run()") not in calls


def test_unknown_receiver_disambiguated_by_arity():
    # #872: `A::check(&self)` takes 0 args, `B::check(&self, name: &str)` takes 1. A zero-arg call on
    # an unknown receiver can only target A::check -- it must NOT edge to B::check (whose who_calls
    # would otherwise report callers that never call it), and vice versa for the one-arg call.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A; pub struct B;\n"
        "impl A { pub const fn check(&self) -> bool { true } }\n"
        "impl B { pub fn check(&self, name: &str) -> bool { name.is_empty() } }\n"
        # make/build are project fns so they resolve; a let-binding is still an UNKNOWN receiver
        # (the fast pass types only fields and params), which is the path under test.
        "pub fn make() -> A { A }\n"
        "pub fn build() -> B { B }\n"
        "pub fn f() { let a = make(); if a.check() {} }\n"
        "pub fn g() { let b = build(); if b.check(\"x\") {} }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert ("~.fn.f()", "~.struct.a.method.check()") in calls
    assert ("~.fn.f()", "~.struct.b.method.check(&str)") not in calls
    assert ("~.fn.g()", "~.struct.b.method.check(&str)") in calls
    assert ("~.fn.g()", "~.struct.a.method.check()") not in calls
    # arity made each pick unique -> neither site is flagged unresolved
    fns = _nodes(nodes, "Function")
    assert fns["f"].properties["unresolved_calls"] == 0
    assert fns["g"].properties["unresolved_calls"] == 0


def test_unknown_receiver_skips_associated_fns():
    # #884 review: `x.check()` is method syntax -- it can never target the no-self associated
    # `A::check()`, so the one receiver-bearing candidate is unique, not ambiguous.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A; pub struct B;\n"
        "impl A { pub fn check() -> bool { true } }\n"
        "impl B { pub fn check(&self) -> bool { true } }\n"
        "pub fn build() -> B { B }\n"
        "pub fn f() { let x = build(); x.check(); }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert ("~.fn.f()", "~.struct.b.method.check()") in calls
    assert ("~.fn.f()", "~.struct.a.method.check()") not in calls
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] == 0


def test_explicitly_typed_receiver_is_not_a_parameter():
    # #884 review: `fn check(self: Self)` parses the receiver as a `parameter`; it must count as
    # the receiver (arity 0), not as a one-arg method that a zero-arg call can't match.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A;\n"
        "impl A { pub fn check(self: Self) -> bool { true } }\n"
        "pub fn make() -> A { A }\n"
        "pub fn f() { let x = make(); x.check(); }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert ("~.fn.f()", "~.struct.a.method.check()") in calls
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] == 0
    assert _nodes(nodes, "Method")["check"].properties["is_associated"] is False


def test_cfg_duplicate_impls_are_one_target_not_ambiguity():
    # #884 review: two cfg-gated impls of the SAME method append its id twice to the index --
    # that's one target (the graph dedups to one node), so the call must still get its edge.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A;\n"
        "impl A { pub fn run(&self) {} }\n"
        "impl A { pub fn run(&self) {} }\n"
        "pub fn make() -> A { A }\n"
        "pub fn f() { let x = make(); x.run(); }\n"
    )})
    assert ("~.fn.f()", "~.struct.a.method.run()") in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] == 0


def test_cfg_shared_id_takes_self_follows_the_node_winner():
    # #884 review: cfg-exclusive `fn check()` (associated) and `fn check(&self)` share ONE method id
    # (same name, both zero params). The eligibility judgment must follow the FIRST definition --
    # the same winner the node dedup keeps and the incremental seed reads back -- so full and
    # incremental agree. First-wins here = associated -> method syntax gets no edge, site flagged.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A;\n"
        "impl A { pub fn check() -> bool { true } }\n"
        "impl A { pub fn check(&self) -> bool { true } }\n"
        "pub fn make() -> A { A }\n"
        "pub fn f() { let x = make(); x.check(); }\n"
    )})
    assert ("~.fn.f()", "~.struct.a.method.check()") not in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] >= 1
    # the one node that exists carries the winner's props -- what the incremental seed would read
    assert _nodes(nodes, "Method")["check"].properties["is_associated"] is True


def test_unknown_receiver_arity_mismatch_drops_the_call():
    # every same-named project method has the wrong parameter count -> no edge (the target is some
    # external type's method), and the site counts as unresolved.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct A;\n"
        "impl A { pub fn check(&self, name: &str) -> bool { name.is_empty() } }\n"
        "pub fn f() { let x = make(); x.check(); }\n"
    )})
    assert not any(to.endswith("method.check(&str)") for _frm, to in _edges(edges, "CALLS"))
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] >= 1


def test_dyn_trait_dispatch_resolving_to_project_trait_counts():
    # `&dyn Run` resolves to the project trait's `run` decl, but the concrete impl is unknown -> count it
    nodes, _ = _resolve({"lib.rs": (
        "pub trait Run { fn run(&self); }\n"
        "pub fn f(x: &dyn Run) { x.run(); }\n"
    )})
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] >= 1


def test_trait_default_method_self_dispatch_counts():
    # in a trait DEFAULT method, `self.step()` binds to the trait decl -- the concrete impl is unknown
    nodes, _ = _resolve({"lib.rs": "pub trait Stepper { fn run(&self) { self.step(); } fn step(&self); }\n"})
    assert _nodes(nodes, "Method")["run"].properties["unresolved_calls"] >= 1


def test_incremental_seed_carries_owner_generics():
    # findings #792: an emit impl on a generic owner from the SEED must flag dynamic dispatch exactly as a
    # full ingest would. Without type_parameters on the seeded stub, `self.v.run()` (v: T) would count 0.
    from auryn.ingestors.rust.raw_model import RawField
    holder_id = _ROOT_CRATE + "/type/Struct/Holder"
    idx = resolution.RustGraphIndex()
    idx.types.append(resolution.make_type_stub(
        holder_id, "Struct", "Holder", [RawField(name="v", type="T")], type_parameters=["T"]))
    emit = [parse_source(b"impl Holder { pub fn f(&self) { self.v.run(); } }", "impl.rs")]
    items = resolution.resolve_incremental(emit, _PROJ, idx)
    methods = {n.properties.get("name"): n for n in items
               if type(n).__name__ == "GraphNode" and n.label == "Method"}
    assert methods["f"].properties["unresolved_calls"] >= 1


# -- impl-for-foreign-type methods (#861) ----------------------------------------------------

_FOREIGN_IMPL = {
    "runtime.rs": (
        "use orx_tree::DynNode;\n"
        "pub trait GetVariables { fn get_variables(&self) -> u32; }\n"
        "impl<T> GetVariables for orx_tree::DynNode<'_, T> {\n"
        "    fn get_variables(&self) -> u32 { 42 }\n"
        "}\n"
    ),
}
_STUB = "~.externtype.orx_tree.dynnode"
_STUB_METHOD = _STUB + ".method.get_variables()#getvariables"


def test_foreign_impl_methods_get_nodes_under_a_stub():
    # The issue's shape: `impl LocalTrait for other_crate::Type` -- the methods are real local
    # definitions and must land as Method nodes (searchable source, line spans, DEFINES provenance),
    # owned by a per-crate foreign-type stub marked resolved=false.
    nodes, edges = _resolve(_FOREIGN_IMPL)
    stub = next(n for n in nodes if n.label == "Struct" and n.key["id"].endswith(".externtype.orx_tree.dynnode"))
    assert stub.properties["name"] == "DynNode"
    assert stub.properties["qualified_name"] == "orx_tree::DynNode"
    assert stub.properties["resolved"] is False
    assert stub.properties["origin"] == "external"
    assert (_STUB, _STUB_METHOD) in _edges(edges, "HAS_METHOD")
    method = next(n for n in nodes if n.label == "Method" and n.key["id"].endswith("#getvariables"))
    assert method.properties["line_start"] == 4 and "42" in method.properties["source"]
    defines = _edges(edges, "DEFINES")
    assert any(dst == _STUB for (_src, dst) in defines)          # File -DEFINES-> stub (GC handle)
    assert any(dst == _STUB_METHOD for (_src, dst) in defines)   # File -DEFINES-> method
    # the stub IMPLEMENTS the local trait, like any project type would
    assert (_STUB, "~.trait.getvariables") in _edges(edges, "IMPLEMENTS")


def test_foreign_impl_qualified_by_use_declaration():
    # Unqualified `impl Tr for DynNode` + `use orx_tree::DynNode` -> same stub key as the written path.
    nodes, _ = _resolve({"a.rs": (
        "use orx_tree::DynNode;\n"
        "pub trait Tr { fn go(&self); }\n"
        "impl Tr for DynNode { fn go(&self) {} }\n"
    )})
    assert any(n.key["id"].endswith(".externtype.orx_tree.dynnode") for n in nodes if n.label == "Struct")


def test_foreign_impl_qualified_by_use_alias():
    # `use x::Real as Z; impl Tr for Z` keys the stub by the real path, not the alias.
    nodes, _ = _resolve({"a.rs": (
        "use orx_tree::Real as Z;\n"
        "pub trait Tr { fn go(&self); }\n"
        "impl Tr for Z { fn go(&self) {} }\n"
    )})
    assert any(n.key["id"].endswith(".externtype.orx_tree.real") for n in nodes if n.label == "Struct")


def test_foreign_impl_bare_name_and_stdlib_origin():
    nodes, _ = _resolve({"a.rs": (
        "pub trait Tr { fn go(&self); }\n"
        "impl Tr for GlobImported { fn go(&self) {} }\n"      # no use -> bare-name key, external
        "impl Tr for std::vec::Vec<u8> { fn go(&self) {} }\n"  # std path -> origin stdlib
    )})
    stubs = {n.key["id"].split(".externtype.")[-1]: n.properties
             for n in nodes if n.label == "Struct" and ".externtype." in n.key["id"]}
    assert stubs["globimported"]["origin"] == "external"
    assert stubs["std.vec.vec"]["origin"] == "stdlib"


def test_blanket_and_project_dangling_impls_still_get_nothing():
    nodes, edges = _resolve({"a.rs": (
        "pub trait Tr { fn go(&self); }\n"
        "impl<T> Tr for T { fn go(&self) {} }\n"            # blanket: target is a type variable
        "impl Tr for crate::gone::Thing { fn go(&self) {} }\n"  # project-rooted dangling ref
    )})
    assert not any(".externtype." in n.key["id"] for n in nodes if n.label == "Struct")
    # only the trait's own declared method exists
    assert sum(1 for n in nodes if n.label == "Method") == 1


def test_receiver_typed_call_resolves_to_foreign_impl_method():
    files = dict(_FOREIGN_IMPL)
    files["caller.rs"] = (
        "use orx_tree::DynNode;\n"
        "pub fn consume(node: DynNode<'_, u32>) -> u32 { node.get_variables() }\n"
    )
    nodes, edges = _resolve(files)
    calls = _edges(edges, "CALLS")
    assert calls[("~.fn.consume(dynnode<'_, u32>)", _STUB_METHOD)]["receiver_type"] == "DynNode"
    # and no extern placeholder stands in for a call we resolved locally
    assert not any(n.key["id"] == "extern://rust/DynNode::get_variables" for n in nodes)


def test_unknown_receiver_still_prefers_the_trait_declaration():
    # Pre-stub behavior must survive (#861 must not regress recall): with no receiver type, the
    # trait's own declaration keeps winning; the deep pass re-points it at the concrete impl.
    files = dict(_FOREIGN_IMPL)
    files["caller.rs"] = "pub fn consume() -> u32 { let n = make(); n.get_variables() }\n"
    _, edges = _resolve(files)
    targets = [dst for (_src, dst) in _edges(edges, "CALLS") if dst.endswith("get_variables()")]
    assert targets == ["~.trait.getvariables.method.get_variables()"]


def test_path_call_resolves_to_foreign_assoc_fn():
    nodes, edges = _resolve({"a.rs": (
        "pub trait Maker { fn make() -> u32; }\n"
        "impl Maker for orx_tree::DynNode<'_> { fn make() -> u32 { 3 } }\n"
        "pub fn go() -> u32 { DynNode::make() }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert ("~.fn.go()", "~.externtype.orx_tree.dynnode.method.make()#maker") in calls


def test_callable_locations_include_foreign_impl_methods():
    # The deep (SCIP) pass joins by these ids -- they must be byte-identical to resolve()'s.
    raw = [parse_source(src.encode(), path) for path, src in _FOREIGN_IMPL.items()]
    locs = resolution.callable_locations(raw, _PROJ)
    foreign = [loc for loc in locs if ".externtype." in loc.id]
    assert len(foreign) == 1 and foreign[0].name == "get_variables"
    nodes, _ = _resolve(_FOREIGN_IMPL)
    emitted = {n.key["id"] for n in nodes if n.label == "Method"}
    assert foreign[0].id in emitted


# -- #886 Copilot review fixes --------------------------------------------------------------

def test_explicit_foreign_impl_not_captured_by_same_named_project_type():
    # Copilot #886.1: a project type named DynNode must NOT capture the methods of
    # `impl Tr for orx_tree::DynNode` -- the qualification proves it's the foreign one.
    nodes, edges = _resolve({"a.rs": (
        "pub struct DynNode;\n"                                  # project type, same simple name
        "pub trait Tr { fn go(&self); }\n"
        "impl Tr for orx_tree::DynNode<'_> { fn go(&self) {} }\n"  # foreign target
    )})
    hm = _edges(edges, "HAS_METHOD")
    # the project DynNode keeps NO method; the method lands on the foreign stub
    assert not any(src == "~.struct.dynnode" for (src, _dst) in hm)
    assert ("~.externtype.orx_tree.dynnode", "~.externtype.orx_tree.dynnode.method.go()#tr") in hm


def test_bare_impl_on_project_type_still_wins_the_project_node():
    # The converse: a BARE `impl Tr for Local` (no path, no use) must still bind to the project type.
    _, edges = _resolve({"a.rs": (
        "pub struct Local;\n"
        "pub trait Tr { fn go(&self); }\n"
        "impl Tr for Local { fn go(&self) {} }\n"
    )})
    hm = _edges(edges, "HAS_METHOD")
    assert ("~.struct.local", "~.struct.local.method.go()#tr") in hm
    assert not any(".externtype." in dst for (_s, dst) in hm)


def test_module_local_use_qualifies_foreign_impl():
    # Copilot #886.2: a `use` INSIDE an inline module must qualify an impl in that module -- the
    # file-root use environment doesn't apply. Keyed by the module-local path, not the bare alias.
    nodes, _ = _resolve({"a.rs": (
        "pub mod inner {\n"
        "    use orx_tree::Real as Alias;\n"
        "    pub trait Tr { fn go(&self); }\n"
        "    impl Tr for Alias { fn go(&self) {} }\n"
        "}\n"
    )})
    stub_ids = [n.key["id"] for n in nodes if n.label == "Struct" and ".externtype." in n.key["id"]]
    assert any(sid.endswith(".externtype.orx_tree.real") for sid in stub_ids)
    assert not any(sid.endswith(".externtype.alias") for sid in stub_ids)


def test_same_leaf_foreign_types_disambiguated_by_qualified_receiver():
    # Copilot #886.3: two foreign types sharing a leaf ("Thing") must not collapse -- a fully
    # qualified receiver resolves to the right one's method instead of falling to a placeholder.
    nodes, edges = _resolve({"a.rs": (
        "pub trait Tr { fn go(&self) -> i32; }\n"
        "impl Tr for foo::Thing { fn go(&self) -> i32 { 1 } }\n"
        "impl Tr for bar::Thing { fn go(&self) -> i32 { 2 } }\n"
        "pub fn call_foo(x: foo::Thing) -> i32 { x.go() }\n"
        "pub fn call_bar(x: bar::Thing) -> i32 { x.go() }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert ("~.fn.call_foo(foo::thing)", "~.externtype.foo.thing.method.go()#tr") in calls
    assert ("~.fn.call_bar(bar::thing)", "~.externtype.bar.thing.method.go()#tr") in calls
    # neither call fell through to an extern placeholder
    assert not any(n.key["id"].startswith("extern://rust/Thing") for n in nodes)


def test_same_leaf_foreign_types_disambiguated_by_qualified_path_call():
    nodes, edges = _resolve({"a.rs": (
        "pub trait Maker { fn make() -> i32; }\n"
        "impl Maker for foo::Thing { fn make() -> i32 { 1 } }\n"
        "impl Maker for bar::Thing { fn make() -> i32 { 2 } }\n"
        "pub fn go() -> i32 { foo::Thing::make() }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert ("~.fn.go()", "~.externtype.foo.thing.method.make()#maker") in calls
    assert not any(dst == "~.externtype.bar.thing.method.make()#maker" for (_s, dst) in calls)


def test_bare_receiver_ambiguous_same_leaf_foreign_drops_to_placeholder():
    # With two same-leaf foreign stubs and a BARE receiver, the leaf match is ambiguous -> no
    # local edge (the module contract's "ambiguous -> no edge"); an extern placeholder stands in.
    nodes, edges = _resolve({"a.rs": (
        "pub trait Tr { fn go(&self) -> i32; }\n"
        "impl Tr for foo::Thing { fn go(&self) -> i32 { 1 } }\n"
        "impl Tr for bar::Thing { fn go(&self) -> i32 { 2 } }\n"
        "pub fn amb(x: Thing) -> i32 { x.go() }\n"   # bare `Thing` -- can't tell foo from bar
    )})
    calls = _edges(edges, "CALLS")
    assert not any(src == "~.fn.amb(thing)" and ".externtype." in dst for (src, dst) in calls)


# -- file-module scoping (#860) -------------------------------------------------------------

def test_file_modules_scope_same_named_functions_separately():
    # #860: sibling file modules under src/ defining same-named functions must get distinct
    # module-scoped ids instead of collapsing onto one crate-root node.
    files = {
        "graph/src/lib.rs": "pub mod runtime;\n",
        "graph/src/runtime/mod.rs": "pub mod functions;\n",
        "graph/src/runtime/functions/mod.rs": (
            "pub mod aggregation;\n"
            "pub mod algo_procedures;\n"
            "pub fn register_all(f: &mut Functions) {\n"
            "    aggregation::register(f);\n"
            "    algo_procedures::register(f);\n"
            "}\n"
        ),
        "graph/src/runtime/functions/aggregation.rs": "pub fn register(f: &mut Functions) { let _ = 1; }\n",
        "graph/src/runtime/functions/algo_procedures.rs": "pub fn register(f: &mut Functions) { let _ = 2; }\n",
    }
    nodes, edges = _resolve(files)
    crate = crate_id(_PROJ, "graph", "lib", "graph")
    agg_id = f"{crate}/module/runtime.functions.aggregation.fn.register(&mut functions)"
    algo_id = f"{crate}/module/runtime.functions.algo_procedures.fn.register(&mut functions)"
    reg_all_id = f"{crate}/module/runtime.functions.fn.register_all(&mut functions)"

    fn_nodes = {n.key["id"]: n for n in nodes if n.label == "Function"}
    assert agg_id in fn_nodes and algo_id in fn_nodes
    assert "let _ = 1" in fn_nodes[agg_id].properties["source"]
    assert "let _ = 2" in fn_nodes[algo_id].properties["source"]
    assert fn_nodes[agg_id].properties["linkage_key"] == "extern://rust/graph::runtime::functions::aggregation::register"

    # Each register node is DEFINED by only its own file, not both.
    defines = [(e.from_key["id"], e.to_key["id"]) for e in edges if e.rel_type == "DEFINES" and e.to_label == "Function"]
    assert sum(1 for _, dst in defines if dst == agg_id) == 1
    assert sum(1 for _, dst in defines if dst == algo_id) == 1

    # Module-qualified calls target each sibling separately.
    calls = {(e.from_key["id"], e.to_key["id"]) for e in edges if e.rel_type == "CALLS"}
    assert (reg_all_id, agg_id) in calls
    assert (reg_all_id, algo_id) in calls

    # callable_locations (SCIP join) computes the identical ids.
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    loc_ids = {loc.id for loc in resolution.callable_locations(raw, _PROJ)}
    assert {agg_id, algo_id, reg_all_id} <= loc_ids


def test_file_modules_scope_same_named_types_and_impls_separately():
    # Same-named structs + inherent impls in sibling file modules stay distinct and each impl
    # attaches its method to its own module's struct.
    files = {
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub struct Cfg; impl Cfg { pub fn load(&self) -> i32 { 1 } }\n",
        "src/b.rs": "pub struct Cfg; impl Cfg { pub fn load(&self) -> i32 { 2 } }\n",
    }
    nodes, edges = _resolve(files)
    structs = {n.key["id"] for n in nodes if n.label == "Struct" and n.properties["name"] == "Cfg"}
    assert structs == {
        f"{_ROOT_CRATE}/module/a.struct.cfg",
        f"{_ROOT_CRATE}/module/b.struct.cfg",
    }
    methods = {n.key["id"]: n for n in nodes if n.label == "Method" and n.properties["name"] == "load"}
    assert set(methods) == {
        f"{_ROOT_CRATE}/module/a.struct.cfg.method.load()",
        f"{_ROOT_CRATE}/module/b.struct.cfg.method.load()",
    }
    assert "1" in methods[f"{_ROOT_CRATE}/module/a.struct.cfg.method.load()"].properties["source"]
    assert "2" in methods[f"{_ROOT_CRATE}/module/b.struct.cfg.method.load()"].properties["source"]


def test_inline_module_inside_file_module_nests_under_file_module():
    # `mod tests {}` inside `src/a.rs` and `src/b.rs` nest as `a.tests` and `b.tests`.
    files = {
        "src/a.rs": "mod tests { fn check() {} }\n",
        "src/b.rs": "mod tests { fn check() {} }\n",
    }
    nodes, edges = _resolve(files)
    fn_ids = {n.key["id"] for n in nodes if n.label == "Function" and n.properties["name"] == "check"}
    assert fn_ids == {
        f"{_ROOT_CRATE}/module/a.tests.fn.check()",
        f"{_ROOT_CRATE}/module/b.tests.fn.check()",
    }
    submods = _edges(edges, "HAS_SUBMODULE")
    assert ("a", "a.tests") in submods and ("b", "b.tests") in submods
