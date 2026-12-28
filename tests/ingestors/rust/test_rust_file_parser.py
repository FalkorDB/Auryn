"""Unit tests for the Rust tree-sitter parser (no FalkorDB). Confirms the empirically-derived
grammar handling: use/const/static, the module tier (inline `mod {}` vs external `mod x;`, and
nesting), struct bodies (named + tuple + unit, field visibility, generics), enum variants
(unit/tuple/struct), trait supertraits + required/default methods, impl blocks (inherent + `impl
Trait for Type`), method receivers (`self`/`&self`/`&mut self` and no-self associated fns), and
call extraction of every shape (free / method / path, with the `foo::<T>()` turbofish unwrapped)."""

from __future__ import annotations

from auryn.ingestors.rust.file_parser import parse_source


def _parse(src: str, path: str = "T.rs"):
    return parse_source(src.encode(), path)


def test_uses_consts_and_module_kinds():
    rf = _parse(
        """
        use crate::model::Store;
        use std::collections::{HashMap, HashSet};
        pub const MAX: u32 = 10;
        static GREETING: &str = "hi";
        pub mod model { pub fn helper() -> u32 { 42 } }
        mod other;
        """
    )
    assert "crate::model::Store" in rf.uses
    assert "std::collections::HashMap" in rf.uses and "std::collections::HashSet" in rf.uses
    consts = {c.name: c for c in rf.consts}
    assert consts["MAX"].kind == "const" and consts["MAX"].type == "u32"
    assert consts["GREETING"].kind == "static"
    by_mod = {m.name: m for m in rf.modules}
    assert by_mod["model"].is_declaration is False and [f.name for f in by_mod["model"].functions] == ["helper"]
    assert by_mod["other"].is_declaration is True  # `mod other;` -- external file


def test_nested_use_groups_expand_to_full_paths():
    rf = _parse(
        """
        use {
            ::std::collections::{
                /* map imports */ hash_map::{self as maps, Entry, *},
                BTreeMap /* rename */ as
                    Map,
            },
            core::fmt::{self},
        };
        use ::{core::iter::empty};
        """
    )
    assert rf.uses == [
        "::std::collections::hash_map as maps",
        "::std::collections::hash_map::Entry",
        "::std::collections::hash_map::*",
        "::std::collections::BTreeMap as Map",
        "core::fmt",
        "::core::iter::empty",
    ]


def test_malformed_use_group_does_not_bind_recovered_names():
    rf = _parse("use std::{collections::{BTreeMap as Map, BTreeSet as}, fmt::Debug};")
    assert rf.uses == ["std::collections::BTreeMap as Map", "std::fmt::Debug"]


def test_use_group_with_missing_closing_brace_keeps_complete_alias():
    rf = _parse("use std::collections::{BTreeMap as Map;")
    assert rf.uses == ["std::collections::BTreeMap as Map"]


def test_struct_named_tuple_unit_and_field_visibility():
    rf = _parse(
        """
        pub struct Store<T> { pub items: Vec<String>, count: usize }
        struct Point(pub i32, i32);
        struct Unit;
        """
    )
    by_name = {t.name: t for t in rf.types}
    store = by_name["Store"]
    assert store.kind == "Struct" and store.visibility == "pub" and store.type_parameters == ["T"]
    fields = {f.name: f for f in store.fields}
    assert fields["items"].visibility == "pub" and fields["items"].type == "Vec<String>"
    assert fields["count"].visibility == "private" and fields["count"].type == "usize"
    point = by_name["Point"]  # tuple struct -> positional field names "0","1"
    assert [(f.name, f.type) for f in point.fields] == [("0", "i32"), ("1", "i32")]
    assert by_name["Unit"].fields == []


def test_enum_variants():
    rf = _parse(
        """
        pub enum Status {
            Active,
            Pending(u32, String),
            Named { label: String },
        }
        """
    )
    (e,) = rf.types
    assert e.kind == "Enum"
    variants = {v.name: v for v in e.variants}
    assert variants["Active"].kind == "unit"
    assert variants["Pending"].kind == "tuple" and [f.type for f in variants["Pending"].fields] == ["u32", "String"]
    assert variants["Named"].kind == "struct" and [f.name for f in variants["Named"].fields] == ["label"]


