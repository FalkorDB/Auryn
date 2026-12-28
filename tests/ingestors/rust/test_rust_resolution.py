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

import pytest

from auryn.ingestors.rust.file_parser import parse_source
from auryn.ingestors.rust import resolution
from auryn.ingestors.rust.ids import IMPL_SPECIALIZATION_MARKER, crate_id, project_id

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


def test_field_receiver_and_same_named_parameter_keep_distinct_targets():
    source = """
        struct FieldRequest;
        impl FieldRequest {
            fn measure(&self) -> u8 { 1 }
        }
        struct InputRequest;
        impl InputRequest {
            fn measure(&self) -> u8 { 2 }
        }
        struct Host {
            request: FieldRequest,
        }
        impl Host {
            fn run(&self, request: &InputRequest) -> u8 {
                let field = self.request.measure();
                let parameter = request.measure();
                field * 10 + parameter
            }
        }
        #[test]
        fn run_targets() {
            assert_eq!(Host { request: FieldRequest }.run(&InputRequest), 12);
        }
    """
    _, edges = _resolve({"lib.rs": source})
    calls = _edges(edges, "CALLS")
    caller = "~.struct.host.method.run(&inputrequest)"
    lines = {text.strip(): line for line, text in enumerate(source.splitlines(), 1)}

    assert {to: props["lines"] for (fr, to), props in calls.items() if fr == caller} == {
        "~.struct.fieldrequest.method.measure()": [lines["let field = self.request.measure();"]],
        "~.struct.inputrequest.method.measure()": [lines["let parameter = request.measure();"]],
    }


