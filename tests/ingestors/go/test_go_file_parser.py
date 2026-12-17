"""Unit tests for the Go tree-sitter parser (no FalkorDB). Confirms the empirically-derived
grammar handling: package clause, imports (incl. aliased), struct fields + embedding (anonymous
fields, incl. `*T`), interface method specs + embedded interfaces, functions (return types,
params, multi-name params, variadic), methods with pointer/value receivers, type aliases and
named types, consts (single + block), typed package-level vars, and call/construction extraction
(bare, selector with receiver, `new(T)`, composite literals)."""

from __future__ import annotations

from auryn.ingestors.go.file_parser import parse_source


def _parse(src: str, path: str = "t.go"):
    return parse_source(src.encode(), path)


def test_package_and_imports():
    rf = _parse(
        """
        package store

        import (
            "fmt"
            m "example.com/acme/proj/model"
        )
        import "errors"
        """
    )
    assert rf.package == "store"
    by_path = {i.path: i for i in rf.imports}
    assert by_path["fmt"].alias is None
    assert by_path["errors"].alias is None
    assert by_path["example.com/acme/proj/model"].alias == "m"


def test_dot_and_blank_imports_bind_no_alias():
    rf = _parse(
        """
        package p

        import (
            . "strings"
            _ "embed"
            "fmt"
        )
        """
    )
    by_path = {i.path: i for i in rf.imports}
    assert (by_path["strings"].alias, by_path["strings"].is_dot, by_path["strings"].is_blank) == (None, True, False)
    assert (by_path["embed"].alias, by_path["embed"].is_dot, by_path["embed"].is_blank) == (None, False, True)
    assert (by_path["fmt"].is_dot, by_path["fmt"].is_blank) == (False, False)


def test_struct_fields_and_embedding():
    rf = _parse(
        """
        package p
        type Store struct {
            Base
            *Mixin
            items []string
            model m.Model
        }
        """
    )
    (s,) = rf.types
    assert s.kind == "Struct" and s.name == "Store"
    fields = {f.name: f for f in s.fields}
    assert set(fields) == {"items", "model"}  # embedded fields are NOT named fields
    assert fields["items"].type == "[]string"
    assert fields["model"].type == "m.Model" and fields["model"].type_refs == ["m.Model"]
    # embedded (anonymous) fields -> embeds, `*` stripped
    assert set(s.embeds) == {"Base", "Mixin"}


def test_multi_name_fields():
    rf = _parse("package p\ntype T struct { x, y int; z string }")
    (t,) = rf.types
    assert [(f.name, f.type) for f in t.fields] == [("x", "int"), ("y", "int"), ("z", "string")]


def test_interface_methods_and_embedding():
    rf = _parse(
        """
        package p
        type Repository interface {
            Reader
            fmt.Stringer
            Put(value string) error
            Size() int
        }
        """
    )
    (i,) = rf.types
    assert i.kind == "Interface"
    assert {m.name for m in i.methods} == {"Put", "Size"}
    put = next(m for m in i.methods if m.name == "Put")
    assert [(p.name, p.type) for p in put.parameters] == [("value", "string")]
    assert put.return_type == "error"
    assert set(i.embeds) == {"Reader", "fmt.Stringer"}


def test_functions_params_varargs_and_returns():
    rf = _parse(
        """
        package p
        func New(name string) *Store { return nil }
        func Helper(a, b int, xs ...string) (int, error) { return 0, nil }
        """
    )
    by_name = {f.name: f for f in rf.functions}
    new = by_name["New"]
    assert new.receiver is None
    assert [(p.name, p.type) for p in new.parameters] == [("name", "string")]
    assert new.return_type == "*Store"
    helper = by_name["Helper"]
    assert [(p.name, p.type, p.is_variadic) for p in helper.parameters] == [
        ("a", "int", False), ("b", "int", False), ("xs", "string", True),
    ]
    assert helper.return_type == "(int, error)"


def test_methods_pointer_and_value_receiver():
    rf = _parse(
        """
        package p
        func (s *Store) Put(value string) error { return nil }
        func (s Store) Size() int { return 0 }
        """
    )
    methods = {f.name: f for f in rf.functions if f.receiver is not None}
    assert methods["Put"].receiver.type_name == "Store" and methods["Put"].receiver.is_pointer is True
    assert methods["Put"].receiver.name == "s"
    assert methods["Size"].receiver.is_pointer is False


def test_generic_type_and_receiver():
    rf = _parse(
        """
        package p
        type Container[T any] struct { val T }
        func (c *Container[T]) Get() T { return c.val }
        """
    )
    (c,) = rf.types
    assert c.name == "Container" and c.type_parameters == ["T"]
    m = next(f for f in rf.functions if f.receiver is not None)
    assert m.receiver.type_name == "Container"  # `*Container[T]` -> "Container"