def test_impl_methods_self_kinds_and_associated():
    rf = _parse(
        """
        struct C;
        impl C {
            pub fn new() -> C { C }
            fn area(&self, factor: f64) -> f64 { 0.0 }
            fn consume(self) {}
            fn modify(&mut self) {}
        }
        """
    )
    (impl,) = rf.impls
    assert impl.type_name == "C" and impl.trait_name is None
    methods = {m.name: m for m in impl.methods}
    assert methods["new"].is_associated is True and methods["new"].self_kind is None and methods["new"].return_type == "C"
    assert methods["new"].visibility == "pub"
    assert methods["area"].is_associated is False and methods["area"].self_kind == "ref"
    assert [(p.name, p.type) for p in methods["area"].parameters] == [("factor", "f64")]
    assert methods["consume"].self_kind == "value"
    assert methods["modify"].self_kind == "mut_ref"


def test_explicitly_typed_self_receiver_excluded_from_parameters():
    # `self: Self` / `self: &Self` is a `parameter` in the grammar, not a `self_parameter` -- it
    # must still set self_kind and stay out of the parameter list (#884 review).
    rf = _parse(
        """
        struct C;
        impl C {
            fn by_value(self: Self) {}
            fn by_ref(self: &Self, factor: f64) {}
            fn by_mut(self: &mut Self) {}
        }
        """
    )
    (impl,) = rf.impls
    methods = {m.name: m for m in impl.methods}
    assert methods["by_value"].self_kind == "value" and methods["by_value"].parameters == []
    assert methods["by_value"].is_associated is False
    assert methods["by_ref"].self_kind == "ref"
    assert [(p.name, p.position) for p in methods["by_ref"].parameters] == [("factor", 0)]
    assert methods["by_mut"].self_kind == "mut_ref" and methods["by_mut"].parameters == []


def test_typed_self_receiver_with_lifetime_is_mut_ref():
    # a lifetime may sit between `&` and `mut`: `self: &'a mut Self` is still a mut_ref (#884 review)
    rf = _parse("struct C; impl C { fn change<'a>(self: &'a mut Self) {} }")
    (impl,) = rf.impls
    (change,) = impl.methods
    assert change.self_kind == "mut_ref" and change.parameters == []


def test_trait_supertraits_and_required_vs_default_methods():
    rf = _parse(
        """
        pub trait Shape: Named + Clone {
            fn area(&self) -> f64;
            fn describe(&self) -> String { String::from("x") }
        }
        """
    )
    (t,) = rf.types
    assert t.kind == "Interface" and t.supertraits == ["Named", "Clone"]
    methods = {m.name: m for m in t.trait_methods}
    assert methods["area"].has_body is False  # required (function_signature_item)
    assert methods["describe"].has_body is True  # default-bodied


def test_impl_trait_for_type():
    rf = _parse("impl Shape for Circle { fn area(&self) -> f64 { 1.0 } }")
    (impl,) = rf.impls
    assert impl.type_name == "Circle" and impl.trait_name == "Shape"
    assert [m.name for m in impl.methods] == ["area"]


def test_call_extraction_free_method_path_and_turbofish():
    rf = _parse(
        """
        fn m(store: &Store) {
            foo();
            self.tag();
            store.put(v);
            Store::new();
            other::helper();
            compute::<u32>();
        }
        """
    )
    (m,) = rf.functions
    calls = {(c.name, c.kind, c.receiver, c.qualifier) for c in m.calls}
    assert ("foo", "free", None, None) in calls
    assert ("tag", "method", "self", None) in calls
    assert ("put", "method", "store", None) in calls
    assert ("new", "path", None, "Store") in calls          # Type::assoc()
    assert ("helper", "path", None, "other") in calls        # mod::func()
    assert ("compute", "free", None, None) in calls          # foo::<T>() turbofish unwrapped