def test_bare_call_to_parameter_does_not_resolve_to_shadowed_function():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() {}
            pub fn dispatch(callback: impl Fn()) { callback(); }
            pub fn dispatch_pointer(callback: fn()) { callback(); }
            pub fn dispatch_raw(r#callback: fn()) { callback(); }
            pub fn dispatch_global(callback: fn()) { crate::callback(); }
        """,
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    for name in ("dispatch", "dispatch_pointer", "dispatch_raw"):
        caller = functions[name]
        caller_id = caller.key["id"].replace(_ROOT_CRATE, "~")
        assert (caller_id, "~.fn.callback()") not in calls
        assert caller.properties["unresolved_calls"] == 1
    assert ("~.fn.dispatch_global(fn())", "~.fn.callback()") in calls


def test_destructured_parameters_bind_values_without_binding_field_labels():
    nodes, edges = _resolve({
        "lib.rs": """
            struct Callbacks { callback: fn(), shorthand: fn() }
            pub fn callback() {}
            pub fn alias() {}
            pub fn shorthand() {}
            pub fn from_tuple((mut callback,): (fn(),)) { callback(); }
            fn from_struct(Callbacks { callback: alias, shorthand }: Callbacks) {
                callback();
                alias();
                shorthand();
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    tuple_caller = functions["from_tuple"].key["id"].replace(_ROOT_CRATE, "~")
    assert (tuple_caller, "~.fn.callback()") not in calls
    assert functions["from_tuple"].properties["unresolved_calls"] == 1
    assert ("~.fn.from_struct(callbacks)", "~.fn.callback()") in calls
    assert ("~.fn.from_struct(callbacks)", "~.fn.alias()") not in calls
    assert ("~.fn.from_struct(callbacks)", "~.fn.shorthand()") not in calls
    assert functions["from_struct"].properties["unresolved_calls"] == 2


def test_closure_parameter_shadowing_applies_only_inside_its_body():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() {}
            pub fn closure_only() {
                let _closure = |(callback,): (fn(),)| callback();
            }
            pub fn inferred_parameters() {
                let _closure: fn(fn()) = |callback| callback();
            }
            pub fn before_and_after_closure() {
                callback();
                let _closure = |callback: fn()| {
                    let _nested = || callback();
                };
                callback();
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    assert ("~.fn.closure_only()", "~.fn.callback()") not in calls
    assert functions["closure_only"].properties["unresolved_calls"] == 1
    assert ("~.fn.inferred_parameters()", "~.fn.callback()") not in calls
    assert functions["inferred_parameters"].properties["unresolved_calls"] == 1
    assert ("~.fn.before_and_after_closure()", "~.fn.callback()") in calls
    assert functions["before_and_after_closure"].properties["unresolved_calls"] == 1


def test_nested_function_calls_are_not_attributed_to_enclosing_function():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> bool { true }
            fn helper() -> bool { true }
            pub fn outer(handler: fn() -> bool) {
                fn dispatch(callback: fn() -> bool) {
                    callback();
                    assert!(callback());
                }
                fn uncalled() { crate::callback(); }
                handler();
                helper();
                assert!(helper());
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    outer = _nodes(nodes, "Function")["outer"]
    outer_id = outer.key["id"].replace(_ROOT_CRATE, "~")
    assert {target for source, target in calls if source == outer_id} == {"~.fn.helper()"}
    assert outer.properties["unresolved_calls"] == 2  # handler() and assert!(helper())


def test_let_callback_binding_starts_after_its_initializer():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            pub fn dispatch() -> usize {
                let callback = {
                    let before = callback();
                    move || before + 1
                };
                callback()
            }
        """,
    })
    assert ("~.fn.dispatch()", "~.fn.callback()") in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["dispatch"].properties["unresolved_calls"] == 1


def test_let_callback_binding_ends_at_the_block_boundary():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            pub fn dispatch() -> usize {
                {
                    let callback = || 2;
                    callback();
                }
                callback()
            }
        """,
    })
    assert ("~.fn.dispatch()", "~.fn.callback()") in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["dispatch"].properties["unresolved_calls"] == 1


def test_let_destructured_raw_binding_is_visible_in_a_capturing_closure():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            pub fn dispatch() -> usize {
                let (r#callback,) = (|| 2,);
                let capture = || callback();
                capture()
            }
        """,
    })
    assert ("~.fn.dispatch()", "~.fn.callback()") not in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["dispatch"].properties["unresolved_calls"] == 2


def test_let_else_callback_binding_is_invisible_in_the_else_block():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            pub fn dispatch(value: Option<fn() -> usize>) -> usize {
                let Some(callback) = value else { return callback(); };
                callback()
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    dispatch = _nodes(nodes, "Function")["dispatch"]
    dispatch_id = dispatch.key["id"].replace(_ROOT_CRATE, "~")
    assert (dispatch_id, "~.fn.callback()") in calls
    assert dispatch.properties["unresolved_calls"] == 1


def test_explicit_block_import_can_shadow_inherited_let_callback():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            mod api { pub fn actual() -> usize { 3 } }
            pub fn from_import() -> (usize, usize, usize) {
                let callback = || 2;
                let (before, after) = {
                    let before = callback();
                    use crate::callback;
                    let callback = || 4;
                    (before, callback())
                };
                (before, after, callback())
            }
            pub fn from_alias() -> usize {
                let callback = || 2;
                {
                    use crate::api::{actual as callback};
                    callback()
                }
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    assert ("~.fn.from_import()", "~.fn.callback()") in calls
    assert _nodes(nodes, "Function")["from_import"].properties["unresolved_calls"] == 1
    assert ("~.fn.from_alias()", "api.fn.actual()") in calls
    assert ("~.fn.from_alias()", "~.fn.callback()") not in calls


def test_block_imports_without_a_proven_function_do_not_guess_global_callback():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            mod types { pub struct Payload { pub count: usize } }
            pub fn from_type_import() -> usize {
                let callback = || 2;
                {
                    use crate::types::Payload as callback;
                    callback()
                }
            }
            pub fn from_conditional_import() -> usize {
                let callback = || 2;
                {
                    #[cfg(any())]
                    use crate::callback;
                    callback()
                }
            }
            pub fn from_external_import() {
                let callback = |_: usize| ();
                {
                    use std::mem::drop as callback;
                    callback(2);
                }
            }
            pub fn from_nested_function() -> usize {
                let callback = || 2;
                {
                    use crate::callback;
                    {
                        fn callback() -> usize { 3 }
                        callback()
                    }
                }
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    for name in ("from_type_import", "from_conditional_import", "from_external_import", "from_nested_function"):
        assert (f"~.fn.{name}()", "~.fn.callback()") not in calls
        assert functions[name].properties["unresolved_calls"] == 1


def test_block_import_does_not_treat_reexports_as_local_function_definitions():
    nodes, edges = _resolve({
        "src/lib.rs": """
            pub mod api { pub fn actual() -> usize { 3 } }
            mod wrong;
            pub use api::actual as callback;
            pub use api::actual as conditional;
            #[cfg(any())]
            pub fn conditional() -> usize { 4 }
            pub fn from_reexport() -> usize {
                let callback = || 2;
                { use crate::callback; callback() }
            }
            pub fn from_conditional_definition() -> usize {
                let conditional = || 2;
                { use crate::conditional; conditional() }
            }
        """,
        # Without file-module identities, this appears as a crate-root function in the graph.
        "src/wrong.rs": "pub fn callback() -> usize { 1 }",
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    assert ("~.fn.from_reexport()", "~.fn.callback()") not in calls
    assert ("~.fn.from_conditional_definition()", "~.fn.conditional()") not in calls
    assert functions["from_reexport"].properties["unresolved_calls"] == 1
    assert functions["from_conditional_definition"].properties["unresolved_calls"] == 1


def test_malformed_use_does_not_override_the_let_binding():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            pub fn dispatch() -> usize {
                let callback = || 2;
                { use crate::callback as ; callback() }
            }
        """,
    })
    assert ("~.fn.dispatch()", "~.fn.callback()") not in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["dispatch"].properties["unresolved_calls"] == 1


def test_block_local_function_shadows_same_named_global_for_the_entire_block():
    nodes, edges = _resolve({
        "lib.rs": """
            pub fn callback() -> usize { 1 }
            pub fn from_local() -> usize {
                let result = callback();
                fn callback() -> usize { 2 }
                result
            }
            pub fn after_block() -> usize {
                { fn callback() -> usize { 2 } callback(); }
                callback()
            }
            pub fn type_only() -> usize {
                struct callback { value: usize }
                callback()
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    assert ("~.fn.from_local()", "~.fn.callback()") not in calls
    assert ("~.fn.after_block()", "~.fn.callback()") in calls
    assert ("~.fn.type_only()", "~.fn.callback()") in calls
    assert functions["from_local"].properties["unresolved_calls"] == 1
    assert functions["after_block"].properties["unresolved_calls"] == 1


@pytest.mark.parametrize("expression", [
    "if let Some(callback) = value { callback(); }",
    "while let Some(callback) = value { callback(); break; }",
    "for callback in [|| 2] { callback(); }",
    "match value { Some(callback) if callback() == 2 => { callback(); }, _ => {} }",
    "if let Some(callback) = value && callback() == 2 { callback(); }",
    "match [value] { [bound] if let Some(callback) = bound && callback() == 2"
    " => { callback(); }, _ => {} }",
], ids=["if-let", "while-let", "for", "match-guard", "let-chain", "guard-let-chain"])
def test_control_flow_patterns_shadow_competing_block_imports(expression):
    nodes, edges = _resolve({
        "lib.rs": f"""
            mod api {{ pub fn actual() -> usize {{ 1 }} }}
            pub fn dispatch(value: Option<fn() -> usize>) {{
                let callback = || 0;
                {{ use crate::api::actual as callback; {expression} }}
            }}
        """,
    })
    dispatch = _nodes(nodes, "Function")["dispatch"]
    caller_id = dispatch.key["id"].replace(_ROOT_CRATE, "~")
    assert (caller_id, "api.fn.actual()") not in _edges(edges, "CALLS")
    assert dispatch.properties["unresolved_calls"] == 1


def test_condition_bindings_preserve_initializer_else_and_other_match_arms():
    nodes, edges = _resolve({
        "lib.rs": """
            mod api { pub fn actual() -> Option<fn()> { None } }
            pub fn in_initializer() {
                let callback = || ();
                {
                    use crate::api::actual as callback;
                    if let Some(callback) = callback() { callback(); }
                }
            }
            pub fn in_else(value: Option<fn()>) {
                let callback = || ();
                {
                    use crate::api::actual as callback;
                    if let Some(callback) = value { callback(); } else { callback(); }
                }
            }
            pub fn in_other_arm(value: Option<fn()>) {
                let callback = || ();
                {
                    use crate::api::actual as callback;
                    match value { Some(callback) => callback(), None => { callback(); } }
                }
            }
            pub fn in_guard_initializer(value: Option<fn()>) {
                let callback = || ();
                {
                    use crate::api::actual as callback;
                    match value {
                        Some(_) if let Some(callback) = callback() => callback(),
                        _ => (),
                    }
                }
            }
        """,
    })
    calls = _edges(edges, "CALLS")
    functions = _nodes(nodes, "Function")
    for name in ("in_initializer", "in_else", "in_other_arm", "in_guard_initializer"):
        caller = functions[name]
        caller_id = caller.key["id"].replace(_ROOT_CRATE, "~")
        assert (caller_id, "api.fn.actual()") in calls
        assert caller.properties["unresolved_calls"] == 1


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


def test_turbofish_path_call_is_not_read_as_self():
    # `Vec::<u8>::new()` names Vec's `new`, not the caller's own: with the turbofish its owner parsed
    # to no qualifier, which resolution reads as `Self::new`, binding it to `Pool::new`.
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct Pool;"
            " impl Pool {"
            "   pub fn new() -> Self { Pool }"
            "   pub fn with_capacity(n: usize) -> Self { Pool }"
            "   pub fn build(&self) -> Vec<u8> { let w = Vec::<u8>::with_capacity(3); Vec::<u8>::new() }"
            "   pub fn again(&self) -> Self { Pool::<>::new() }"
            " }"
        ),
    })
    calls = _edges(edges, "CALLS")
    build = "~.struct.pool.method.build()"
    assert (build, "~.struct.pool.method.new()") not in calls
    assert (build, "~.struct.pool.method.with_capacity(usize)") not in calls
    # the type arguments are not part of the placeholder id: one `Vec::new` however it is spelled
    assert (build, "extern://rust/Vec::new") in calls
    assert (build, "extern://rust/Vec::with_capacity") in calls
    assert not any("::<" in n.key["id"] for n in nodes)
    # a turbofish on a PROJECT type still resolves to that type's method
    assert ("~.struct.pool.method.again()", "~.struct.pool.method.new()") in calls
def test_extern_placeholder_has_one_label_however_it_is_called():
    # One placeholder id, one label: `Arc::clone(&a)` (a path call) and `self.a.clone()` (a method
    # call on an `Arc` receiver) both name `extern://rust/Arc::clone`. The node is written once, so
    # an edge whose to-label differs from the node's misses it in the writer's MATCH and is dropped.
    nodes, edges = _resolve({
        "lib.rs": (
            "use std::sync::Arc;"
            " pub struct Holder { a: Arc<u8> }"
            " impl Holder {"
            "   pub fn by_method(&self) -> Arc<u8> { self.a.clone() }"
            "   pub fn by_path(&self) -> Arc<u8> { Arc::clone(&self.a) }"
            " }"
            " pub fn len_method(s: String) -> usize { s.len() }"
            " pub fn len_path(s: String) -> usize { String::len(&s) }"
            " pub fn biggest(x: u64, y: u64) -> u64 { u64::max(x, y) }"
        ),
    })
    placeholders = {n.key["id"]: n.label for n in nodes if n.key["id"].startswith("extern://")}
    assert placeholders["extern://rust/Arc::clone"] == "Method"
    assert placeholders["extern://rust/String::len"] == "Method"
    assert placeholders["extern://rust/u64::max"] == "Method"  # a primitive owner is a type too
    calls = [e for e in edges if e.rel_type == "CALLS" and e.to_key["id"].startswith("extern://")]
    by_target: dict[str, set[str]] = {}
    for e in calls:
        by_target.setdefault(e.to_key["id"], set()).add(e.from_key["id"].rsplit(".method.", 1)[-1].rsplit(".fn.", 1)[-1])
        assert e.to_label == placeholders[e.to_key["id"]], (e.to_key["id"], e.to_label)
    assert len(by_target["extern://rust/Arc::clone"]) == 2  # both call sites reach it
    assert len(by_target["extern://rust/String::len"]) == 2


def test_extern_path_call_into_a_module_stays_a_function():
    nodes, _ = _resolve({"lib.rs": "pub fn f() { std::mem::drop(1); core::hint::spin_loop(); }"})
    placeholders = {n.key["id"]: n.label for n in nodes if n.key["id"].startswith("extern://")}
    assert placeholders == {
        "extern://rust/std::mem::drop": "Function",
        "extern://rust/core::hint::spin_loop": "Function",
    }


def test_type_alias_is_a_node_and_calls_resolve_through_it():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct PageTree<P> { root: P }"
            " impl<P> PageTree<P> { pub fn new() -> Self { todo!() } pub fn len(&self) -> usize { 0 } }"
            " /// The u64-keyed tree.\n"
            " pub type CowBTree<const N: usize = 8> = PageTree<[u64; N]>;"
            " pub type Short = CowBTree;"  # an alias of an alias
            " pub fn by_path() { CowBTree::new(); }"
            " pub fn by_turbofish() { CowBTree::<4>::new(); }"
            " pub fn by_receiver(t: Short) -> usize { t.len() }"
        ),
    })
    alias = _nodes(nodes, "TypeAlias")["CowBTree"]
    assert alias.key["id"] == "~.type.cowbtree".replace("~", _ROOT_CRATE)
    assert alias.properties["aliased"] == "PageTree<[u64; N]>"
    assert alias.properties["doc"] == "The u64-keyed tree."
    has_type = _edges(edges, "HAS_TYPE")
    assert ("~", "~.type.cowbtree") in has_type and ("~", "~.type.short") in has_type
    depends = _edges(edges, "DEPENDS_ON")
    assert ("~.type.cowbtree", "~.struct.pagetree`1") in depends  # what the alias names
    assert ("~.type.short", "~.type.cowbtree") in depends
    calls = _edges(edges, "CALLS")
    assert ("~.fn.by_path()", "~.struct.pagetree`1.method.new()") in calls
    assert ("~.fn.by_turbofish()", "~.struct.pagetree`1.method.new()") in calls  # the turbofish spelling
    turbofish = next(n for n in nodes if n.key["id"].endswith(".fn.by_turbofish()"))
    assert turbofish.properties["unresolved_calls"] == 0
    assert ("~.fn.by_receiver(short)", "~.struct.pagetree`1.method.len()") in calls  # through two aliases
    # the caller depends on the alias it went through (its reverse-dependency closure on a resync)
    assert ("~.fn.by_path()", "~.type.cowbtree") in depends
    assert ("~.fn.by_receiver(short)", "~.type.short") in depends
    assert ("~.fn.by_receiver(short)", "~.type.cowbtree") in depends  # every link of the chain
    assert not any(n.key["id"].startswith("extern://rust/CowBTree") for n in nodes)  # not a fake external
    # one DEPENDS_ON per (caller, alias) even when the alias is also in the signature
    assert [(e.from_key["id"], e.to_key["id"]) for e in edges if e.rel_type == "DEPENDS_ON"].count(
        (_ROOT_CRATE + ".fn.by_receiver(short)", _ROOT_CRATE + ".type.short")) == 1


def test_impl_on_a_type_alias_binds_to_the_aliased_type():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct PageTree;"
            " pub type CowBTree = PageTree;"
            " impl Default for CowBTree { fn default() -> Self { PageTree } }"
            " pub type Map = std::collections::HashMap<u8, u8>;"
            " pub trait Tally { fn tally(&self) -> usize; }"
            " impl Tally for Map { fn tally(&self) -> usize { 0 } }"
            " pub fn make_map() { Map::new(); }"
        ),
    })
    has_method = _edges(edges, "HAS_METHOD")
    assert ("~.struct.pagetree", "~.struct.pagetree.method.default()#default") in has_method
    assert not any(n.key["id"].endswith(".externtype.cowbtree") for n in nodes)
    # the method depends on the alias it was bound through: retargeting CowBTree re-resolves the impl
    assert ("~.struct.pagetree.method.default()#default", "~.type.cowbtree") in _edges(edges, "DEPENDS_ON")
    # an alias of a FOREIGN type keeps landing its impl methods on a foreign-type stub, as before
    assert any(".externtype." in t and t.endswith("method.tally()#tally") for _, t in has_method)
    # ... and a path call through it names the ALIASED type, not a fake `Map::new` external
    assert not any(n.key["id"] == "extern://rust/Map::new" for n in nodes)
    calls = _edges(edges, "CALLS")
    assert ("~.fn.make_map()", "extern://rust/std::collections::HashMap::new") in calls
    assert ("~.fn.make_map()", "~.type.map") in _edges(edges, "DEPENDS_ON")


def test_a_call_through_an_alias_of_a_foreign_type_names_the_aliased_type():
    nodes, edges = _resolve({
        "lib.rs": (
            "use std::collections::HashMap;"
            " pub type Map = HashMap<u8, u8>;"
            " pub type Pair = (u8, u8);"
            " pub struct Holder { m: Map, p: Pair }"
            " impl Holder { pub fn size(&self) -> usize { self.m.len() }"
            " pub fn none(&self) -> bool { self.p.is_empty() } }"
            " pub fn build() { Map::with_capacity(4); Pair::default(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    # path and method calls are named as a direct `HashMap::..` call / `HashMap` receiver would be
    assert ("~.fn.build()", "extern://rust/HashMap::with_capacity") in calls
    assert ("~.struct.holder.method.size()", "extern://rust/HashMap::len") in calls
    # a non-path alias (a tuple) names no type: the call is dropped, never a fake `Pair::default`
    assert not any(t.startswith("extern://rust/Pair") for _, t in calls)
    assert not any(s.endswith("method.none()") for s, _ in calls)  # not `u8::is_empty`
    depends = _edges(edges, "DEPENDS_ON")
    assert ("~.fn.build()", "~.type.map") in depends
    assert ("~.struct.holder.method.size()", "~.type.map") in depends


def test_a_real_type_beats_a_same_named_alias_elsewhere():
    # resolution is name-global: an alias in another module must not capture a real type's impl
    nodes, edges = _resolve({
        "lib.rs": (
            "pub type Model = std::collections::BTreeMap<u8, u8>;"  # `~.type.model` sorts first by id
            " pub mod b { pub struct Model; impl Model { pub fn bound(&self) -> u8 { 0 } } }"
        ),
    })
    assert any(t.endswith(".struct.model.method.bound()") for _, t in _edges(edges, "HAS_METHOD"))
    assert not any(".externtype.model" in n.key["id"] for n in nodes)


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


def test_nested_use_alias_keeps_foreign_impl_off_same_named_project_type():
    _, edges = _resolve({
        "lib.rs": """
            use std::{collections::{BTreeMap as Map}};
            pub mod unrelated { pub struct Map; }
            pub trait Inspect { fn inspect(&self) -> usize; }
            impl Inspect for Map<String, String> {
                fn inspect(&self) -> usize { self.len() }
            }
        """,
    })
    owner = "~.externtype.std.collections.btreemap"
    assert set(_edges(edges, "IMPLEMENTS")) == {(owner, "~.trait.inspect")}
    method_owners = {
        src for src, dst in _edges(edges, "HAS_METHOD")
        if dst.partition(IMPL_SPECIALIZATION_MARKER)[0].endswith(".method.inspect()#inspect")
    }
    assert method_owners == {owner}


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


def test_unknown_receiver_std_method_name_is_ambiguous():
    # A project method that shares its name and arity with a std method (`Option::map`,
    # `Iterator::map`, `HashMap::insert`, `Mutex::lock`) is not the unique candidate for an
    # unknown-receiver call: the receiver is far more often the std type. `opt.map(f)` on a
    # let-binding and `xs.iter().map(f)` on a chained receiver must NOT edge to the one project
    # `map` -- on a real repo that sent every `.map(` to one method. No edge, counted unresolved.
    nodes, edges = _resolve({"lib.rs": (
        "pub struct Combined<T> { v: T }\n"
        "impl<T> Combined<T> { pub fn map<U>(self, f: impl Fn(T) -> U) -> Combined<U> { todo!() } }\n"
        "pub fn f() { let opt = Some(1); let _ = opt.map(|x| x + 1); }\n"
        "pub fn g(xs: &[u32]) -> Vec<u32> { xs.iter().map(|x| x + 1).collect() }\n"
    )})
    calls = _edges(edges, "CALLS")
    assert not [k for k in calls if ".method.map(" in k[1]], calls
    fns = _nodes(nodes, "Function")
    assert fns["f"].properties["unresolved_calls"] >= 1
    assert fns["g"].properties["unresolved_calls"] >= 1


def test_unknown_receiver_project_only_name_still_resolves():
    # The std-name guard must not cost recall on names std never uses: a unique project method
    # with a project-only name still resolves on an unknown receiver.
    _, edges = _resolve({"lib.rs": (
        "pub struct Graph;\n"
        "impl Graph { pub fn node_has_label_id(&self, n: u64, l: u64) -> bool { true } }\n"
        "pub fn make() -> Graph { Graph }\n"
        "pub fn f() { let g = make(); g.node_has_label_id(1, 2); }\n"
    )})
    assert ("~.fn.f()", "~.struct.graph.method.node_has_label_id(u64,u64)") in _edges(edges, "CALLS")


def test_unknown_receiver_std_name_with_other_arity_still_resolves():
    # Arity keeps the guard narrow: std's `iter()` takes no arguments, so a 3-arg `t.iter(a, b, c)`
    # can only be the project method and stays resolved (same rule as #872's arity filter).
    nodes, edges = _resolve({"lib.rs": (
        "pub struct Tensor;\n"
        "impl Tensor { pub fn iter(&self, a: u64, b: u64, t: bool) {} }\n"
        "pub fn make() -> Tensor { Tensor }\n"
        "pub fn f() { let t = make(); t.iter(1, 2, true); }\n"
    )})
    assert ("~.fn.f()", "~.struct.tensor.method.iter(u64,u64,bool)") in _edges(edges, "CALLS")
    assert _nodes(nodes, "Function")["f"].properties["unresolved_calls"] == 0


def test_a_composite_alias_never_binds_to_an_element_type():
    # `(Pool, u8)`, `[Item; 2]` and `*mut Wrapper` are not Pool/Item/Wrapper: no edge to the inner type
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct Pool; impl Pool { pub fn make() -> u8 { 0 } }"
            " pub struct Item; impl Item { pub fn len(&self) -> usize { 0 } }"
            " pub struct Wrapper; impl Wrapper { pub fn get() -> u8 { 0 } }"
            " pub trait Tr { fn t(&self); }"
            " pub type Pair = (Pool, u8);"
            " impl Tr for Pair { fn t(&self) {} }"
            " pub type Items = [Item; 2];"
            " pub type P = *mut Wrapper;"
            " pub struct H { x: Items }"
            " impl H { pub fn n(&self) -> usize { self.x.len() } }"
            " pub fn go() { Pair::make(); P::get(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert not any(t.endswith("struct.pool.method.make()") for _, t in calls)
    assert not any(t.endswith("struct.wrapper.method.get()") for _, t in calls)
    assert not any(t.endswith("struct.item.method.len()") for _, t in calls)
    assert not any(s == "~.struct.pool" for s, _ in _edges(edges, "IMPLEMENTS"))
    assert not any(s == "~.struct.pool" and "method.t()" in t for s, t in _edges(edges, "HAS_METHOD"))


def test_a_qualified_alias_target_resolves_by_its_last_segment():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub mod pool { pub struct Pool; impl Pool { pub fn make() -> u8 { 0 } } }"
            " pub type P = crate::pool::Pool;"
            " pub type Map = ::std::collections::HashMap<u8, u8>;"
            " pub fn go() { P::make(); Map::new(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert any(s == "~.fn.go()" and t.endswith("struct.pool.method.make()") for s, t in calls)
    assert ("~.fn.go()", "extern://rust/std::collections::HashMap::new") in calls


def test_every_alias_in_a_chain_is_a_dependency():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct Pool; impl Pool { pub fn make() -> u8 { 0 } }"
            " pub type B = Pool; pub type A = B;"
            " impl A { pub fn more() -> u8 { 1 } }"
            " pub fn go() { A::make(); }"
        ),
    })
    depends = _edges(edges, "DEPENDS_ON")
    for edge in [("~.fn.go()", "~.type.a"), ("~.fn.go()", "~.type.b"),
                 ("~.struct.pool.method.more()", "~.type.a"), ("~.struct.pool.method.more()", "~.type.b")]:
        assert edge in depends


def test_a_receiver_bound_to_a_local_impl_on_a_foreign_alias_depends_on_the_alias():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub trait Tally { fn tally(&self) -> usize; }"
            " pub type Map = std::collections::HashMap<u8, u8>;"
            " impl Tally for Map { fn tally(&self) -> usize { 0 } }"
            " pub struct H { m: Map }"
            " impl H { pub fn n(&self) -> usize { self.m.tally() } }"
        ),
    })
    assert any(s == "~.struct.h.method.n()" and t.endswith("method.tally()#tally") for s, t in _edges(edges, "CALLS"))
    assert ("~.struct.h.method.n()", "~.type.map") in _edges(edges, "DEPENDS_ON")


def test_a_call_dropped_through_an_alias_still_depends_on_it():
    # `type P = (u8, u8)` names no type, so `P::default()` is dropped -- but retargeting P to a real type
    # must re-resolve the caller, so the caller depends on P all the same
    nodes, edges = _resolve({
        "lib.rs": (
            "pub type P = (u8, u8); pub type Items = [u8; 2];"
            " pub struct H { x: Items }"
            " impl H { pub fn n(&self) -> usize { self.x.len() } }"
            " pub fn go() { P::default(); }"
        ),
    })
    assert not any(s == "~.fn.go()" for s, _ in _edges(edges, "CALLS"))
    depends = _edges(edges, "DEPENDS_ON")
    assert ("~.fn.go()", "~.type.p") in depends
    assert ("~.struct.h.method.n()", "~.type.items") in depends


def test_an_alias_of_a_projection_or_its_own_parameter_binds_nothing():
    # `Foo<T>::Assoc<U>` is Foo's associated type, not Foo; `type Identity<T> = T` names its parameter
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct Foo<T> { t: T } impl<T> Foo<T> { pub fn make() -> u8 { 0 } }"
            " pub struct T; impl T { pub fn make() -> u8 { 1 } }"
            " pub type Proj<U> = Foo<U>::Assoc<U>;"
            " pub type Identity<T> = T;"
            " pub fn go() { Proj::make(); Identity::make(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert not any(s == "~.fn.go()" and ".method.make()" in t for s, t in calls)


def test_a_chain_into_a_foreign_alias_reaches_its_local_impl():
    nodes, edges = _resolve({
        "lib.rs": (
            "pub trait Tally { fn tally(&self) -> usize; }"
            " pub type Map = std::collections::HashMap<u8, u8>;"
            " pub type Alias = Map;"
            " impl Tally for Map { fn tally(&self) -> usize { 0 } }"
            " pub struct H { a: Alias }"
            " impl H { pub fn n(&self) -> usize { self.a.tally() } }"
            " pub fn go() { Alias::tally(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert any(s == "~.fn.go()" and t.endswith("method.tally()#tally") for s, t in calls)
    assert any(s == "~.struct.h.method.n()" and t.endswith("method.tally()#tally") for s, t in calls)


@pytest.mark.parametrize("source, method", [
    ("""
        struct Slot<T>(T);
        impl Slot<u8> { fn read(&self) { } }
        impl Slot<String> { fn read(&self) { } }
    """, "read"),
    ("""
        trait Value<const N: u8> { fn value(&self); }
        struct Switch;
        impl Value<1> for Switch { fn value(&self) { } }
        impl Value<2> for Switch { fn value(&self) { } }
    """, "value"),
    ("""
        struct Slot<T>(T);
        type ByteSlot = Slot<u8>;
        type TextSlot = Slot<String>;
        impl ByteSlot { fn read(&self) { } }
        impl TextSlot { fn read(&self) { } }
    """, "read"),
    ("""
        struct Pair<A, B>(A, B);
        type Forward<A, B> = Pair<A, B>;
        type Reverse<A, B> = Pair<B, A>;
        impl Forward<u8, u16> { fn read(&self) { } }
        impl Reverse<u8, u16> { fn read(&self) { } }
    """, "read"),
    ("""
        trait Read { fn read(&self); }
        struct Slot<T>(T);
        impl Read for Slot<u8> { fn read(&self) { } }
        impl Read for &Slot<u8> { fn read(&self) { } }
    """, "read"),
    ("""
        trait Read { fn read(&self); }
        struct Slot;
        impl Read for Slot { fn read(&self) { } }
        impl Read for &Slot { fn read(&self) { } }
    """, "read"),
    ("""
        trait Read { fn read(&self); }
        struct Slot;
        impl Read for &Slot { fn read(&self) { } }
        impl Read for &mut Slot { fn read(&self) { } }
    """, "read"),
])
def test_specialized_impl_methods_have_separate_ids(source, method):
    raw = parse_source(source.encode(), "lib.rs")
    nodes, _ = _resolve({"lib.rs": source})
    authored = {
        node.key["id"] for node in nodes if node.label == "Method"
        and node.properties["name"] == method and ".struct." in node.key["id"]
    }
    locations = {
        loc.id for loc in resolution.callable_locations([raw], _PROJ)
        if loc.name == method and ".struct." in loc.id
    }
    assert len(authored) == 2
    assert locations == authored


def test_fast_abstains_when_specialized_methods_are_ambiguous():
    nodes, edges = _resolve({"lib.rs": """
        struct Slot<T>(T);
        impl Slot<u8> { fn read(&self) {} }
        impl Slot<String> { fn read(&self) {} }
        fn read() {}
        fn dot(s: &Slot<String>) { s.read(); }
        fn path(s: &Slot<String>) { Slot::<String>::read(s); }
    """})
    callers = {node.key["id"] for node in nodes if node.properties.get("name") in {"dot", "path"}}
    assert not [edge for edge in edges if edge.rel_type == "CALLS" and edge.from_key["id"] in callers]
    # With no edge to follow, each caller records the tie for an incremental resync to re-decide.
    refs = {node.properties["name"]: node.properties["_resolution_refs"] for node in nodes if node.key["id"] in callers}
    assert refs == {"dot": ["Slot::read"], "path": ["Slot::read"]}


def test_fast_does_not_pick_a_specialization_by_arity_before_deref():
    nodes, edges = _resolve({"lib.rs": """
        use std::ops::Deref;

        struct Slot<T>(T);
        impl Slot<u8> { fn read(&self, value: u8) -> u8 { value } }
        impl Slot<u16> { fn read(&self) -> u8 { 2 } }

        struct Inner;
        impl Inner { fn read(&self) -> u8 { 9 } }
        impl Deref for Slot<Inner> {
            type Target = Inner;
            fn deref(&self) -> &Inner { &self.0 }
        }

        fn caller(slot: &Slot<Inner>) -> u8 { slot.read() }
    """})
    caller = _nodes(nodes, "Function")["caller"].key["id"]
    slot_methods = {
        node.key["id"] for node in nodes
        if node.label == "Method" and ".struct.slot`1.method.read(" in node.key["id"]
    }
    assert len(slot_methods) == 2
    # Rust dereferences Slot<Inner> to call Inner::read; neither Slot specialization applies.
    assert not [
        edge for edge in edges
        if edge.rel_type == "CALLS" and edge.from_key["id"] == caller
        and edge.to_key["id"] in slot_methods
    ]


def test_fast_does_not_fall_back_to_a_function_when_foreign_impls_are_ambiguous():
    _, edges = _resolve({"lib.rs": """
        trait Build { fn build() -> Self; }
        impl Build for std::vec::Vec<u8> { fn build() -> Self { Vec::new() } }
        impl Build for std::vec::Vec<u16> { fn build() -> Self { Vec::new() } }
        fn build() {}
        fn caller() -> Vec<u16> { std::vec::Vec::<u16>::build() }
    """})
    assert not [source for source, _ in _edges(edges, "CALLS") if source == "~.fn.caller()"]


def test_blanket_impl_does_not_change_method_id():
    nodes, _ = _resolve({"lib.rs": """
        struct Blanket<'a, T, const N: usize>(&'a [T; N]);
        impl<'a, T, const N: usize> Blanket<'a, T, N> {
            fn preserved(&self) {}
        }
    """})
    method = _nodes(nodes, "Method")["preserved"]
    assert method.key["id"].endswith(".struct.blanket`1.method.preserved()")


def test_specialized_method_id_keeps_case_and_survives_ask():
    from auryn.core.ask import _node_ids

    nodes, _ = _resolve({"lib.rs": """
        trait Value<const N: u8> { fn value(&self); }
        struct Slot<T>(T);
        impl Slot<String> { fn read(&self) {} }
        impl Value<1> for Slot<u8> { fn value(&self) {} }
    """})
    ids = {n.properties["name"]: n.key["id"] for n in nodes if n.label == "Method" and ".struct." in n.key["id"]}
    assert ids["read"].endswith("method.read()#impl=%3CString%3E")  # no trailing empty trait component
    assert ids["value"].endswith("method.value()#value#impl=%3Cu8%3E:%3C1%3E")
    case_nodes, _ = _resolve({"lib.rs": """
        trait Value<const C: char> { fn value(&self); }
        struct Switch;
        impl Value<'A'> for Switch { fn value(&self) {} }
        impl Value<'a'> for Switch { fn value(&self) {} }
    """})
    assert len({n.key["id"] for n in case_nodes if n.label == "Method" and ".struct." in n.key["id"]}) == 2
    for mid in ids.values():  # `ask` takes a pasted id whole
        question = f"who calls {mid}?"
        assert [question[a:b] for a, b in _node_ids(question)] == [mid]


def test_a_path_call_binds_a_free_function_only_through_a_project_module():
    # `fs::write()` (std, via `use std::fs`) and `PH::make()` (no such module) must not bind to an unrelated
    # project free function that merely shares the name; `util::helper()` names a real project module.
    # The decision is the LEADING segment's: `othercrate::util::helper()` is external though `util` is
    # ours. And a project-module qualifier never reaches into a differently named inline module:
    # `util::write()` must not bind `tests::write`.
    nodes, edges = _resolve({
        "lib.rs": (
            "use std::fs;"
            " pub mod tests { pub fn write() {} pub fn make() {} }"
            " pub mod util { pub fn helper() {} }"
            " pub fn save() { fs::write(\"a\", \"b\"); }"
            " pub fn other() { PH::make(); }"
            " pub fn uses() { util::helper(); }"
            " pub fn uses_rooted() { crate::util::helper(); }"
            " pub fn foreign() { othercrate::util::helper(); }"
            " pub fn sibling() { util::write(); }"
            " pub struct R; pub trait Enc { fn helper(); } impl Enc for R { fn helper() {} }"
            " pub fn qualified() { <R as Enc>::helper(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert not any(t.endswith("tests.fn.write()") for _, t in calls)
    assert not any(t.endswith("tests.fn.make()") for _, t in calls)
    assert ("~.fn.save()", "extern://rust/fs::write") in calls
    assert ("~.fn.other()", "extern://rust/PH::make") in calls
    assert ("~.fn.uses()", "util.fn.helper()") in calls
    assert ("~.fn.uses_rooted()", "util.fn.helper()") in calls
    assert ("~.fn.foreign()", "extern://rust/othercrate::util::helper") in calls
    assert not any(s == "~.fn.sibling()" for s, _ in calls)  # `util` has no `write`: an intra-project dangling ref
    # `<R as Enc>::helper()` is neither the free `util::helper` nor a placeholder named `<R as Enc>::helper`
    assert not any(s == "~.fn.qualified()" and ("fn.helper()" in t or t.startswith("extern://")) for s, t in calls)


def _calls_by_id(edges) -> set[tuple[str, str]]:
    return {(e.from_key["id"], e.to_key["id"]) for e in edges if e.rel_type == "CALLS"}


def test_a_crate_relative_path_call_prefers_the_callers_own_crate():
    # Both crates define `util::parse` and `helper`; `api` sorts first, so a workspace-wide pick binds
    # `core`'s calls to `api`. A `mod` in `src/main.rs` loads a file the path layout puts in the LIBRARY
    # crate, so with no candidate in the caller's own crate another crate's is still taken.
    _nodes_, edges = _resolve({
        "crates/api/src/lib.rs": "pub mod util { pub fn parse() {} } pub fn helper() {}",
        "crates/core/src/lib.rs": (
            "pub mod util { pub fn parse() {} } pub fn helper() {}"
            " pub fn a() { crate::util::parse(); } pub fn b() { util::parse(); } pub fn c() { crate::helper(); }"
        ),
        "crates/core/src/main.rs": "mod cli; fn main() { cli::run(); }",
        "crates/core/src/cli.rs": "pub fn run() {}",
    })
    core = "rust://demo/crate/crates/core/lib.core"
    calls = _calls_by_id(edges)
    assert (f"{core}.fn.a()", f"{core}/module/util.fn.parse()") in calls
    assert (f"{core}.fn.b()", f"{core}/module/util.fn.parse()") in calls
    assert (f"{core}.fn.c()", f"{core}.fn.helper()") in calls
    # `cli.rs` is the library's `cli` file module (#860), reached from the binary that loads it
    assert ("rust://demo/crate/crates/core/bin.core.fn.main()", f"{core}/module/cli.fn.run()") in calls


def test_a_use_alias_of_a_project_module_reaches_its_functions():
    # `use crate::util as u; u::helper()` is `crate::util::helper()`, not an external `u::helper`;
    # a `use` of a foreign path (`use std::fs`) keeps the written name for the placeholder.
    _nodes_, edges = _resolve({
        "lib.rs": (
            "use crate::util as u; use std::fs;"
            " pub mod tests { pub fn helper() {} }"
            " pub mod util { pub fn helper() {} }"
            " pub fn aliased() { u::helper(); } pub fn missing() { u::nothing(); }"
            " pub fn save() { fs::write(); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("~.fn.aliased()", "util.fn.helper()") in calls
    assert not any(s == "~.fn.missing()" for s, _ in calls)  # project code: a dangling ref, no placeholder
    assert ("~.fn.save()", "extern://rust/fs::write") in calls


def test_a_crate_rooted_call_binds_a_crate_root_function_only():
    _nodes_, edges = _resolve({
        "lib.rs": "pub mod tests { pub fn write() {} } pub fn go() { crate::write(); crate::tests::write(); }",
    })
    calls = _edges(edges, "CALLS")
    assert ("~.fn.go()", "tests.fn.write()") in calls
    assert len([1 for s, _ in calls if s == "~.fn.go()"]) == 1  # `crate::write()` names no inline-module fn


def test_a_callable_records_the_names_its_path_calls_were_decided_by():
    # The incremental handle for a call a later edit re-decides with no edge or placeholder to follow:
    # `qf::write()` is dropped (qf has no `write`), `crate::util::f()` and `u::g()` bind, and
    # `c::h()` (`use qv::util as c`, no `qv` yet) is an extern placeholder that `mod qv` would re-read.
    # `std::mem::drop()` involves no project name.
    nodes, _edges_ = _resolve({
        "lib.rs": (
            "use qv::util as c; use crate::util as u;"
            " pub mod qf {} pub mod util { pub fn f() {} pub fn g() {} }"
            " pub fn a() { qf::write(); util::f(); std::mem::drop(1); } pub fn b() { crate::util::f(); }"
            " pub fn d() { u::g(); c::h(); } pub fn e() { std::mem::drop(1); }"
        ),
    })
    fns = _nodes(nodes, "Function")
    assert fns["a"].properties["_resolution_refs"] == ["f", "qf", "util", "write"]
    assert fns["b"].properties["_resolution_refs"] == ["f"]
    assert fns["d"].properties["_resolution_refs"] == ["g", "qv"]
    assert fns["e"].properties["_resolution_refs"] is None


def test_a_definer_shared_callable_records_every_definers_resolution_refs():
    # Two root files define the same `fn dup()`: one node (first definer's props), but a later
    # definer's `qf::write()` must still be on its `_resolution_refs`.
    nodes, _edges_ = _resolve({
        "a.rs": "pub fn dup() {}",
        "b.rs": "pub mod qf {} pub fn dup() { qf::write(); }",
    })
    (dup,) = [n for n in nodes if n.label == "Function" and n.properties["name"] == "dup"]
    assert dup.properties["_resolution_refs"] == ["qf", "write"]


def test_a_path_call_matches_the_whole_module_path_it_writes():
    # `util::sub::helper()` is not `other::sub::helper`; with `fm` a file module (no scope of its own)
    # its `sub` is the innermost module in the id, which still fits.
    _nodes_, edges = _resolve({
        "lib.rs": (
            "pub mod util { pub mod sub { pub fn helper() {} } }"
            " pub mod other { pub mod sub { pub fn helper() {} pub fn only() {} } }"
            " pub fn go() { util::sub::helper(); } pub fn miss() { util::sub::only(); }"
        ),
        "fm.rs": "pub mod sub { pub fn lone() {} }",
        "use_fm.rs": "mod fm; pub fn via() { fm::sub::lone(); }",
    })
    calls = _edges(edges, "CALLS")
    assert ("~.fn.go()", "util.sub.fn.helper()") in calls
    assert not any(s == "~.fn.miss()" for s, _ in calls)
    assert ("~.fn.via()", "sub.fn.lone()") in calls


def test_a_root_imported_alone_reads_as_that_root():
    _nodes_, edges = _resolve({"lib.rs": "use crate as c; pub fn f() {} pub fn go() { c::f(); }"})
    assert ("~.fn.go()", "~.fn.f()") in _edges(edges, "CALLS")


def test_a_package_directory_named_module_is_not_read_as_a_module_scope():
    assert resolution._scope_parts("rust://p/crate/crates/module/lib.module") == (
        "rust://p/crate/crates/module/lib.module", "module", ())
    assert resolution._scope_parts("rust://p/crate/crates/module/lib.module/module/a.b") == (
        "rust://p/crate/crates/module/lib.module", "module", ("a", "b"))


def test_a_module_named_like_a_target_kind_stays_a_module():
    assert resolution._scope_parts("rust://demo/crate/crates/dep/lib.dep/module/lib.util") == (
        "rust://demo/crate/crates/dep/lib.dep", "dep", ("lib", "util"))
    assert resolution._scope_parts("rust://demo/crate/lib.p/module/lib.bar") == (
        "rust://demo/crate/lib.p", "p", ("lib", "bar"))


def test_a_workspace_crate_path_and_its_aliases_reach_that_crates_functions():
    # `dep::util::helper()` fits `dep`'s `util` module, not its `other::helper`; `use dep::util as u` and
    # `use dep as d` are project code (a workspace crate), not externs named `u::..` / `d::..`. A foreign
    # alias keeps its written placeholder name.
    _nodes_, edges = _resolve({
        "crates/dep/src/lib.rs": (
            "pub mod util { pub fn helper() {} } pub mod other { pub fn helper() {} pub fn stray() {} }"
            " pub fn top() {}"
        ),
        "crates/app/src/lib.rs": (
            "use dep::util as u; use dep as d; use serde::de as sd;"
            " pub fn a() { dep::util::helper(); } pub fn b() { dep::util::stray(); }"
            " pub fn c() { u::helper(); } pub fn e() { d::top(); } pub fn g() { sd::thing(); }"
        ),
    })
    app, dep = "rust://demo/crate/crates/app/lib.app", "rust://demo/crate/crates/dep/lib.dep"
    calls = _calls_by_id(edges)
    assert (f"{app}.fn.a()", f"{dep}/module/util.fn.helper()") in calls
    assert (f"{app}.fn.b()", "extern://rust/dep::util::stray") in calls
    assert (f"{app}.fn.c()", f"{dep}/module/util.fn.helper()") in calls
    assert (f"{app}.fn.e()", f"{dep}.fn.top()") in calls
    assert (f"{app}.fn.g()", "extern://rust/sd::thing") in calls


def test_a_path_from_a_crate_root_does_not_reach_into_another_parent_module():
    # `crate::util::helper()` / `dep::util::helper()` start at the crate root: `outer::util::helper` is
    # not them, though a relative `util::helper()` from inside `outer` would be. An absolute
    # `use ::dep::util as u` / `use ::dep as d` names the workspace crate `dep`.
    _nodes_, edges = _resolve({
        "crates/dep/src/lib.rs": "pub mod outer { pub mod util { pub fn helper() {} } } pub fn top() {}",
        "crates/app/src/lib.rs": (
            "use ::dep::util as u; use ::dep as d; pub mod outer { pub mod util { pub fn own() {} } }"
            " pub fn a() { crate::util::own(); } pub fn b() { dep::util::helper(); }"
            " pub fn c() { outer::util::own(); } pub fn e() { d::top(); } pub fn g() { dep::outer::util::helper(); }"
            " pub fn h() { u::helper(); }"
        ),
    })
    app, dep = "rust://demo/crate/crates/app/lib.app", "rust://demo/crate/crates/dep/lib.dep"
    calls = _calls_by_id(edges)
    assert not any(s == f"{app}.fn.a()" for s, _ in calls)
    assert (f"{app}.fn.b()", "extern://rust/dep::util::helper") in calls
    assert (f"{app}.fn.c()", f"{app}/module/outer.util.fn.own()") in calls
    assert (f"{app}.fn.e()", f"{dep}.fn.top()") in calls
    assert (f"{app}.fn.g()", f"{dep}/module/outer.util.fn.helper()") in calls
    assert (f"{app}.fn.h()", "extern://rust/dep::util::helper") in calls  # read as `dep::util`, not `u`


def test_a_calls_edge_carries_every_call_site_line_of_its_target():
    # #950: one edge per (caller, target), with the line of every call site's callee identifier --
    # a method name on a continuation line, a turbofish, and two call shapes of one target unioned.
    nodes, edges = _resolve({
        "lib.rs": (
            "pub struct S;\n"                                   # 1
            "impl S {\n"                                        # 2
            "    pub fn run(&self) -> i32 { 1 }\n"              # 3
            "}\n"                                               # 4
            "pub fn helper<T>() -> i32 { 1 }\n"                 # 5
            "pub fn caller(s: S) -> i32 {\n"                    # 6
            "    let a = helper::<u8>();\n"                     # 7
            "    let b = crate::helper::<u8>();\n"              # 8
            "    let c = s\n"                                   # 9
            "        .run();\n"                                 # 10
            "    a + b + c + helper::<u16>()\n"                 # 11
            "}\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert calls[("~.fn.caller(s)", "~.fn.helper()")]["lines"] == [7, 8, 11]
    assert calls[("~.fn.caller(s)", "~.struct.s.method.run()")]["lines"] == [10]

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


# -- lexical resolution across file modules (#860 review) --------------------------------------
# Once sibling file modules key their items apart, a same-named item in another module must not win a
# name tie by id order. Every case puts the wrong candidate in `a` (it sorts first).

def test_type_path_and_typed_receiver_bind_the_callers_own_module_type():
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub struct Cfg; impl Cfg { pub fn load(&self) -> i32 { 1 } pub fn new() -> Cfg { Cfg } }\n",
        "src/b.rs": (
            "pub struct Cfg; impl Cfg { pub fn load(&self) -> i32 { 2 } pub fn new() -> Cfg { Cfg } }\n"
            "pub fn by_path() { Cfg::new(); }\n"
            "pub fn by_receiver(c: Cfg) { c.load(); }\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("b.fn.by_path()", "b.struct.cfg.method.new()") in calls
    assert ("b.fn.by_receiver(cfg)", "b.struct.cfg.method.load()") in calls
    assert not any(dst.startswith("a.") for (_src, dst) in calls)
    assert ("b.fn.by_receiver(cfg)", "b.struct.cfg") in _edges(edges, "DEPENDS_ON")


def test_use_bound_and_qualified_names_bind_the_module_they_name():
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b; pub mod c;\n",
        "src/a.rs": "pub struct Cfg; impl Cfg { pub fn new() -> Cfg { Cfg } } pub fn helper() {}\n",
        "src/b.rs": "pub struct Cfg; impl Cfg { pub fn new() -> Cfg { Cfg } } pub fn helper() {}\n",
        "src/c.rs": (
            "use crate::b::{helper, Cfg};\n"
            "pub fn imported() { helper(); Cfg::new(); }\n"
            "pub fn qualified() { crate::b::Cfg::new(); super::b::helper(); }\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert {("c.fn.imported()", "b.fn.helper()"), ("c.fn.imported()", "b.struct.cfg.method.new()"),
            ("c.fn.qualified()", "b.struct.cfg.method.new()"), ("c.fn.qualified()", "b.fn.helper()")} <= set(calls)
    assert not any(src.startswith("c.") and dst.startswith("a.") for (src, dst) in calls)


def test_relative_module_path_call_reads_from_the_callers_module():
    # `child::f()` in `b` is `b::child::f`, never the same-named `a::child::f`; `self::`/`super::` likewise.
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b; pub fn f() {}\n",
        "src/a.rs": "pub mod child; pub fn f() {}\n",
        "src/a/child.rs": "pub fn f() {}\n",
        "src/b.rs": "pub mod child; pub fn f() {} pub fn go() { child::f(); self::f(); super::f(); }\n",
        "src/b/child.rs": "pub fn f() {} pub fn up() { super::f(); super::super::a::f(); }\n",
    })
    calls = _edges(edges, "CALLS")
    assert {("b.fn.go()", "b.child.fn.f()"), ("b.fn.go()", "b.fn.f()"), ("b.fn.go()", "~.fn.f()"),
            ("b.child.fn.up()", "b.fn.f()"), ("b.child.fn.up()", "a.fn.f()")} == {
        c for c in calls if c[0] in ("b.fn.go()", "b.child.fn.up()")}


def test_impl_method_body_reads_names_from_the_impl_blocks_module():
    # `impl A` lives in `b` while `A` is `a`'s: the method stays `a::A`'s, its body's `helper()` is `b`'s.
    files = {
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub struct A; pub fn helper() {}\n",
        "src/b.rs": "use crate::a::A; pub fn helper() {} impl A { pub fn run(&self) { helper(); } }\n",
    }
    nodes, edges = _resolve(files)
    assert ("a.struct.a", "a.struct.a.method.run()") in _edges(edges, "HAS_METHOD")
    assert ("a.struct.a.method.run()", "b.fn.helper()") in _edges(edges, "CALLS")
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    assert f"{_ROOT_CRATE}/module/a.struct.a.method.run()" in {
        loc.id for loc in resolution.callable_locations(raw, _PROJ)}


def test_qualified_impl_target_beats_a_same_named_local_type():
    # `impl crate::a::Cfg` in `b` (which has its own `Cfg`) extends `a`'s; a bare `impl Cfg` stays `b`'s.
    files = {
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub struct Cfg;\n",
        "src/b.rs": "pub struct Cfg; impl crate::a::Cfg { pub fn ext(&self) {} } impl Cfg { pub fn own(&self) {} }\n",
    }
    nodes, edges = _resolve(files)
    has = _edges(edges, "HAS_METHOD")
    assert ("a.struct.cfg", "a.struct.cfg.method.ext()") in has
    assert ("b.struct.cfg", "b.struct.cfg.method.own()") in has
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    locs = {loc.id for loc in resolution.callable_locations(raw, _PROJ)}
    assert {f"{_ROOT_CRATE}/module/a.struct.cfg.method.ext()", f"{_ROOT_CRATE}/module/b.struct.cfg.method.own()"} <= locs


def test_glob_import_of_the_parent_reaches_its_items():
    # `mod tests { use super::*; }` sees its parent's `helper`, not a sibling module's.
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub fn helper() {}\n",
        "src/b.rs": "pub fn helper() {} mod tests { use super::*; fn t() { helper(); } }\n",
    })
    assert ("b.tests.fn.t()", "b.fn.helper()") in _edges(edges, "CALLS")


# -- a written path resolves by that path (#860 review, round 2) ---------------------------------
# Only a BARE name prefers the caller's module. Each case writes the path to `a` from `b`, which defines
# a same-named item of its own (the wrong candidate the caller-module preference would pick).

def test_a_field_typed_receiver_reads_the_field_type_from_its_declaring_type_scope():
    # `a::Cfg.child: Child` names `c::Child` (through `a`'s `use`). `impl crate::a::Cfg` sits in `b`, which
    # has its own `Child`: `self.child.load()` is `c`'s, while a parameter written in `b` is `b`'s.
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b; pub mod c;\n",
        "src/a.rs": "use crate::c::Child; pub struct Cfg { pub child: Child }\n",
        "src/b.rs": (
            "pub struct Child; impl Child { pub fn load(&self) {} }\n"
            "impl crate::a::Cfg {\n"
            "    pub fn go(&self) { self.child.load(); }\n"
            "    pub fn by_param(&self, other: Child) { other.load(); }\n"
            "}\n"
        ),
        "src/c.rs": "pub struct Child; impl Child { pub fn load(&self) {} }\n",
    })
    calls = _edges(edges, "CALLS")
    assert ("a.struct.cfg.method.go()", "c.struct.child.method.load()") in calls
    assert ("a.struct.cfg.method.go()", "b.struct.child.method.load()") not in calls
    assert ("a.struct.cfg.method.by_param(child)", "b.struct.child.method.load()") in calls


def test_a_self_field_receiver_shadowed_by_a_parameter_reads_the_field_type_where_its_struct_declares_it():
    # The parameter `child` shadows the field's name and both write `Child`: `self.child.load()` still
    # reads `Child` where `a::Cfg` declares it (`c`'s), the bare `child.load()` where the method does (`b`'s).
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b; pub mod c;\n",
        "src/a.rs": "use crate::c::Child; pub struct Cfg { pub child: Child }\n",
        "src/b.rs": (
            "pub struct Child; impl Child { pub fn load(&self) {} }\n"
            "impl crate::a::Cfg {\n"
            "    pub fn both(&self, child: Child) {\n"
            "        self.child.load();\n"
            "        child.load();\n"
            "    }\n"
            "}\n"
        ),
        "src/c.rs": "pub struct Child; impl Child { pub fn load(&self) {} }\n",
    })
    calls = _edges(edges, "CALLS")
    caller = "a.struct.cfg.method.both(child)"
    assert {to: props["lines"] for (fr, to), props in calls.items() if fr == caller} == {
        "c.struct.child.method.load()": [4],
        "b.struct.child.method.load()": [5],
    }


def test_a_qualified_trait_path_binds_implements_and_extends_to_the_trait_it_names():
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub trait T {}\n",
        "src/b.rs": (
            "pub trait T {}\n"
            "pub struct X; impl crate::a::T for X {}\n"
            "pub struct Y; impl T for Y {}\n"
            "pub trait D: crate::a::T {}\n"
            "pub trait E: T {}\n"
        ),
    })
    implements, extends = _edges(edges, "IMPLEMENTS"), _edges(edges, "EXTENDS")
    assert {("b.struct.x", "a.trait.t"), ("b.struct.y", "b.trait.t")} <= set(implements)
    assert ("b.struct.x", "b.trait.t") not in implements
    assert {("b.trait.d", "a.trait.t"), ("b.trait.e", "b.trait.t")} <= set(extends)
    assert ("b.trait.d", "b.trait.t") not in extends


def test_a_qualified_receiver_type_calls_the_method_of_the_type_it_names():
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub struct Cfg; impl Cfg { pub fn load(&self) {} }\n",
        "src/b.rs": (
            "pub struct Cfg; impl Cfg { pub fn load(&self) {} }\n"
            "pub fn go(c: crate::a::Cfg) { c.load(); }\n"
            "pub fn own(c: Cfg) { c.load(); }\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("b.fn.go(crate::a::cfg)", "a.struct.cfg.method.load()") in calls
    assert ("b.fn.go(crate::a::cfg)", "b.struct.cfg.method.load()") not in calls
    assert ("b.fn.own(cfg)", "b.struct.cfg.method.load()") in calls


def test_a_qualified_type_reference_depends_on_the_type_it_names():
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub struct Cfg;\n",
        "src/b.rs": (
            "pub struct Cfg;\n"
            "pub fn param(c: crate::a::Cfg) {}\n"
            "pub struct Holder { pub c: super::a::Cfg, pub own: Cfg }\n"
            "pub type Alias = crate::a::Cfg;\n"
        ),
    })
    deps = _edges(edges, "DEPENDS_ON")
    assert ("b.fn.param(crate::a::cfg)", "a.struct.cfg") in deps
    assert ("b.struct.holder.field.c", "a.struct.cfg") in deps
    assert ("b.struct.holder.field.own", "b.struct.cfg") in deps
    assert ("b.type.alias", "a.struct.cfg") in deps
    assert not any(src in ("b.fn.param(crate::a::cfg)", "b.struct.holder.field.c", "b.type.alias")
                   and dst == "b.struct.cfg" for (src, dst) in deps)


def test_a_path_written_into_std_names_no_project_type():
    # `std::fmt::Result` / `fmt::Result` under `use std::fmt` is std's, never the project's own `Result`
    # (nor another module's); `thread::Builder::new()` is std's, not a project `Builder::new`.
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod b;\n",
        "src/a.rs": "pub type Result<T> = std::result::Result<T, ()>;\npub struct Builder; impl Builder { pub fn new() -> Builder { Builder } }\n",
        "src/b.rs": (
            "use std::fmt; use std::thread;\n"
            "pub fn direct() -> std::fmt::Result { Ok(()) }\n"
            "pub fn imported() -> fmt::Result { Ok(()) }\n"
            "pub fn spawn() { thread::Builder::new(); }\n"
            "pub fn own() -> crate::a::Result<()> { Ok(()) }\n"
        ),
    })
    deps, calls = _edges(edges, "DEPENDS_ON"), _edges(edges, "CALLS")
    assert not any(src in ("b.fn.direct()", "b.fn.imported()") for (src, _dst) in deps)
    assert ("b.fn.own()", "a.type.result`1") in deps
    assert ("b.fn.spawn()", "a.struct.builder.method.new()") not in calls


def test_an_alias_target_reads_its_declaring_scopes_imports():
    # `use crate::z::Cfg; type Pool = Cfg;` names z's Cfg, though `a`'s sorts first: the alias depends on
    # it and a call through the alias reaches its method.
    _nodes_, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod p; pub mod z;\n",
        "src/a.rs": "pub struct Cfg; impl Cfg { pub fn new() -> Cfg { Cfg } }\n",
        "src/z.rs": "pub struct Cfg; impl Cfg { pub fn new() -> Cfg { Cfg } }\n",
        "src/p.rs": "use crate::z::Cfg;\npub type Pool = Cfg;\npub fn make() { Pool::new(); }\n",
    })
    deps, calls = _edges(edges, "DEPENDS_ON"), _edges(edges, "CALLS")
    assert ("p.type.pool", "z.struct.cfg") in deps
    assert ("p.type.pool", "a.struct.cfg") not in deps
    assert ("p.fn.make()", "z.struct.cfg.method.new()") in calls
    assert ("p.fn.make()", "a.struct.cfg.method.new()") not in calls


def test_a_call_through_a_path_attribute_module_reaches_its_file():
    # `#[path = "actual.rs"] mod logical;`: the file's items keep their path-derived ids (`actual`), and
    # `logical::f()` reaches them -- not a same-named `f` elsewhere, and not dropped.
    files = {
        "src/lib.rs": '#[path = "actual.rs"]\npub mod logical;\npub mod other;\npub fn go() { logical::f(); }\n',
        "src/actual.rs": "pub fn f() {}\n",
        "src/other.rs": "pub fn f() {}\n",
    }
    _nodes_, edges = _resolve(files)
    calls = _edges(edges, "CALLS")
    assert ("~.fn.go()", "actual.fn.f()") in calls
    assert ("~.fn.go()", "other.fn.f()") not in calls
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    assert f"{_ROOT_CRATE}/module/actual.fn.f()" in {loc.id for loc in resolution.callable_locations(raw, _PROJ)}


@pytest.mark.parametrize("imports,receiver", [
    ("use super::Request;", "Request"),
    ("use super::Request as Input;", "Input"),
    ("", "super::Request"),
    ("use crate::z::Request;", "Request"),
    ("", "crate::z::Request"),
])
def test_path_module_reads_its_declared_parent(imports, receiver):
    # wire.rs is z::logical. Reading super from the physical path picks a's unrelated Request.
    files = {
        "src/lib.rs": "pub mod a; pub mod z;",
        "src/a.rs": "pub struct Request; impl Request { pub fn read(&self) -> u8 { 1 } }",
        "src/z.rs": ('pub struct Request; impl Request { pub fn read(&self) -> u8 { 2 } }\n'
                     '#[path = "wire.rs"] pub mod logical;'),
        "src/wire.rs": f"{imports}\npub fn load(q: &{receiver}) -> u8 {{\n    q.read()\n}}",
    }
    _, edges = _resolve(files)
    caller = f"wire.fn.load(&{receiver.lower()})"
    assert {dst: props["lines"] for (src, dst), props in _edges(edges, "CALLS").items() if src == caller} == {
        "z.struct.request.method.read()": [3],
    }
    assert {dst for src, dst in _edges(edges, "DEPENDS_ON") if src == caller} == {"z.struct.request"}


def test_path_module_does_not_guess_between_conditional_imports():
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod z;",
        "src/a.rs": "pub struct Request; impl Request { pub fn read(&self) {} }",
        "src/z.rs": ('pub struct Request; impl Request { pub fn read(&self) {} }\n'
                     '#[path = "wire.rs"] pub mod logical;'),
        "src/wire.rs": """
            #[cfg(unix)] use super::Request;
            #[cfg(not(unix))] use crate::a::Request;
            pub fn load(q: &Request) { q.read(); }
        """,
    })
    assert not _edges(edges, "CALLS")
    assert not _edges(edges, "DEPENDS_ON")
    assert _nodes(nodes, "Function")["load"].properties["unresolved_calls"] == 1


def test_path_parent_fields_and_inline_modules():
    _, edges = _resolve({
        "src/lib.rs": """
            pub mod z;
            pub struct Request;
            impl Request { pub fn read(&self) {} pub fn other(&self) {} }
        """,
        "src/z.rs": """
            pub struct Request;
            impl Request { pub fn read(&self) {} }
            #[path = "wire.rs"] pub mod logical;
        """,
        "src/wire.rs": """
            use super::Request;
            pub struct Holder { q: Request }
            impl Holder { pub fn load(&self) { self.q.read(); } }
            mod inner { pub fn load(q: &super::super::Request) { q.read(); } }
            #[cfg(test)] pub fn missing(q: &Request) { q.other(); }
        """,
    })
    assert set(_edges(edges, "CALLS")) == {
        ("wire.struct.holder.method.load()", "z.struct.request.method.read()"),
        ("wire.inner.fn.load(&super::super::request)", "z.struct.request.method.read()"),
    }
    assert {dst for _, dst in _edges(edges, "DEPENDS_ON")} == {"z.struct.request"}


def test_path_module_leaves_other_relative_paths_to_normal_lookup():
    _, edges = _resolve({
        "src/lib.rs": 'pub struct Root; impl Root { pub fn root(&self) {} } pub mod z;',
        "src/z.rs": '#[path = "wire.rs"] pub mod logical;',
        "src/wire.rs": """
            pub struct Local;
            impl Local { pub fn local(&self) {} }
            pub mod inner { pub fn call(q: &super::Local) { q.local(); } }
            pub fn up(q: &super::super::Root) { q.root(); }
        """,
    })
    assert {dst for _, dst in _edges(edges, "CALLS")} == {
        "wire.struct.local.method.local()", "~.struct.root.method.root()",
    }


@pytest.mark.parametrize("argument", ["Request", "super::Request"])
def test_path_parent_type_argument_preserves_wrapper_method(argument):
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod z;",
        "src/z.rs": 'pub struct Request; #[path = "wire.rs"] pub mod logical;',
        "src/wire.rs": f"use super::Request; pub fn size(q: &Vec<{argument}>) -> usize {{ q.len() }}",
    })
    assert {dst for _, dst in _edges(edges, "CALLS")} == {"extern://rust/Vec::len"}
    assert {dst for _, dst in _edges(edges, "DEPENDS_ON")} == {"z.struct.request"}
    assert _nodes(nodes, "Function")["size"].properties["unresolved_calls"] == 0


@pytest.mark.parametrize("imports,qualifier", [
    ("", "super::Alias"),
    ("use super::Alias;", "Alias"),
    ("use super::Alias as Input;", "Input"),
])
def test_path_parent_qualifier_uses_one_binding_for_alias_and_method(imports, qualifier):
    _, edges = _resolve({
        "src/lib.rs": """
            pub mod z;
            pub struct Physical;
            impl Physical { pub fn new() {} }
            pub type Alias = Physical;
        """,
        "src/z.rs": """
            pub struct Logical;
            impl Logical { pub fn new() {} }
            pub type Alias = Logical;
            #[path = "wire.rs"] pub mod child;
        """,
        "src/wire.rs": f"{imports} pub fn load() {{ {qualifier}::new(); }}",
    })
    assert set(_edges(edges, "CALLS")) == {("wire.fn.load()", "z.struct.logical.method.new()")}
    assert {dst for src, dst in _edges(edges, "DEPENDS_ON") if src == "wire.fn.load()"} == {"z.type.alias"}


def test_path_parent_qualifier_abstains_between_loaders():
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod z;",
        "src/a.rs": 'pub struct A; impl A { pub fn new() {} } pub type Alias = A; #[path = "wire.rs"] mod child;',
        "src/z.rs": 'pub struct Z; impl Z { pub fn new() {} } pub type Alias = Z; #[path = "wire.rs"] mod child;',
        "src/wire.rs": "pub fn load() { super::Alias::new(); }",
    })
    assert not _edges(edges, "CALLS")
    assert not any(src == "wire.fn.load()" for src, _ in _edges(edges, "DEPENDS_ON"))
    assert _nodes(nodes, "Function")["load"].properties["unresolved_calls"] == 1


def test_path_parent_qualifier_distinguishes_module_and_missing_method():
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod z; pub struct Request; impl Request { pub fn new() {} pub fn other(&self) {} }",
        "src/z.rs": """
            pub struct Request;
            pub mod tools { pub fn make() {} }
            #[path = "wire.rs"] pub mod child;
        """,
        "src/wire.rs": "pub fn load(q: &super::Request) { super::tools::make(); super::Request::new(); q.other(); }",
    })
    assert set(_edges(edges, "CALLS")) == {("wire.fn.load(&super::request)", "z.tools.fn.make()")}
    caller = _nodes(nodes, "Function")["load"]
    assert caller.properties["unresolved_calls"] == 2
    assert {"Request::new", "Request::other"} <= set(caller.properties["_resolution_refs"])


@pytest.mark.parametrize("parent,child", [
    # a parent re-export binds like the `crate::z::Request` spelling
    ("pub use crate::a::Request;", "use super::Request; pub fn load(q: &Request) { q.read(); }"),
    # a parent-bound wrapper without the method still derefs to its argument
    ("pub struct Wrapper<T>(T); pub use crate::a::Request;",
     "use super::{Wrapper, Request}; pub fn load(q: &Wrapper<Request>) { q.read(); }"),
])
def test_path_parent_binding_keeps_what_the_crate_spelling_resolves(parent, child):
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod a; pub mod z;",
        "src/a.rs": "pub struct Request; impl Request { pub fn read(&self) {} }",
        "src/z.rs": f'{parent}\n#[path = "wire.rs"] pub mod logical;',
        "src/wire.rs": child,
    })
    assert {dst for _, dst in _edges(edges, "CALLS")} == {"a.struct.request.method.read()"}
    assert _nodes(nodes, "Function")["load"].properties["unresolved_calls"] == 0


@pytest.mark.parametrize("imports,receiver", [
    ("use super::types;", "types::Request"),
    ("", "super::types::Request"),
])
def test_path_parent_module_path_reads_the_declaring_module(imports, receiver):
    # the crate root's Request is what reading `super` from wire.rs's physical path would find
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod z; pub mod types { pub struct Request; impl Request { pub fn read(&self) {} } }",
        "src/z.rs": ('pub mod types { pub struct Request; impl Request { pub fn read(&self) {} } }\n'
                     '#[path = "wire.rs"] pub mod logical;'),
        "src/wire.rs": f"{imports} pub fn load(q: &{receiver}) {{ q.read(); }}",
    })
    assert {dst for _, dst in _edges(edges, "CALLS")} == {"z.types.struct.request.method.read()"}
    assert {dst for _, dst in _edges(edges, "DEPENDS_ON")} == {"z.types.struct.request"}
    assert _nodes(nodes, "Function")["load"].properties["unresolved_calls"] == 0


def test_path_parent_alias_owner_reads_the_declaring_module():
    _, edges = _resolve({
        "src/lib.rs": "pub mod z; pub struct Request; impl Request { pub fn new() {} pub fn read(&self) {} }",
        "src/z.rs": ('pub struct Request; impl Request { pub fn new() {} pub fn read(&self) {} }\n'
                     '#[path = "wire.rs"] pub mod child;'),
        "src/wire.rs": ("pub type Input = super::Request;\n"
                        "pub fn make() { Input::new(); } pub fn load(q: &Input) { q.read(); }"),
    })
    assert set(_edges(edges, "CALLS")) == {
        ("wire.fn.make()", "z.struct.request.method.new()"),
        ("wire.fn.load(&input)", "z.struct.request.method.read()"),
    }


def test_path_parent_renamed_import_names_the_type_it_means():
    _, edges = _resolve({
        "src/lib.rs": "pub mod z;",
        "src/z.rs": '#[path = "wire.rs"] pub mod child;',
        "src/wire.rs": "use super::Request as Input; pub fn load(q: &Input) { q.read(); }",
    })
    assert {dst for _, dst in _edges(edges, "CALLS")} == {"extern://rust/Request::read"}


def test_path_parent_module_qualifier_ignores_unrelated_same_named_type():
    _, edges = _resolve({
        "src/lib.rs": "pub mod z; pub struct tools;",
        "src/z.rs": 'pub mod tools { pub fn make() {} } #[path = "wire.rs"] pub mod child;',
        "src/wire.rs": "pub fn load() { super::tools::make(); }",
    })
    assert set(_edges(edges, "CALLS")) == {("wire.fn.load()", "z.tools.fn.make()")}


def test_path_parent_alias_target_reads_the_declaring_module():
    _, edges = _resolve({
        "src/lib.rs": "pub mod z; pub struct Request;",
        "src/z.rs": 'pub struct Request; #[path = "wire.rs"] pub mod child;',
        "src/wire.rs": "pub type Input = super::Request;",
    })
    assert {dst for src, dst in _edges(edges, "DEPENDS_ON") if src == "wire.type.input"} == {"z.struct.request"}


def test_path_parent_receiver_missing_method_skips_foreign_stubs():
    # z's Request lacks `read`; the stub `impl Read for dep::Request` shares only the leaf name.
    nodes, edges = _resolve({
        "src/lib.rs": "pub mod z; pub trait Read { fn read(&self); } impl Read for dep::Request { fn read(&self) {} }",
        "src/z.rs": 'pub struct Request;\n#[path = "wire.rs"] pub mod logical;',
        "src/wire.rs": "use super::Request as Input; pub fn load(q: &Input) { q.read(); }",
    })
    assert not any(src.startswith("wire.") for src, _ in _edges(edges, "CALLS"))
    caller = _nodes(nodes, "Function")["load"]
    assert caller.properties["unresolved_calls"] == 1
    assert "Request::read" in caller.properties["_resolution_refs"]


def test_callables_carry_their_test_role():
    nodes, _ = _resolve({"lib.rs": """
        pub struct Store;
        impl Store { pub fn get(&self) {} #[cfg(test)] fn peek(&self) {} }
        #[cfg(test)]
        mod checks { fn fixture() {} #[test] fn it_reads() {} }
    """})
    roles = {n.properties["name"]: n.properties["test_role"] for n in nodes if n.label in ("Function", "Method")}
    # None, not an absent key: the writer merges properties, so only a null clears a role a resync drops.
    assert roles == {"get": None, "peek": "support", "fixture": "support", "it_reads": "test"}


@pytest.mark.parametrize(("one", "other", "role"), [
    ("#[cfg(test)]", "#[cfg(not(test))]", None),  # a test double beside the real function
    ("#[test]", "#[cfg(not(test))]", "test"),  # the test runner calls it, whatever else shares its node
    ("#[test]", "#[cfg(test)]", "test"),
    ("#[cfg(all(test, unix))]", "#[cfg(all(test, windows))]", "support"),
])
def test_definitions_sharing_a_node_share_one_test_role(one, other, role):
    for first, second in ((one, other), (other, one)):
        nodes, _ = _resolve({"lib.rs": f"{first} fn now() {{}}\n{second} fn now() {{}}"})
        assert [n.properties["test_role"] for n in nodes if n.label == "Function"] == [role]


def test_a_function_inside_a_macro_call_is_a_node_under_the_enclosing_one():
    nodes, edges = _resolve({
        "src/a.rs": """pub fn helper() {}
            pub fn register() { reg!(pub fn id(rt, args) { helper(); }); }
            pub struct S;
            impl S { pub fn m(&self) { reg!(fn inner() {}); } }""",
        "src/b.rs": "pub fn caller() { id(1, 2); }",
    })
    fns = {n.properties["name"]: n for n in nodes if n.label == "Function"}
    register, inner_id = fns["register"].key["id"], fns["id"].key["id"]
    assert inner_id == f"{register}.fn.id(,)"
    assert fns["id"].properties["qualified_name"].endswith("::register::id")
    assert "linkage_key" not in fns["id"].properties  # `pub` or not, no other crate can name it
    nested = {(e.from_label, e.from_key["id"], e.to_key["id"]) for e in edges if e.rel_type == "HAS_NESTED_FUNCTION"}
    assert ("Function", register, inner_id) in nested
    assert [x[0] for x in nested if x[2] == fns["inner"].key["id"]] == ["Method"]
    assert not [e for e in edges if e.rel_type == "HAS_FUNCTION" and e.to_key["id"] == inner_id]
    calls = {(e.from_key["id"], e.to_key["id"]) for e in edges if e.rel_type == "CALLS"}
    assert (inner_id, fns["helper"].key["id"]) in calls and (register, fns["helper"].key["id"]) not in calls
    assert not [c for c in calls if c[1] == inner_id]  # a local name: `id()` elsewhere is not it


def test_a_function_inside_a_macro_call_has_a_location_for_the_deep_pass():
    raw = parse_source(b"fn register() {\n    reg!(fn id() { x(); });\n}\n", "src/a.rs")
    locs = {loc.name: loc for loc in resolution.callable_locations([raw], _PROJ)}
    nodes, _ = _resolve({"src/a.rs": "fn register() {\n    reg!(fn id() { x(); });\n}\n"})
    assert {loc.id for loc in locs.values()} == {n.key["id"] for n in nodes if n.label == "Function"}
    assert locs["id"].called_names == {"x"} and locs["id"].source_range == ((1, 9), (1, 25))


def test_a_macro_function_calling_itself_does_not_bind_to_a_module_function():
    nodes, edges = _resolve({"src/a.rs": "pub fn f() {}\npub fn register() { reg!(fn f() { f(); }); }"})
    assert not [e for e in edges if e.rel_type == "CALLS"]


def test_a_macro_functions_call_of_a_name_its_enclosing_block_binds_is_left_unlinked():
    """The block's `helper` is the one meant, not the crate root's; it is not looked for."""
    for block in ("use crate::a::helper;", "use crate::a::{other as helper};", "fn helper() {}"):
        nodes, edges = _resolve({
            "src/lib.rs": f"""mod a;
                pub fn helper() {{}}
                pub fn free() {{}}
                pub fn outer() {{ {block} reg!(fn f() {{ helper(); free(); reg!(fn g() {{ helper(); }}); }}); }}""",
            "src/a.rs": "pub fn helper() {}\npub fn other() {}"})
        names = {n.key["id"]: n.properties["name"] for n in nodes if n.label == "Function"}
        calls = [(names[e.from_key["id"]], names[e.to_key["id"]]) for e in edges if e.rel_type == "CALLS"]
        assert calls == [("f", "free")], block


def test_only_names_visible_at_a_macro_function_keep_its_calls_from_the_module():
    def calls(body):
        nodes, edges = _resolve({"src/a.rs": f"fn helper() {{}}\nfn outer() {{ {body} }}"})
        return [e.to_key["id"].rsplit(".", 1)[-1] for e in edges if e.rel_type == "CALLS"]
    assert calls("reg!(fn helper() {} fn f() { helper(); });") == []  # one macro call's own two
    assert calls("fn helper() {} { reg!(fn f() { helper(); }); }") == []
    assert calls("{ fn helper() {} } reg!(fn f() { helper(); });") == ["helper()"]
    assert calls("{ reg!(fn helper() {}); } reg!(fn f() { helper(); });") == ["helper()"]
    # another macro call of the same block, or of one around it, may leave its function there
    assert calls("reg!(fn helper() {}); reg!(fn f() { helper(); });") == []
    assert calls("reg!(fn helper() {}); { reg!(fn f() { helper(); }) }") == []
    # two groups of one macro call are apart; a group sees what is around it
    assert calls("m!({ fn helper() {} } { fn f() { helper(); } });") == ["helper()"]
    assert calls("m!(fn helper() {} { fn f() { helper(); } });") == []


def test_a_block_use_says_which_of_several_functions_a_bare_call_means():
    def callee(body):
        nodes, edges = _resolve({
            "src/lib.rs": f"mod a;\npub fn helper() {{}}\npub fn outer() {{ {body} }}",
            "src/a.rs": "pub fn helper() {}\npub fn other() {}"})
        where = {n.key["id"]: n.properties["qualified_name"] for n in nodes if n.label == "Function"}
        return [where[e.to_key["id"]].split("::", 1)[1] for e in edges if e.rel_type == "CALLS"]
    assert callee("use crate::a::helper; helper();") == ["a::helper"]
    assert callee("use crate::a::helper; { helper(); }") == ["a::helper"]
    assert callee("{ use crate::a::helper; } helper();") == ["helper"]
    assert callee("use crate::a::other as helper; helper();") == []
    assert callee("use crate::a::helper; { #[cfg(all())] use crate::helper; helper(); }") == []  # either
    assert callee("use crate::a::helper; let helper = || (); helper();") == []
