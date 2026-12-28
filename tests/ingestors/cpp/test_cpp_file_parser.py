"""Unit tests for the C++ tree-sitter parser (no FalkorDB). Confirms the empirically-derived
grammar handling: preprocessor include/define, nested/anonymous namespaces, `enum class` vs
plain enum, struct/class/union, class heritage (base_class_clause with access specifiers),
member fields/methods (static/virtual/const), constructors/destructors, template classes,
free functions vs out-of-line `Owner::method` definitions (incl. nested `A::B::m`), call
extraction (bare/receiver/`Class::`/`new`), and -- critically -- that guarded header content
(inside `#ifndef ... #endif`) is not lost."""

from __future__ import annotations

from auryn.ingestors.cpp.file_parser import parse_source


def _parse(src: str, path: str = "t.cpp"):
    return parse_source(src.encode(), path)


def test_includes_and_macros():
    rf = _parse(
        """
        #include <vector>
        #include "geometry.hpp"
        #define MAX 100
        #define SQ(x) ((x)*(x))
        """
    )
    assert {(i.path, i.is_system) for i in rf.includes} == {("vector", True), ("geometry.hpp", False)}
    assert {(m.name, m.is_function_like) for m in rf.macros} == {("MAX", False), ("SQ", True)}


def test_nested_and_anonymous_namespaces():
    rf = _parse(
        """
        namespace a { namespace b { class Inner {}; } }
        namespace c::d { struct S {}; }
        namespace { int hidden_var; class Anon {}; }
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Inner"].namespace == "a::b"      # nested namespace blocks chain
    assert by_name["S"].namespace == "c::d"          # `namespace c::d` compound form
    assert by_name["Anon"].namespace == ""           # anonymous namespace -> attributed to parent (global)


def test_enum_class_scoped_vs_plain():
    rf = _parse(
        """
        enum class Color : int { RED, GREEN };
        enum Plain { A, B, C };
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Color"].kind == "Enum" and by_name["Color"].is_scoped is True
    assert by_name["Color"].enum_members == ["RED", "GREEN"]
    assert by_name["Plain"].kind == "Enum" and by_name["Plain"].is_scoped is False
    assert by_name["Plain"].enum_members == ["A", "B", "C"]


def test_struct_class_union_kinds():
    rf = _parse("struct S { int a; }; class C { int b; }; union U { int i; float f; };")
    kinds = {t.name: t.kind for t in rf.types}
    assert kinds == {"S": "Struct", "C": "Class", "U": "Union"}


def test_class_heritage_and_access_specifiers():
    # Multiple inheritance; C++ has no interfaces, so every base is just a base (EXTENDS).
    rf = _parse("class Widget : public Base, private Helper, Mixin { };")
    (c,) = rf.types
    assert c.kind == "Class"
    assert [(b.name, b.access) for b in c.bases] == [
        ("Base", "public"),
        ("Helper", "private"),
        ("Mixin", "private"),   # class default access is private
    ]


def test_struct_base_default_access_is_public():
    rf = _parse("struct D : Base { };")
    (d,) = rf.types
    assert [(b.name, b.access) for b in d.bases] == [("Base", "public")]


def test_members_fields_methods_static_virtual_const():
    rf = _parse(
        """
        class C {
        public:
            C(int n);
            virtual ~C();
            virtual double area() const;
            static int count();
            const Point& ref() const;
        private:
            int size_;
            static int total_;
            Point origin_;
        };
        """
    )
    (c,) = rf.types
    methods = {m.name: m for m in c.methods}
    assert methods["C"].kind == "CONSTRUCTOR" and methods["C"].return_type is None
    assert [(p.type, p.name) for p in methods["C"].params] == [("int", "n")]
    assert methods["~C"].kind == "DESTRUCTOR" and methods["~C"].is_virtual is True
    assert methods["area"].is_virtual and methods["area"].is_const and methods["area"].return_type == "double"
    assert methods["count"].is_static is True
    assert methods["ref"].is_const and methods["ref"].return_type == "Point"  # return type from the `type` field
    fields = {f.name: f for f in c.fields}
    assert set(fields) == {"size_", "total_", "origin_"}
    assert fields["total_"].is_static is True and fields["size_"].is_static is False
    assert fields["origin_"].type == "Point"


def test_template_class_and_function_capture_parameters():
    rf = _parse(
        """
        template <typename T> class Box { T value_; public: T get() const; };
        template <class K, class V> class Map { };
        template <typename T> T identity(T x) { return x; }
        """
    )
    by_name = {t.name: t for t in rf.types}
    assert by_name["Box"].type_parameters == ["T"]
    assert by_name["Map"].type_parameters == ["K", "V"]
    fn = next(f for f in rf.functions if f.name == "identity")
    assert fn.is_definition and [(p.type, p.name) for p in fn.params] == [("T", "x")]


def test_free_function_prototype_and_definition():
    rf = _parse(
        """
        int add(int a, int b);
        int add(int a, int b) { return a + b; }
        """
    )
    names = [(f.name, f.is_definition) for f in rf.functions]
    assert ("add", False) in names and ("add", True) in names
    d = next(f for f in rf.functions if f.is_definition)
    assert d.signature == "int add(int a, int b)"
    assert [(p.type, p.name) for p in d.params] == [("int", "a"), ("int", "b")]


def test_default_argument_parameters_captured_and_typed():
    """A parameter WITH a default value (`optional_parameter_declaration`) must still be captured, and
    its type must EXCLUDE the default (`CaseSensitive`, not `CaseSensitive = ...`). Otherwise a
    declaration with defaults and its out-of-line definition (no default) get different signatures/ids,
    never merge, and the decl-only node goes stale on resync (nlohmann/Catch2 real-repo finding)."""
    rf = _parse(
        """
        M Equals(std::string const& str, CaseSensitive cs = CaseSensitive::Yes);
        M Equals(std::string const& str, CaseSensitive cs) { return M{}; }
        """
    )
    decl = next(f for f in rf.functions if not f.is_definition)
    defn = next(f for f in rf.functions if f.is_definition)
    # both params are kept (the defaulted one is NOT dropped) and the default value is excised from the
    # type (`CaseSensitive`, not `CaseSensitive = CaseSensitive::Yes`).
    assert len(decl.params) == 2
    assert decl.params[1].type == "CaseSensitive"
    # decl and def produce the SAME param types -> the same id (built from param types) -> they merge.
    assert [p.type for p in decl.params] == [p.type for p in defn.params]


def test_default_argument_type_excision_edge_cases():
    """The default value is cut at the `=` TOKEN, so a type that itself contains `=` (`decltype(a == b)`)
    or a comment/brace in the default (`= /* note */ 1`, `= {}`) does NOT corrupt the param type -- the
    declaration and its out-of-line definition still get identical param types (and ids)."""
    for decl_src, def_src in [
        ("void f(decltype(1 == 1) x = true);", "void f(decltype(1 == 1) x) {}"),
        ("void f(decltype(true ? 1 : 2) x = 1);", "void f(decltype(true ? 1 : 2) x) {}"),  # ternary ':'
        ("void f(int x = /* fallback */ 1);", "void f(int x) {}"),
        ("void f(std::vector<int> v = {});", "void f(std::vector<int> v) {}"),
        ("void f(const char* p = nullptr);", "void f(const char* p) {}"),
    ]:
        dp = [p.type for fn in _parse(decl_src).functions for p in fn.params]
        cp = [p.type for fn in _parse(def_src).functions for p in fn.params]
        assert dp == cp, f"{decl_src!r} -> {dp} != {cp}"


def test_out_of_line_member_definitions_owner_detection():
    rf = _parse(
        """
        double Foo::bar(int n) { return n; }
        C::C() { }
        C::~C() { }
        int A::B::deep() { return 0; }
        """
    )
    defs = {(m.owner_name, m.name): m for m in rf.member_defs}
    assert defs[("Foo", "bar")].kind == "ORDINARY" and defs[("Foo", "bar")].is_definition
    assert defs[("Foo", "bar")].owner_scope == ["Foo"]
    assert defs[("C", "C")].kind == "CONSTRUCTOR"        # final segment == owner -> ctor
    assert defs[("C", "~C")].kind == "DESTRUCTOR"        # ~C -> dtor
    assert defs[("B", "deep")].owner_scope == ["A", "B"]  # nested: owner is the last scope segment


def test_call_extraction_bare_receiver_scope_new():
    rf = _parse(
        """
        void run(Store store, Widget* w) {
            foo();
            store.put();
            w->save();
            Helper::stat();
            Widget x = new Widget();
        }
        """
    )
    (fn,) = rf.functions
    calls = {(c.name, c.receiver, c.scope, c.is_new) for c in fn.calls}
    assert ("foo", None, None, False) in calls        # bare free call
    assert ("put", "store", None, False) in calls      # obj.method()
    assert ("save", "w", None, False) in calls         # ptr->method()
    assert ("stat", None, "Helper", False) in calls    # Class::static()
    assert ("Widget", None, None, True) in calls       # new Class()


def test_guarded_header_content_is_not_lost():
    # Almost every real header wraps its body in `#ifndef FOO_HPP ... #endif`; tree-sitter nests
    # that under a preproc_ifdef. The parser must descend into it, or every header yields nothing.
    rf = _parse(
        """
        #ifndef FOO_HPP
        #define FOO_HPP
        namespace foo {
        class Bar { public: int baz(); };
        }
        #endif
        """
    )
    (bar,) = rf.types
    assert bar.name == "Bar" and bar.namespace == "foo"
    assert [m.name for m in bar.methods] == ["baz"]


# -- doc comments (shared `doc` property via core.docstrings.leading_comment) ---------------


def test_function_doc_single_and_stacked():
    rf = _parse(
        """
        // add sums two ints.
        // The result may overflow.
        int add(int a, int b) { return a + b; }
        void undocumented() {}
        """
    )
    by_name = {f.name: f for f in rf.functions}
    assert by_name["add"].doc == "add sums two ints.\nThe result may overflow."
    assert by_name["undocumented"].doc == ""


def test_method_doc_in_class():
    rf = _parse(
        """
        class Store {
        public:
            // put stores a value.
            void put(int v);
        };
        """
    )
    (c,) = rf.types
    put = next(m for m in c.methods if m.name == "put")
    assert put.doc == "put stores a value."


def test_type_doc_line_comment():
    rf = _parse(
        """
        // Store persists widgets.
        class Store { int n_; };
        """
    )
    (s,) = rf.types
    assert s.doc == "Store persists widgets."


def test_type_doc_block_comment():
    rf = _parse(
        """
        /*
         * Widget is a drawable thing.
         */
        struct Widget {};
        """
    )
    (w,) = rf.types
    assert w.doc == "Widget is a drawable thing."


def test_template_class_doc_above_wrapper():
    # The comment precedes the `template_declaration` wrapper, not the inner class_specifier;
    # doc_of(inner, outer) must fall back to the wrapper node.
    rf = _parse(
        """
        // Box holds one value.
        template <typename T> class Box { T v_; };
        """
    )
    (b,) = rf.types
    assert b.name == "Box" and b.doc == "Box holds one value."


def test_blank_line_between_comment_and_decl_is_not_doc():
    rf = _parse(
        """
        // stray comment, not attached.

        void loose() {}
        """
    )
    assert next(f for f in rf.functions if f.name == "loose").doc == ""


def test_calls_carry_the_receivers_declared_type_by_scope():
    rf = _parse(
        """
        using lib::Client;
        namespace fs = std::filesystem;
        template <typename T>
        int f(const Foo& r, Bar* b) {
            using namespace std;
            r.go();
            { Baz r; r.go(); }
            auto p = new Foo(1);
            p->go();
            auto q = make();
            q.go();
            a.b.go();
            for (const Item& it : items) { it.go(); }
            [](Qux& z) { z.go(); };
            other.go();
            Foo built(1, 2);
            return 0;
        }
        """
    )
    fn = rf.functions[0]
    got = {(c.name, c.receiver, c.receiver_type, c.type_guess, c.arrow, c.is_new) for c in fn.calls}
    assert ("go", "r", "const Foo&", False, False, False) in got      # the parameter (through `&`)
    assert ("go", "r", "Baz", False, False, False) in got             # shadowed in the inner block
    assert ("go", "p", "Foo *", False, True, False) in got            # `auto p = new Foo`
    assert ("go", "q", "make", True, False, False) in got             # `auto q = make()`: a guess
    assert ("go", None, "", False, False, False) in got               # receiver expression: unknown
    assert ("go", "it", "Item &", False, False, False) in got         # range-for variable (cv dropped)
    assert ("go", "z", "Qux&", False, False, False) in got            # lambda parameter
    assert ("go", "other", None, False, False, False) in got          # not a local: a field, maybe
    assert ("Foo", None, "Foo", False, False, True) in got            # `Foo built(1, 2)` constructs
    assert fn.type_parameters == ["T"]
    assert fn.usings.declarations == ("::lib::Client",)  # a file-scope import, rooted where it was declared
    assert fn.usings.aliases == (("fs", "::std::filesystem"),)
    assert fn.usings.directives == ()               # a body `using` is block-scoped: not the callable's...
    baz = next(c for c in fn.calls if c.receiver_type == "Baz")
    assert baz.usings.directives == ("std",)        # ...it rides on the locals declared after it
    assert next(c for c in fn.calls if c.receiver_type == "const Foo&").usings is None  # a param: the callable's


def test_parameter_name_is_cut_from_its_type_through_every_declarator():
    rf = _parse(
        """
        void f(const Wide& a, Wide&& b, Wide*& c, Wide* const d, int e[3], int (&g)[3], void (&h)(int),
               void (*i)(int), int (Owner::*j)(int), Wide& k = other, [[maybe_unused]] Wide& l, auto&& m);
        void unnamed(const Wide&, Wide&&, Wide* = nullptr, void (*)(int), int (&)[2]);
        """
    )
    named, unnamed = rf.functions
    assert [(p.name, p.type) for p in named.params] == [
        ("a", "const Wide&"), ("b", "Wide&&"), ("c", "Wide*&"), ("d", "Wide* const"), ("e", "int [3]"),
        ("g", "int (&)[3]"), ("h", "void (&)(int)"), ("i", "void (*)(int)"), ("j", "int (Owner::*)(int)"),
        ("k", "Wide&"), ("l", "[[maybe_unused]] Wide&"), ("m", "auto&&"),
    ]
    assert [(p.name, p.type) for p in unnamed.params] == [
        ("", "const Wide&"), ("", "Wide&&"), ("", "Wide*"), ("", "void (*)(int)"), ("", "int (&)[2]")]


def test_type_text_leaves_out_comments_and_a_function_types_parameter_names():
    rf = _parse(
        """
        void f(void (*cb)(int count, const Wide& w), std::function<void(int count, Args&&... rest)> fn,
               int /* count */ n);
        struct S { std::function<void(int count)> cb; Wide& ref; Wide* const /* why */ ptr; };
        """
    )
    assert [p.type for p in rf.functions[0].params] == [
        "void (*)(int, const Wide&)", "std::function<void(int, Args&&...)>", "int"]
    assert [(f.name, f.type) for f in rf.types[0].fields] == [
        ("cb", "std::function<void(int)>"), ("ref", "Wide&"), ("ptr", "Wide* const")]


def test_comment_before_a_cut_parameter_name_leaves_no_space():
    rf = _parse(
        """
        void f(void (*cb)(int /* note */ count, int/*n*/m));
        void f(void (*cb)(int count, int m)) {}
        """
    )
    decl, defn = rf.functions
    assert [p.type for p in decl.params] == [p.type for p in defn.params] == ["void (*)(int, int)"]


def test_an_unnamed_array_parameter_keeps_its_size_and_has_no_name():
    rf = _parse("constexpr int N = 3; void f(int [N]); void f(int values[N]) {}")
    decl, defn = rf.functions
    assert [(p.name, p.type) for p in decl.params] == [("", "int [N]")]
    assert [(p.name, p.type) for p in defn.params] == [("values", "int [N]")]


def test_each_declarator_of_a_field_declaration_is_a_field_of_its_own_type():
    rf = _parse("struct S { Wide& first, &second; Wide* p, *q; static const int a = 1, b{2}; int c = 3; "
                "int d = /* why */ 4; int e /* why */ = /* a */ /* b */ 5; };")
    assert [(f.name, f.type) for f in rf.types[0].fields] == [
        ("first", "Wide&"), ("second", "Wide&"), ("p", "Wide*"), ("q", "Wide*"),
        ("a", "const int"), ("b", "const int"), ("c", "int"), ("d", "int"), ("e", "int")]


def test_an_array_parameter_has_one_type_however_it_is_spaced_or_named():
    rf = _parse(
        """
        void f(void (*cb)(int [3], Wide *[2], Box<int>[2]), int [4], int (&)[5], int [2][3]);
        void f(void (*cb)(int[3], Wide *[2], Box<int> [2]), int[4], int (&)[5], int[2][3]);
        void f(void (*cb)(int values[3], Wide *w[2], Box<int> b[2]), int v[4], int (&r)[5], int m[2][3]) {}
        """
    )
    assert {tuple(p.type for p in f.params) for f in rf.functions} == {
        ("void (*)(int [3], Wide *[2], Box<int> [2])", "int [4]", "int (&)[5]", "int [2][3]")}


def test_a_member_that_points_to_a_function_is_a_field_not_a_method():
    rf = _parse(
        """
        struct S {
            void (*cp)(int count);
            void (&cb)(int);
            int (*done)(Wide& w) = nullptr, *raw;
            void (*table[3])(int);
            int (Owner::*pm)(int);
            int (*(*nested)(int))(char);
            int value, size() const;
            void plain(int);
            void (f)(int);
            void (*getFn())(int);
            Wide& ref(int (*cmp)(int));
        };
        """
    )
    (s,) = rf.types
    assert [(f.name, f.type) for f in s.fields] == [
        ("cp", "void (*)(int)"), ("cb", "void (&)(int)"), ("done", "int (*)(Wide&)"), ("raw", "int *"),
        ("table", "void (*[3])(int)"), ("pm", "int (Owner::*)(int)"), ("nested", "int (*(*)(int))(char)"),
        ("value", "int")]
    assert [m.name for m in s.methods] == ["size", "plain", "f", "getFn", "ref"]


def test_a_bit_fields_width_is_no_type_and_no_name():
    rf = _parse("struct S { int a : N, : N, b; unsigned : N; std::uint8_t c : N, d : 2; ns::Kind e : 3; };")
    assert [(f.name, f.type) for f in rf.types[0].fields] == [
        ("a", "int"), ("b", "int"), ("c", "std::uint8_t"), ("d", "std::uint8_t"), ("e", "ns::Kind")]


def test_a_declaration_says_how_many_arguments_it_takes():
    rf = _parse(
        """
        void two(int a, int b);
        void none(void);
        void some(int a, int b = 2, char* c = nullptr);
        void c_style(const char* fmt, ...);
        void braces(int a, Options o = {}, const X& x = {1, 2});
        void broken(int a UNUSED, int b);
        template <class... A> void pack(int x, A&&... rest) {}
        template <class T> void tpl(T a) {}
        static void local(int a) {}
        void defined(int a, int b) {}
        void defined_with_default(int a, int b = 2) {}
        void W::member(int a) {}
        struct W { void member(int a = 1); void inline_member(int a) {} };
        """
    )
    assert {f.name: f.takes for f in rf.functions} == {
        "two": (2, 2), "none": (0, 0), "some": (1, 3), "c_style": (1, None), "braces": (1, 3), "pack": (1, None),
        "broken": (None, None),  # a macro broke the parameter list: unknown
        "tpl": (1, 1), "local": (1, 1),
        "defined": (None, 2),  # its prototype may give a parameter a default
        "defined_with_default": (1, 2),
    }
    assert [m.takes for m in rf.member_defs] == [(None, 1)]  # the class body may, too
    assert {m.name: m.takes for m in rf.types[0].methods} == {"member": (0, 1), "inline_member": (1, 1)}


def test_a_call_carries_how_many_arguments_it_passes():
    rf = _parse(
        """
        template <class... A> void go(A... args) {
            f(); f(1, /* why */ {2, 3}); f(1, args...); f([](int a, int b) { return a; });
            W a(1, 2); W b{1, 2}; W c[2] = {x, y}; auto d = W{1};
            new W; new W(1); new W{1, 2}; new W[2]{x, y};
            o.m(1); p->m(1, 2); N::s(1);
            k(1, 2 MACRO 3);
        }
        """
    )
    calls = [(c.name, c.args, c.is_braced) for c in rf.functions[0].calls]
    assert [(args, braced) for name, args, braced in calls if name == "f"] == [
        (0, False), (2, False), (None, False), (1, False)]
    assert [(args, braced) for name, args, braced in calls if name == "W"] == [
        (2, False), (2, True), (None, True), (1, True),  # an array's braces hold its elements
        (0, False), (1, False)]  # `new W{1, 2}` is `W b{1, 2}` again, `new W[2]{..}` the array
    assert [args for name, args, _ in calls if name in ("m", "s")] == [1, 2, 1]
    assert [args for name, args, _ in calls if name == "k"] == [None]


def test_arguments_with_a_parse_error_are_not_counted():
    rf = parse_source(b"void go() { f(1, 2); f((a + ), 2); }\n", "a.cpp")
    assert [c.args for c in rf.functions[0].calls if c.name == "f"] == [2, None]