def test_call_arg_count_captured():
    # arg_count excludes the receiver (like parameters exclude `self`) and ignores comments; it is
    # part of the dedup key, so same-name unnameable-receiver calls of different arity both survive (#872).
    rf = _parse(
        """
        fn m(store: &Store) {
            store.put(1, "x");
            store.flush();
            take(a /* two */, b);
            chain().check();
            chain().check("x");
        }
        """
    )
    (m,) = rf.functions
    by_shape = {(c.name, c.arg_count) for c in m.calls}
    assert ("put", 2) in by_shape
    assert ("flush", 0) in by_shape
    assert ("take", 2) in by_shape  # the comment between args is not an argument
    assert ("check", 0) in by_shape and ("check", 1) in by_shape  # distinct shapes, both kept


def test_call_arg_count_ignores_argument_attributes():
    # an attribute on an argument is a named sibling of the expressions -- not an argument (#884 review)
    rf = _parse("fn m(x: &X) { x.check(#[allow(unused)] 1); }")
    (m,) = rf.functions
    assert {(c.name, c.arg_count) for c in m.calls} == {("check", 1)}


def test_nested_modules():
    rf = _parse("mod outer { mod inner { fn f() {} } fn g() {} }")
    (outer,) = rf.modules
    assert outer.name == "outer" and [f.name for f in outer.functions] == ["g"]
    (inner,) = outer.modules
    assert inner.name == "inner" and [f.name for f in inner.functions] == ["f"]


# -- doc comments (shared `doc` property via core.docstrings.leading_comment) ---------------
# tree-sitter-rust makes doc comments (`line_comment` for `///`/`//`, `block_comment` for
# `/** */`) and `#[...]` attributes (`attribute_item`) siblings of the item they decorate.


def test_function_doc_single_stacked_and_undocumented():
    rf = _parse(
        """
        /// New builds a Store.
        /// The returned Store is empty.
        pub fn new_store() -> u32 { 0 }
        fn undocumented() {}
        """
    )
    by_name = {f.name: f for f in rf.functions}
    assert by_name["new_store"].doc == "New builds a Store.\nThe returned Store is empty."
    assert by_name["undocumented"].doc == ""


def test_impl_method_doc():
    rf = _parse(
        """
        struct C;
        impl C {
            /// Put stores a value.
            pub fn put(&mut self, v: u32) {}
        }
        """
    )
    (impl,) = rf.impls
    (put,) = impl.methods
    assert put.doc == "Put stores a value."


def test_struct_doc():
    rf = _parse(
        """
        /// Store persists widgets.
        pub struct Store { items: u32 }
        """
    )
    (s,) = rf.types
    assert s.doc == "Store persists widgets."


def test_struct_doc_block_comment():
    rf = _parse(
        """
        /**
         * Widget is a drawable thing.
         */
        pub struct Widget;
        """
    )
    (w,) = rf.types
    assert w.doc == "Widget is a drawable thing."


def test_doc_above_attribute_is_captured():
    # The doc comment sits above the `#[derive(..)]` attribute (an `attribute_item` sibling that
    # stands between the comment and the struct); doc_of steps back over it.
    rf = _parse(
        """
        /// Docs above an attribute.
        #[derive(Debug, Clone)]
        pub struct Tagged { n: u32 }
        """
    )
    (t,) = rf.types
    assert t.name == "Tagged" and t.doc == "Docs above an attribute."