def test_type_alias_and_named_type():
    rf = _parse(
        """
        package p
        type Celsius = float64
        type Handler func(int) error
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Celsius"].kind == "TypeAlias" and by_name["Celsius"].is_alias is True
    assert by_name["Celsius"].underlying == "float64"
    assert by_name["Handler"].kind == "TypeAlias" and by_name["Handler"].is_alias is False


def test_consts_single_and_block():
    rf = _parse(
        """
        package p
        const MaxItems = 100
        const ( A = 1; B = 2 )
        """
    )
    consts = {c.name: c.value for c in rf.consts}
    assert set(consts) == {"MaxItems", "A", "B"}
    assert consts["MaxItems"] == "100"


def test_typed_package_vars_single_and_block():
    rf = _parse(
        """
        package p
        var client *http.Client
        var a, b Store = Store{}, Store{}
        var (
            nc *nats.Conn
            count = 3
        )
        var w = kafka.NewWriter()
        var _ io.Reader = (*Store)(nil)
        func f() { var local *http.Client; _ = local }
        """
    )
    # Only names with a WRITTEN type: `count`/`w` have none, `_` is blank, `local` is not package-level.
    assert {v.name: v.type for v in rf.vars} == {
        "client": "*http.Client", "a": "Store", "b": "Store", "nc": "*nats.Conn",
    }


def test_call_and_construction_extraction():
    rf = _parse(
        """
        package p
        func (s *Store) save() {
            foo()
            s.record()
            model.New()
            _ = &Store{}
            _ = new(Widget)
            n := len(s.items)
        }
        """
    )
    (m,) = [f for f in rf.functions if f.name == "save"]
    calls = {(c.name, c.receiver) for c in m.calls}
    assert ("foo", None) in calls          # bare call
    assert ("record", "s") in calls        # selector with receiver
    assert ("New", "model") in calls       # package-qualified call
    assert not any(c.name == "len" for c in m.calls)  # builtins skipped
    # `&Store{}` and `new(Widget)` are construction sites -> type refs, not calls
    assert "Store" in m.type_refs
    assert "Widget" in m.type_refs


# -- doc comments (shared `doc` property via core.docstrings.leading_comment) ---------------


def test_function_doc_single_and_stacked():
    rf = _parse(
        """
        package p
        // New builds a Store.
        // The returned Store is empty.
        func New() *Store { return nil }
        func Undocumented() {}
        """
    )
    by_name = {f.name: f for f in rf.functions}
    assert by_name["New"].doc == "New builds a Store.\nThe returned Store is empty."
    assert by_name["Undocumented"].doc == ""


def test_method_doc():
    rf = _parse(
        """
        package p
        type Store struct{}
        // Put stores a value.
        func (s *Store) Put(v string) {}
        """
    )
    put = next(f for f in rf.functions if f.name == "Put")
    assert put.doc == "Put stores a value."


def test_struct_doc_from_type_declaration():
    rf = _parse(
        """
        package p
        // Store persists widgets.
        type Store struct { items []string }
        """
    )
    (s,) = rf.types
    assert s.doc == "Store persists widgets."


def test_type_doc_block_comment():
    rf = _parse(
        """
        package p
        /*
         * Widget is a drawable thing.
         */
        type Widget struct{}
        """
    )
    (w,) = rf.types
    assert w.doc == "Widget is a drawable thing."


def test_interface_method_spec_doc():
    rf = _parse(
        """
        package p
        type Repo interface {
            // Get fetches by id.
            Get(id string) error
        }
        """
    )
    (i,) = rf.types
    get = next(m for m in i.methods if m.name == "Get")
    assert get.doc == "Get fetches by id."


def test_blank_line_between_comment_and_decl_is_not_doc():
    rf = _parse(
        """
        package p
        // This is a stray comment, not attached.

        func Loose() {}
        """
    )
    assert next(f for f in rf.functions if f.name == "Loose").doc == ""


def test_bracketed_generic_calls_are_not_confused_with_indexed_values():
    rf = _parse("""
        package p
        import sets "example.com/acme/sets"
        func fetch[K, V any](ctx K, value V) {}
        func Empty[T any]() {}
        func handlers() {}
        func handler() {}
        func run[T any](i int, handlers []func(), r *Router, callbacks *Callbacks) {
            Empty[T]()
            sets.New[string]()
            fetch[string, int]("key", i)
            handlers[0]()
            handlers[i]()
            callbacks.GET[0]("/fake", handler)
            r.GET("/real", handler)
        }
    """)
    run = rf.functions[-1]
    assert {(c.receiver, c.name) for c in run.calls} == {
        (None, "Empty"), ("sets", "New"), (None, "fetch"), ("r", "GET"),
    }
    assert {name for name, _ in run.call_sites} == {"Empty", "New", "fetch", "GET"}
    assert sum(name == "GET" for name, _ in run.call_sites) == 1
    assert [route.route for route in run.routes] == ["/real"]


def test_bracketed_generic_calls_see_grouped_and_receiver_type_parameters():
    # `[A, B any]` binds both names and a generic receiver binds its own -- each is evidence that
    # `G[B]()` / `G[V]()` instantiates a generic function rather than indexing a value.
    rf = _parse("""
        package p
        func G[T any]() {}
        type Set[K, V any] struct{}
        func F[A, B any]() { G[B]() }
        func (s *Set[K, V]) M() { G[V]() }
    """)
    for name in ("F", "M"):
        fn = next(f for f in rf.functions if f.name == name)
        assert [(c.receiver, c.name) for c in fn.calls] == [(None, "G")]
        assert [site for site, _ in fn.call_sites] == ["G"]


def test_generic_conversion_site_survives_a_later_nested_shadow():
    # `H[int](1)` parses as a type conversion; a same-named binding declared only LATER in a nested
    # block does not shadow it here, so its deep call site must still be recorded.
    rf = _parse("package p\nfunc H[T any](x T) {}\nfunc run() {\n\tH[int](1)\n\t{ H := 0; _ = H }\n}\n")
    run = next(f for f in rf.functions if f.name == "run")
    assert ("H", 4) in run.call_sites


def test_receive_and_type_switch_bindings_shadow_a_generic_callee():
    # `case F := <-ch` and `switch G := v.(type)` bind values: `F[i]()` / `G[i]()` index them, so
    # they must not be read as generic calls to the package functions F / G.
    rf = _parse("""
        package p
        func F[T any]() {}
        func G[T any]() {}
        type T int
        func run(ch chan []func(), v any) {
            select {
            case F := <-ch:
                F[T]()
            }
            switch G := v.(type) {
            case []func():
                G[T]()
            }
        }
    """)
    run = next(f for f in rf.functions if f.name == "run")
    assert [c.name for c in run.calls] == []
    assert run.call_sites == []


def test_generic_call_survives_later_or_sibling_block_shadowing():
    # #1003: lexical value bindings only shadow after their declaration and within their own scope.
    rf = _parse("""
        package p
        func F[T any]() {}
        func G[T any]() {}
        type T int
        func before_and_after() {
            F[T]()
            F := []func(){}
            F[T]()
        }
        func sibling_blocks(cond bool) {
            if cond {
                F := []func(){}
                F[T]()
            }
            F[T]()
            _ = func(G []func()) {
                G[T]()
            }
            G[T]()
        }
        func rhs_before_bind() {
            F := F[T]()
            _ = F
        }
    """)
    by_name = {f.name: f for f in rf.functions}

    ba = by_name["before_and_after"]
    assert [(c.name, c.lines) for c in ba.calls] == [("F", [7])]
    assert ba.call_sites == [("F", 7)]

    sb = by_name["sibling_blocks"]
    assert {(c.name, tuple(c.lines)) for c in sb.calls} == {("F", (16,)), ("G", (20,))}
    assert set(sb.call_sites) == {("F", 16), ("G", 20)}

    rb = by_name["rhs_before_bind"]
    assert [(c.name, c.lines) for c in rb.calls] == [("F", [23])]
    assert rb.call_sites == [("F", 23)]



def test_calls_in_an_assigned_range_or_receive_target_are_kept():
    # A `=` range/receive assigns into an existing expression, which can itself call: `idx()` runs.
    rf = _parse("""
        package p
        func idx() int { return 0 }
        func run(a []int, xs []int, ch chan int) {
            for a[idx()] = range xs {}
            select {
            case a[idx()] = <-ch:
            }
        }
    """)
    run = next(f for f in rf.functions if f.name == "run")
    assert [(c.name, c.lines) for c in run.calls] == [("idx", [5, 7])]


def test_a_very_deep_expression_does_not_hit_the_recursion_limit():
    # The body walk keeps its own stack: a generated 3,000-term sum nests deeper than Python's
    # default recursion limit, and the call after it must still be found.
    terms = " + ".join(["1"] * 3000)
    rf = _parse(f"package p\nfunc g() int {{ return 0 }}\nfunc f() int {{\n_ = {terms}\nreturn g()\n}}\n")
    f = next(fn for fn in rf.functions if fn.name == "f")
    assert [(c.name, c.lines) for c in f.calls] == [("g", [5])]


def test_package_level_function_literals_are_functions():
    """A function literal in a package-level `var` is code no function holds: a Function named after
    its variable, or `<var>.func<N>` when nested in the value (Go's closure naming); a literal
    inside another literal stays in its body."""
    rf = _parse(
        "package main\n"
        "\n"
        "var handler = func(x int) int {\n"
        "\treturn helper(x)\n"
        "}\n"
        "\n"
        "var cmd = &Command{\n"
        "\tRun: func() {\n"
        "\t\tinner := func() { helper(2) }\n"
        "\t\tinner()\n"
        "\t},\n"
        "\tPost: func() {},\n"
        "}\n"
        "\n"
        "var _ = func() {}\n"
        "var glob = func() {}\n"
        "var _ = register(func() {})\n"
        "var plain = 3\n"
        "\n"
        "func helper(x int) int { return x }\n"
    )
    got = [(f.name, f.line_start, f.line_end) for f in rf.functions]
    # a var named glob is no blank; each blank literal has its own name
    assert got == [("handler", 3, 5), ("cmd.func1", 8, 11), ("cmd.func2", 12, 12), ("glob.t.func1", 15, 15),
                   ("glob", 16, 16), ("glob.t.func2", 17, 17), ("helper", 20, 20)]
    assert [c.name for c in rf.functions[0].calls] == ["helper"]