def test_enum_and_trait_doc():
    rf = _parse(
        """
        /// A status value.
        pub enum Status { Active }
        /// A drawable shape.
        pub trait Shape {
            /// Area of the shape.
            fn area(&self) -> f64;
        }
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Status"].doc == "A status value."
    shape = by_name["Shape"]
    assert shape.doc == "A drawable shape."
    (area,) = shape.trait_methods
    assert area.doc == "Area of the shape."  # doc on a trait required method


def test_blank_line_between_comment_and_decl_is_not_doc():
    # A `///` doc comment separated by a blank line does not attach. Exercises the newline-aware
    # gap check (tree-sitter-rust includes the trailing newline in a `///` node's span).
    rf = _parse(
        """
        /// This is a stray doc comment, not attached.

        pub fn loose() {}
        """
    )
    assert next(f for f in rf.functions if f.name == "loose").doc == ""


def test_macro_internal_calls_are_counted():
    # calls inside macros produce no CALLS edge (a macro body is a token tree) -- counted for #792
    rf = _parse('fn f() { let x = format!("{}", helper()); assert!(x.is_empty()); }')
    fn = {f.name: f for f in rf.functions}["f"]
    assert fn.unresolved_macro_calls == 2  # helper() + is_empty()


def test_macro_without_a_call_counts_zero():
    rf = _parse('fn f() { println!("hello"); let v = vec![1, 2, 3]; }')
    assert {f.name: f for f in rf.functions}["f"].unresolved_macro_calls == 0


def test_macro_internal_turbofish_call_is_counted():
    # a turbofish call inside a macro (`helper::<u32>()`) is still a call the engine can't see -- counted
    rf = _parse('fn f() { println!("{}", helper::<u32>()); }')
    assert {f.name: f for f in rf.functions}["f"].unresolved_macro_calls == 1


def test_macro_string_literal_parens_are_not_counted():
    # a `(` inside a macro's format/string literal is not a call -- it must not inflate the count
    rf = _parse('fn f() { println!("example: helper()"); }')
    assert {f.name: f for f in rf.functions}["f"].unresolved_macro_calls == 0


def test_macro_raw_string_does_not_hide_following_call():
    # a raw string `r#"..."#` may contain a bare `"`; it must not swallow a real call after it
    rf = _parse('fn f() { format!(r#"a" {} {}"#, helper(), other()); }')
    assert {f.name: f for f in rf.functions}["f"].unresolved_macro_calls == 2  # helper() + other()


def test_macro_raw_string_with_embedded_quote_counts_zero_when_callfree():
    rf = _parse('fn f() { println!(r#"value "{}" done"#); }')
    assert {f.name: f for f in rf.functions}["f"].unresolved_macro_calls == 0


def test_impl_type_path_captures_qualified_self_type():
    # #861: the written path of the impl's Self type, generics stripped; None when unqualified.
    rf = parse_source(
        b"pub trait Tr { fn go(&self); }\n"
        b"impl Tr for orx_tree::DynNode<'_, u32> { fn go(&self) {} }\n"
        b"impl Tr for Plain { fn go(&self) {} }\n",
        "a.rs",
    )
    by_name = {}
    for impl in rf.impls:
        by_name.setdefault(impl.type_name, impl)
    assert by_name["DynNode"].type_path == "orx_tree::DynNode"
    assert by_name["Plain"].type_path is None


def _roles(src: str) -> dict[str, str | None]:
    """{callable name: test_role} over every scope of a parsed file."""
    roles: dict[str, str | None] = {}

    def walk(scope) -> None:
        fns = [*scope.functions, *(m for i in scope.impls for m in i.methods),
               *(m for t in scope.types for m in t.trait_methods)]
        roles.update({f.name: f.test_role for f in fns})
        for module in scope.modules:
            walk(module)

    walk(_parse(src))
    return roles


def test_a_test_attribute_marks_the_function_whatever_its_name_or_module():
    # Rust names a test by its attribute alone: neither the name nor the module says "test" here.
    assert _roles(
        """
        fn production() {}
        mod cancelled {
            #[test] fn a_refused_commit_publishes_nothing() {}
            #[tokio::test(flavor = "multi_thread")] async fn waits_for_the_writer() {}
            #[test]
            // a comment between the attributes
            #[should_panic(expected = "full")]
            /// a doc comment after them
            fn overflows() {}
            #[rstest] fn takes_a_fixture() {}
            #[test_case(1; "one")] fn takes_a_case() {}
        }
        """
    ) == {"production": None, "a_refused_commit_publishes_nothing": "test", "waits_for_the_writer": "test",
          "overflows": "test", "takes_a_fixture": "test", "takes_a_case": "test"}


def test_an_attribute_belongs_to_the_item_right_after_it():
    assert _roles("#[test] fn first() {}\nfn second() {}\n#[inline] fn test_data() {}") == {
        "first": "test", "second": None, "test_data": None}


def test_code_compiled_only_for_tests_is_test_support():
    # Helpers, methods and nested modules under `#[cfg(test)]`, on a module, an impl, a trait or a function.
    assert _roles(
        """
        #[cfg(test)]
        mod checks {
            fn fixture() {}
            struct Probe;
            impl Probe { fn read(&self) {} }
            trait Ask { fn ask(&self); }
            mod deeper { fn nested() {} #[test] fn holds() {} }
        }
        #[cfg(test)] impl Store { fn peek(&self) {} }
        #[cfg(test)] trait Spy { fn spy(&self) {} }
        #[cfg(test)] fn only_in_tests() {}
        impl Store { fn get(&self) {} #[cfg(test)] fn reset(&self) {} }
        """
    ) == {"fixture": "support", "read": "support", "ask": "support", "nested": "support", "holds": "test",
          "peek": "support", "spy": "support", "only_in_tests": "support", "get": None, "reset": "support"}


def test_an_inner_cfg_test_covers_its_whole_file_or_module():
    assert _roles("#![cfg(test)]\nfn helper() {}\nmod a { fn deep() {} }") == {"helper": "support", "deep": "support"}
    assert _roles("mod a { #![cfg(test)] fn deep() {} }\nfn outside() {}") == {"deep": "support", "outside": None}
    # ...and inside the body of an impl, a trait or a function, for that item alone
    assert _roles("""
        impl Store { #![cfg(test)] fn peek(&self) {} }
        trait Spy { #![cfg(test)] fn spy(&self); }
        fn only_in_tests() { #![cfg(test)] work(); }
        impl Store { #![allow(dead_code)] fn get(&self) {} }
        fn work() { #![cfg(not(test))] }
    """) == {"peek": "support", "spy": "support", "only_in_tests": "support", "get": None, "work": None}


def test_only_a_cfg_that_requires_test_makes_test_support():
    # `any(test, ...)` and `not(test)` also build outside tests: that code is production code.
    assert _roles(
        """
        #[cfg(all(unix, test))] fn all_of() {}
        #[cfg(any(all(test, unix), all(test, windows)))] fn each_way() {}
        #[cfg(any(test, feature = "bench"))] fn shared() {}
        #[cfg(not(test))] fn release() {}
        #[cfg(all(unix, not(test)))] fn unix_release() {}
        #[cfg(any())] fn never() {}
        #[cfg(not(not(test)))] fn twice_negated() {}
        #[cfg(not(any(not(test), windows)))] fn neither() {}
        #[cfg(not(all(test, unix)))] fn not_both() {}
        #[cfg(not(all(not(test), unix)))] fn release_elsewhere() {}
        #[cfg(feature = "test")] fn a_feature() {}
        #[cfg(target_os = "test", unix)] fn malformed() {}
        #[cfg_attr(test, derive(Debug))] fn conditional_attribute() {}
        """
    ) == {"all_of": "support", "each_way": "support", "shared": None, "release": None, "unix_release": None,
          "never": None, "twice_negated": "support", "neither": "support", "not_both": None,
          "release_elsewhere": None, "a_feature": None, "malformed": None, "conditional_attribute": None}


def test_a_cfg_nested_past_any_real_code_is_not_read():
    # Regression: the predicate was read to any depth, so a generated one overflowed the stack.
    assert _roles(f"#[cfg({'all(' * 5000}test{')' * 5000})] fn f() {{}}") == {"f": None}


_REGISTER = """pub fn register(funcs: &mut Functions) {
    cypher_fn!(funcs, "labels",
        args: [Type::union([Type::Node])],
        /// The labels.
        #[inline]
        fn labels(runtime, args) {
            check!(args.len());
            helper(1)
        }
    );
    cypher_fn!(funcs, "sin", fn sin(_, args) { Ok(1) });
    log!(outer_call());
}
"""


def test_a_function_inside_a_macro_call_is_kept_on_the_enclosing_function():
    (register,) = _parse(_REGISTER).functions  # not a function of the module
    labels, sin = register.macro_functions
    assert (labels.name, labels.line_start, labels.line_end, labels.doc) == ("labels", 6, 9, "The labels.")
    assert (sin.name, sin.line_start, sin.line_end) == ("sin", 11, 11)
    assert [(p.name, p.type) for p in labels.parameters] == [("runtime", ""), ("args", "")]
    assert labels.source.startswith("fn labels(runtime, args) {") and labels.source.endswith("}")
    assert labels.source_range == ((5, 8), (8, 9))
    # each call site counts for the function it is in
    assert [(c.name, c.lines) for c in labels.calls] == [("helper", [8])] and register.calls == []
    assert labels.unresolved_macro_calls == 1  # args.len()
    assert register.unresolved_macro_calls == 2  # Type::union(), outer_call()


def test_a_function_inside_a_macro_call_keeps_its_signature_and_its_own_macro_functions():
    rf = _parse("""impl S { fn m(&self) {
        reg!({ pub(crate) async unsafe fn a<T: Into<u8>>(x: &T) -> Vec<T> where T: Copy { reg!(fn b() {}); } });
    } }""")
    (a,) = rf.impls[0].methods[0].macro_functions
    assert (a.visibility, a.modifiers, a.return_type, a.type_parameters) == (
        "pub(crate)", ["async", "unsafe"], "Vec<T>", ["T"])
    assert [f.name for f in a.macro_functions] == ["b"]


def test_what_only_looks_like_a_function_in_a_macro_call_gets_no_node():
    for args in (
        "m!(fn(u8) -> u8)", 'm!("fn f() {}")', "m!(/* fn f() {} */ 1)", "m!(fn f();)", "m!(fn $name() {})",
        "m!(impl T for S { fn f() {} })", "m!(trait T { fn f() {} })", "m!(fn f(&self) {})",
        "m!(fn f() { a => => b })",                                      # the macro's own syntax, not Rust
        "quote! { fn f() {} }", "syn::parse_quote!(fn f() {})", "m!(quote! { fn f() {} })",  # generated code
        "m!(quote! /* c */ { fn f() {} })", "m!(quote /* c */ ! { fn f() {} })",
    ):
        (outer,) = _parse(f"fn outer() {{ {args}; }}").functions
        assert outer.macro_functions == [], args


def test_a_macro_functions_signature_may_hold_comments_and_function_types():
    for item in ("fn/* c */ inner() {}", "fn /* c */ inner() {}", "fn // c\n inner() {}",
                 "fn inner() -> fn() { f }", "fn inner() -> Box<dyn Fn(fn(u8) -> u8)> { f }"):
        (outer,) = _parse(f"fn outer() {{ m!({item}); }}").functions
        assert [f.name for f in outer.macro_functions] == ["inner"], item
    (outer,) = _parse("fn outer() { m!(fn a(); fn b() {}); }").functions  # `a` has no body: `b`'s is not its
    assert [f.name for f in outer.macro_functions] == ["b"]


def test_macro_functions_of_one_name_in_one_function_get_no_node():
    """One id could not tell them apart, nor credit each with its own coverage."""
    (outer,) = _parse("fn outer() { { m!(fn run() { a(); }); } { m!(fn run() { b(); }); } m!(fn c() {}); }").functions
    assert [f.name for f in outer.macro_functions] == ["c"]
    assert outer.unresolved_macro_calls == 4  # run(), a(), run(), b(): the enclosing function's, as before
    (outer,) = _parse("fn outer() { m!(fn Run() {}); m!(fn run() {}); }").functions  # an id has no case
    assert outer.macro_functions == []
