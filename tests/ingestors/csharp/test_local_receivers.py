"""Receiver typing of LOCAL variables and parameters in the tree-sitter fast pass.

End to end over real source (parse_source -> resolution.resolve, no FalkorDB): a call on a local
is resolved through the local's declared/inferred static type exactly as a call on a typed field
is -- to the project method when the type is a project type, else to an ADR 0004 placeholder whose
id is namespace-qualified from the file's usings (the id the Roslyn deep pass emits). A local whose
type can't be inferred produces neither a variable-name placeholder nor a guessed project edge.
"""

from __future__ import annotations

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.csharp import resolution
from auryn.ingestors.csharp.file_parser import parse_source

PROJECT_ID = "csharp://demo"

# A project type every test can call into. `Save` deliberately shares its name with calls made on
# untyped/external receivers, so a wrong name-only binding would show up as a CALLS edge to it.
REPO = """
namespace Acme.Data
{
    public class Repo
    {
        public void Save() { }
        public void Load(int id) { }
    }
    public class Other
    {
        public void Save() { }
    }
}
"""


def _resolve(*sources: str):
    raw_files = [parse_source(src.encode(), f"f{i}.cs") for i, src in enumerate(sources)]
    return list(resolution.resolve(raw_files, PROJECT_ID, ("Dto",)))


def _calls_from(items, method_name: str) -> list[str]:
    """Distinct target ids of the CALLS edges leaving the (single) method named `method_name` (two
    call sites of one callee are one MERGEd edge in the graph)."""
    return sorted({
        i.to_key["id"] for i in items
        if isinstance(i, GraphEdge) and i.rel_type == "CALLS" and f".method.{method_name.lower()}(" in i.from_key["id"]
    })


def _placeholder_ids(items) -> list[str]:
    return sorted(
        i.key["id"] for i in items
        if isinstance(i, GraphNode) and i.label == "Method" and i.properties.get("resolved") is False
    )


SAVE = "csharp://demo/ns/acme.data.class.repo.method.save()"
OTHER_SAVE = "csharp://demo/ns/acme.data.class.other.method.save()"


def test_explicitly_typed_local_of_a_project_type_resolves_to_that_types_method():
    items = _resolve(REPO, """
        using Acme.Data;
        namespace Acme.App {
            public class Svc {
                public void Run() { Repo r = Build(); r.Save(); }
                Repo Build() => null;
            }
        }""")
    assert SAVE in _calls_from(items, "Run")
    assert OTHER_SAVE not in _calls_from(items, "Run")


def test_var_new_and_target_typed_new_both_type_the_local():
    items = _resolve(REPO, """
        namespace Acme.App {
            public class Svc {
                public void ViaVar() { var r = new Acme.Data.Repo(); r.Save(); }
                public void ViaTargetTyped() { Acme.Data.Other o = new(); o.Save(); }
                public void ViaGenericNew() { var g = new Box<Acme.Data.Repo>(); g.Save(); }
            }
            public class Box<T> { public void Save() { } }
        }""")
    assert _calls_from(items, "ViaVar") == [SAVE]
    assert _calls_from(items, "ViaTargetTyped") == [OTHER_SAVE]
    # `new Box<Repo>()` types the local as Box (not its type argument Repo).
    assert _calls_from(items, "ViaGenericNew") == ["csharp://demo/ns/acme.app.class.box`1.method.save()"]


def test_local_of_an_external_type_becomes_a_namespace_qualified_placeholder():
    items = _resolve(REPO, """
        using System.Net.Http;
        using Acme.Data;
        namespace Acme.App {
            public class Svc {
                public async void Fetch() {
                    var client = new HttpClient();
                    await client.GetAsync(BuildUrl());
                    client.Save();
                }
                string BuildUrl() => "";
            }
        }""")
    # Qualified via `using System.Net.Http;` -- the id Roslyn emits for the same call -- and
    # NEVER the variable name (`extern://csharp/client.GetAsync`).
    assert "extern://csharp/System.Net.Http.HttpClient.GetAsync" in _placeholder_ids(items)
    assert not any("client." in pid for pid in _placeholder_ids(items))
    # `client.Save()` is an HttpClient call (no such member, but certainly not Repo.Save).
    assert SAVE not in _calls_from(items, "Fetch") and OTHER_SAVE not in _calls_from(items, "Fetch")


def test_external_type_qualified_through_a_using_alias_and_a_global_using():
    items = _resolve(
        """
        global using System.Text;
        """,
        """
        using Http = System.Net.Http.HttpClient;
        namespace Acme.App {
            public class Svc {
                public void Run() {
                    Http h = null; h.CancelPendingRequests();
                    var sb = new StringBuilder(); sb.Append("x");
                    string s = ""; s.Trim();
                    Widget w = null; w.Spin();
                }
            }
        }""",
    )
    assert _placeholder_ids(items) == [
        "extern://csharp/System.Net.Http.HttpClient.CancelPendingRequests",  # alias expanded
        "extern://csharp/System.String.Trim",  # keyword type -> its System type
        "extern://csharp/System.Text.StringBuilder.Append",  # `global using` in another file
        "extern://csharp/Widget.Spin",  # unknown external type: left bare, never guessed
    ]


def test_untyped_local_produces_no_placeholder_and_no_guessed_project_edge():
    items = _resolve(REPO, """
        namespace Acme.Data {
            public class Svc {
                public void Run() {
                    var x = Make();
                    x.Save();
                    x.Frobnicate();
                }
                object Make() => null;
            }
        }""")
    # Before: `x.Save()` bound by name to whichever project Save sorted first, and
    # `x.Frobnicate()` became `extern://csharp/x.Frobnicate`. Now: `Save` exists on two project
    # types (ambiguous -> no edge) and nothing names x's type (no placeholder).
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.data.class.svc.method.make()"]
    assert _placeholder_ids(items) == []


def test_untyped_receiver_binds_only_a_unique_arity_fitting_non_bcl_method():
    items = _resolve(REPO, """
        namespace Acme.Data {
            public class Cart {
                public void AddItem(int id, int qty = 1) { }
                public void Add(int id) { }
                public void Ping(int a, int b) { }
            }
            public class Svc {
                public void Unique() { var c = Fetch(); c.AddItem(7); }
                public void WrongArity() { var c = Fetch(); c.Ping(1); }
                public void BclName() { var c = Fetch(); c.Add(7); }
                object Fetch() => null;
            }
        }""")
    fetch = "csharp://demo/ns/acme.data.class.svc.method.fetch()"
    # One project AddItem accepting one argument (its second has a default) -> bound (Rust #884 rule).
    assert _calls_from(items, "Unique") == ["csharp://demo/ns/acme.data.class.cart.method.additem(int,int)", fetch]
    assert _calls_from(items, "WrongArity") == [fetch]  # Ping needs two arguments
    assert _calls_from(items, "BclName") == [fetch]  # `Add` is as likely List.Add (Rust #919 rule)


def test_project_extension_call_is_left_to_the_deep_pass():
    items = _resolve("""
        using Microsoft.Extensions.DependencyInjection;
        namespace Acme.App {
            public static class Setup {
                public static IServiceCollection AddAcme(this IServiceCollection services) => services;
            }
            public class Program {
                public void Main() { var services = new ServiceCollection(); services.AddAcme(); services.BuildServiceProvider(); }
                public void Static(IServiceCollection s) { Setup.AddAcme(s); }
            }
        }""")
    # Whether an extension applies is a type question: no project edge from `services.AddAcme()`,
    # and no `ServiceCollection.AddAcme` placeholder either (the call may well be the project
    # method -- a placeholder would be a wrong edge). Roslyn binds it.
    assert _calls_from(items, "Main") == [
        "extern://csharp/Microsoft.Extensions.DependencyInjection.ServiceCollection.BuildServiceProvider",
    ]
    # Called as the static method it is, it binds like any static call.
    assert _calls_from(items, "Static") == ["csharp://demo/ns/acme.app.class.setup.method.addacme(iservicecollection)"]


def test_lowercase_unknown_identifier_is_never_used_as_a_type_name():
    items = _resolve("""
        namespace Acme.App {
            public class Svc : ExternalBase {
                public void Run() { inheritedHelper.DoIt(); }
            }
        }""")
    assert _placeholder_ids(items) == []


def test_local_shadows_a_same_named_field_and_sibling_blocks_keep_their_own_types():
    items = _resolve(REPO, """
        using Acme.Data;
        namespace Acme.App {
            public class Svc {
                private Repo item;
                public void Shadow() { Other item = null; item.Save(); }
                public void Field() { item.Save(); }
                public void Sibling(bool f) {
                    if (f) { Repo v = null; v.Save(); }
                    else { Other v = null; v.Save(); }
                }
                public void Param(Other p) { p.Save(); }
            }
        }""")
    assert _calls_from(items, "Shadow") == [OTHER_SAVE]  # the local, not the Repo field
    assert _calls_from(items, "Field") == [SAVE]
    assert _calls_from(items, "Sibling") == [OTHER_SAVE, SAVE]
    assert _calls_from(items, "Param") == [OTHER_SAVE]  # a parameter types its receiver too


def test_foreach_using_catch_out_and_pattern_variables_are_typed():
    items = _resolve(REPO, """
        using System;
        using Acme.Data;
        namespace Acme.App {
            public class Svc {
                public void Loop(Repo[] all) { foreach (Repo r in all) { r.Save(); } }
                public void UsingDecl() { using var o = new Other(); o.Save(); }
                public void UsingStmt() { using (var r = new Repo()) { r.Load(1); } }
                public void Catch() { try { } catch (InvalidOperationException e) { e.GetBaseException(); } }
                public void Out() { if (TryGet(out Repo r)) r.Save(); }
                public void Pattern(object o) { if (o is Other x) x.Save(); }
                bool TryGet(out Repo r) { r = null; return true; }
            }
        }""")
    assert _calls_from(items, "Loop") == [SAVE]
    assert _calls_from(items, "UsingDecl") == [OTHER_SAVE]
    assert _calls_from(items, "UsingStmt") == ["csharp://demo/ns/acme.data.class.repo.method.load(int)"]
    assert _calls_from(items, "Catch") == ["extern://csharp/System.InvalidOperationException.GetBaseException"]
    assert SAVE in _calls_from(items, "Out")
    assert _calls_from(items, "Pattern") == [OTHER_SAVE]


def test_foreach_var_and_implicit_lambda_parameters_are_untyped():
    items = _resolve(REPO, """
        using System.Collections.Generic;
        namespace Acme.Data {
            public class Svc {
                public void Run(List<Repo> all) {
                    foreach (var r in all) { r.Save(); }
                    all.ForEach(x => x.Save());
                    all.ForEach((Other t) => t.Save());
                }
            }
        }""")
    # The element type of `var`/`x` isn't syntactically known -> no guessed Save edge; the
    # explicitly-typed lambda parameter is typed.
    assert _calls_from(items, "Run") == [
        OTHER_SAVE, "extern://csharp/System.Collections.Generic.List.ForEach",
    ]


def test_generic_type_parameter_receiver_is_not_a_placeholder():
    items = _resolve("""
        namespace Acme.App {
            public class Svc<TItem> {
                private TItem _item;
                public void M<T>(T x) { x.Touch(); _item.Touch(); }
            }
        }""")
    assert _placeholder_ids(items) == []


def test_inherited_method_and_inherited_field_resolve_through_the_project_base():
    items = _resolve(REPO, """
        using Acme.Data;
        namespace Acme.App {
            public class BaseSvc { protected Repo repo; }
            public class SpecialRepo : Repo { }
            public class Svc : BaseSvc {
                public void ViaField() { repo.Save(); }
                public void ViaBaseMethod() { var s = new SpecialRepo(); s.Save(); }
            }
        }""")
    assert _calls_from(items, "ViaField") == [SAVE]
    assert _calls_from(items, "ViaBaseMethod") == [SAVE]


def test_unseen_external_receivers_do_not_bind_to_a_same_named_project_method():
    items = _resolve("""
        namespace Acme.App {
            public class Formatter { public string Join(string a, string b) => a + b; public void Render(int x) { } }
            public class Page : ExternalBase {
                public void Show() {
                    string.Join(",", "a");       // keyword-type static call
                    Response.Render(1);          // an external base's property / an external type
                }
            }
        }""")
    assert _calls_from(items, "Show") == [
        "extern://csharp/Response.Render",
        "extern://csharp/System.String.Join",
    ]


# -- Review follow-ups (PR #963) ---------------------------------------------------------------


def _edges_from(items, rel_type: str, method_name: str) -> list[str]:
    return sorted({
        i.to_key["id"] for i in items
        if isinstance(i, GraphEdge) and i.rel_type == rel_type and f".method.{method_name.lower()}(" in i.from_key["id"]
    })


def test_namespace_block_usings_are_visible_only_inside_their_block():
    items = _resolve(
        """
        namespace Alpha { public class Repo { public void Save() { } } }
        namespace Beta { public class Repo { public void Save() { } } }
        """,
        """
        namespace One {
            using Alpha;
            using H = System.Net.Http.HttpClient;
            public class A { public void Run(Repo r, H h) { r.Save(); h.CancelPendingRequests(); } }
        }
        namespace Two {
            using Beta;
            using H = System.Text.StringBuilder;
            public class B { public void Go(Repo r, H h) { r.Save(); h.Clear(); } }
        }""",
    )
    # Each block's `using` decides its own `Repo` and its own `H` -- the second block's directives
    # used to overwrite the first's for the whole file.
    assert _calls_from(items, "Run") == [
        "csharp://demo/ns/alpha.class.repo.method.save()",
        "extern://csharp/System.Net.Http.HttpClient.CancelPendingRequests",
    ]
    assert _calls_from(items, "Go") == [
        "csharp://demo/ns/beta.class.repo.method.save()",
        "extern://csharp/System.Text.StringBuilder.Clear",
    ]


def test_global_using_alias_is_visible_in_every_file():
    items = _resolve(
        "global using Http = System.Net.Http.HttpClient;",
        """
        namespace Acme.App {
            public class Svc { public void Run() { Http h = new(); h.CancelPendingRequests(); } }
        }""",
    )
    assert _placeholder_ids(items) == ["extern://csharp/System.Net.Http.HttpClient.CancelPendingRequests"]


def test_query_range_variable_does_not_outlive_its_query():
    items = _resolve("""
        using System.Net.Http;
        namespace Acme.Data {
            public class Repo { public object[] Items() => null; }
            public class Other { public object[] Items() => null; }
            public class Svc {
                HttpClient client;
                Repo repo;
                public void Run(object[] clients) {
                    var q = from client in clients select client;
                    client.CancelPendingRequests();
                }
                public void Source() { var q = from repo in repo.Items() select repo; }
            }
        }""")
    # After the query, `client` is the HttpClient field again (it used to stay an untyped local).
    assert _calls_from(items, "Run") == ["extern://csharp/System.Net.Http.HttpClient.CancelPendingRequests"]
    # A range variable is not in scope in its own source: `repo.Items()` is the Repo FIELD's call.
    # Bound early, `repo` would be untyped and `Items` ambiguous (Repo/Other) -> no edge.
    assert _calls_from(items, "Source") == ["csharp://demo/ns/acme.data.class.repo.method.items()"]


def test_local_function_type_parameter_receiver_is_not_a_placeholder():
    items = _resolve("""
        namespace Acme.App {
            public class Svc {
                public void Run() {
                    void Local<TItem>(TItem x) { x.Missing(); }
                }
            }
        }""")
    assert _placeholder_ids(items) == []


def test_local_function_type_parameter_is_scoped_to_that_function():
    items = _resolve("""
        namespace Acme.App {
            public class Svc {
                public void Run(System.Text.StringBuilder b) {
                    b.Clear();
                    void Local<StringBuilder>(StringBuilder x) { x.Missing(); }
                }
            }
        }""")
    # The local function's `StringBuilder` type parameter is not in scope at `b.Clear()`.
    assert _calls_from(items, "Run") == ["extern://csharp/System.Text.StringBuilder.Clear"]


def test_dynamic_receivers_are_untyped():
    items = _resolve("""
        namespace Acme.App {
            public class Svc {
                dynamic _d;
                public void Run(dynamic x) { x.Missing(); _d.Other(); }
                public void Lambda() { System.Action<dynamic> f = (dynamic y) => y.Third(); }
            }
        }""")
    assert _placeholder_ids(items) == []


def test_qualified_receiver_type_never_binds_a_same_named_project_type():
    items = _resolve("""
        namespace Acme.Text {
            public class StringBuilder { public void Build() { } }
        }
        """, """
        namespace Acme.App {
            public class Svc {
                public void Run() {
                    System.Text.StringBuilder b = new(); b.Build();
                    Acme.Text.StringBuilder mine = new(); mine.Build();
                }
            }
        }""")
    assert _calls_from(items, "Run") == [
        "csharp://demo/ns/acme.text.class.stringbuilder.method.build()",  # `mine` only
        "extern://csharp/System.Text.StringBuilder.Build",  # `b`: the BCL type, as written
    ]


def test_aliased_project_receiver_resolves_for_instance_and_static_calls():
    items = _resolve("""
        namespace Acme.Data {
            public class Repo { public void Save() { } public static Repo Create() => null; }
            public class Other { public void Save() { } }
        }
        """, """
        using R = Acme.Data.Repo;
        namespace Acme.App {
            public class Svc {
                public void Run() { R r = new(); r.Save(); }
                public void Make() { R.Create(); }
            }
        }""")
    assert _calls_from(items, "Run") == [SAVE]
    assert _calls_from(items, "Make") == ["csharp://demo/ns/acme.data.class.repo.method.create()"]


def test_no_extension_binding_on_typed_receivers():
    items = _resolve("""
        namespace Acme {
            public class Box { public void Mark(int n) { } }
            public class Crate { }
            public static class BoxExt {
                public static void Mark(this Box b) { }
                public static void Seal(this Box b) { }
            }
            public class Svc {
                public void NoArgs(Box box) { box.Mark(); }
                public void OneArg(Box box) { box.Mark(1); }
                public void Unrelated(Crate c) { c.Seal(); }
            }
        }""")
    # `box.Mark()` fits no instance Mark -> no edge (never the arity-mismatched `Mark(int)`, never
    # a guessed extension); `box.Mark(1)` is the instance method; `c.Seal()` binds nothing.
    assert _calls_from(items, "NoArgs") == []
    assert _calls_from(items, "OneArg") == ["csharp://demo/ns/acme.class.box.method.mark(int)"]
    assert _calls_from(items, "Unrelated") == []
    assert _placeholder_ids(items) == []


def test_untyped_receiver_never_binds_an_extension_method():
    items = _resolve("""
        namespace Acme {
            public static class Ext { public static void Frob(this object o) { } }
            public class Svc { public void Run() { var x = Make(); x.Frob(); } object Make() => null; }
        }""")
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.class.svc.method.make()"]


def test_nullable_value_type_receiver_is_system_nullable():
    items = _resolve("""
        using Date = System.DateTime;
        namespace Acme.App {
            public struct Money { }
            public class Svc {
                public void Keyword(int? n) { n.GetValueOrDefault(); }
                public void Qualified(System.Int32? n) { n.GetValueOrDefault(); }
                public void QualifiedStruct(System.DateTime? d) { d.GetValueOrDefault(); }
                public void Aliased(Date? d) { d.GetValueOrDefault(); }
                public void ProjectStruct(Money? m) { m.GetValueOrDefault(); }
                public void Reference(string? s) { s.Trim(); }
                public void QualifiedReference(System.String? t) { t.Trim(); }
            }
        }""")
    nullable = ["extern://csharp/System.Nullable.GetValueOrDefault"]
    for method in ("Keyword", "Qualified", "QualifiedStruct", "Aliased", "ProjectStruct"):
        assert _calls_from(items, method) == nullable, method
    # `string?` is a reference annotation: still System.String.
    assert _calls_from(items, "Reference") == ["extern://csharp/System.String.Trim"]
    assert _calls_from(items, "QualifiedReference") == ["extern://csharp/System.String.Trim"]


def test_http_shaped_call_on_a_project_receiver_is_a_call_not_a_route():
    items = _resolve("""
        using System.Net.Http;
        namespace Acme.App {
            public class Store { public object GetAsync<T>(string key) => null; }
            public class Svc {
                Store store; HttpClient http;
                public void Run() { store.GetAsync<int>("cache/items"); }
                public void Fetch() { http.GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS", "Run") == ["csharp://demo/ns/acme.app.class.store.method.getasync(string)"]
    assert _edges_from(items, "CALLS_API", "Run") == []
    assert _edges_from(items, "CALLS_API", "Fetch") == ["extern://http/GET:/api/items"]


def test_untyped_receiver_does_not_bind_httpclient_method_names():
    items = _resolve("""
        namespace Acme.App {
            public class Repo { public object GetAsync(string url) => null; }
            public class Svc {
                public void Run(string url) { var client = Make(); client.GetAsync(url); }
                object Make() => null;
            }
        }""")
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.app.class.svc.method.make()"]


def test_static_call_on_an_external_type_name_is_a_placeholder_not_a_project_method():
    items = _resolve("""
        namespace Acme.App {
            public class Parser { public int Parse(string s) => 0; }
            public static class StrExt { public static int TryParse(this string s, string t, out int v) { v = 0; return 0; } }
            public class Svc {
                public void Run(string s) { var p = Make(); p.Parse(s); }
                public void Static(string s) { Int32.TryParse(s, out var v); }
                object Make() => null;
            }
        }""")
    make = "csharp://demo/ns/acme.app.class.svc.method.make()"
    # An instance can't call a static `Parse`, so the unique project instance `Parse` binds.
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.app.class.parser.method.parse(string)", make]
    # `Int32.TryParse(s, out v)` (two arguments, like the extension's after `this`) is the BCL call.
    assert _calls_from(items, "Static") == ["extern://csharp/System.Int32.TryParse"]


def test_typed_receiver_skips_a_nearer_overload_that_cannot_take_the_arguments():
    items = _resolve("""
        namespace Acme.App {
            public class Base { public void Work() { } }
            public class Derived : Base { public void Work(int n) { } }
            public class Svc {
                public void Run(Derived d) { d.Work(); d.Work(1); }
            }
        }""")
    assert _calls_from(items, "Run") == [
        "csharp://demo/ns/acme.app.class.base.method.work()",
        "csharp://demo/ns/acme.app.class.derived.method.work(int)",
    ]


def test_inherited_member_type_is_read_in_its_declaring_files_usings():
    items = _resolve(
        """
        namespace Alpha { public class Repo { public void Save() { } } }
        namespace Beta { public class Repo { public void Save() { } } }
        """,
        """
        using Alpha;
        namespace Lib { public class Base { protected Repo _repo; } }
        """,
        """
        using Beta;
        namespace Lib { public class Derived : Base { public void Run() { _repo.Save(); } } }
        """,
    )
    assert _calls_from(items, "Run") == ["csharp://demo/ns/alpha.class.repo.method.save()"]


def test_deconstructed_locals_shadow_same_named_fields():
    items = _resolve(REPO, """
        namespace Acme.Data {
            public class Svc {
                Repo repo;
                public void Run() { var (repo, other) = Make(); repo.Save(); }
                (object, object) Make() => default;
            }
        }""")
    # `repo` is the untyped deconstructed local, not the Repo field (Save is ambiguous -> no edge).
    assert SAVE not in _calls_from(items, "Run")


def test_each_part_of_a_partial_type_sees_its_own_files_usings():
    items = _resolve(
        """
        using System.Text;
        namespace Acme { public partial class Model { public void Build(StringBuilder b) { b.Clear(); } } }
        """,
        """
        namespace Acme { public partial class Model { public void Other() { } } }
        """,
    )
    assert _placeholder_ids(items) == ["extern://csharp/System.Text.StringBuilder.Clear"]


# -- Review follow-ups, round 2 (PR #963) ------------------------------------------------------


def test_partial_parts_in_one_file_keep_their_own_namespace_block_usings():
    items = _resolve("""
        namespace Acme {
            using H = System.Net.Http.HttpClient;
            public partial class Model { public void A(H h) { h.CancelPendingRequests(); } }
        }
        namespace Acme {
            using H = System.Text.StringBuilder;
            public partial class Model { public void B(H h) { h.Clear(); } }
        }""")
    assert _calls_from(items, "A") == ["extern://csharp/System.Net.Http.HttpClient.CancelPendingRequests"]
    assert _calls_from(items, "B") == ["extern://csharp/System.Text.StringBuilder.Clear"]


def test_static_receiver_lookup_follows_the_callers_imports():
    items = _resolve("""
        namespace Alpha { public class Repo { public static void Create() { } } }
        namespace Beta { public class Repo { public static void Create() { } } }
        """, """
        using Beta;
        namespace App { public class Svc { public void Run() { Repo.Create(); } } }
        """)
    assert _calls_from(items, "Run") == ["csharp://demo/ns/beta.class.repo.method.create()"]


def test_ambiguous_static_receiver_binds_nothing():
    items = _resolve("""
        namespace Alpha { public class Repo { public static void Create() { } } }
        namespace Beta { public class Repo { public static void Create() { } } }
        """, """
        using Alpha;
        using Beta;
        namespace App { public class Svc { public void Run() { Repo.Create(); } } }
        """)
    assert _calls_from(items, "Run") == []


def test_base_type_is_resolved_as_written_and_through_imports():
    items = _resolve("""
        namespace Alpha { public class Base { public void Work() { } } }
        namespace App { public class Base { public void Work() { } } }
        """, """
        namespace App {
            public class Derived : Alpha.Base { }
            public class Svc { public void Run(Derived d) { d.Work(); } }
        }""", """
        using Alpha;
        namespace Other {
            public class Derived2 : Base { }
            public class Svc2 { public void Go(Derived2 d) { d.Work(); } }
        }""")
    assert _calls_from(items, "Run") == ["csharp://demo/ns/alpha.class.base.method.work()"]
    assert _calls_from(items, "Go") == ["csharp://demo/ns/alpha.class.base.method.work()"]


def test_instance_call_never_binds_a_static_overload():
    items = _resolve("""
        namespace Acme {
            public class Repo { public static void Save(int id) { } }
            public class Svc { public void Run(Repo r) { r.Save(1); Repo.Save(2); } }
        }""")
    # `r.Save(1)` can't be the static Save (that's a compile error in C#); `Repo.Save(2)` is.
    assert _edges_from(items, "CALLS", "Run") == ["csharp://demo/ns/acme.class.repo.method.save(int)"]
    run_calls = [i for i in items if isinstance(i, GraphEdge) and i.rel_type == "CALLS" and ".method.run(" in i.from_key["id"]]
    assert len(run_calls) == 1


def test_dotted_receiver_type_needs_a_reachable_namespace():
    items = _resolve("""
        namespace Acme.Data { public class Repo { public void Save() { } } }
        """, """
        namespace Acme { public class Svc { public void Run(Data.Repo r) { r.Save(); } } }
        """, """
        namespace Elsewhere { public class Svc2 { public void Go(Data.Repo r) { r.Save(); } } }
        """)
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.data.class.repo.method.save()"]
    # From `Elsewhere`, `Data.Repo` is not Acme.Data.Repo (no enclosing `Acme`) -> external.
    assert _calls_from(items, "Go") == ["extern://csharp/Data.Repo.Save"]


def test_visible_external_type_beats_an_unimported_project_type():
    items = _resolve("""
        namespace Vendor.Text { public class StringBuilder { public void Clear() { } } }
        """, """
        using System.Text;
        namespace App { public class Svc { public void Run(StringBuilder b) { b.Clear(); } } }
        """)
    assert _calls_from(items, "Run") == ["extern://csharp/System.Text.StringBuilder.Clear"]


def test_lowercase_alias_receiver_is_a_type_name():
    items = _resolve("""
        namespace Acme { public class Logger { public void WriteLine(string s) { } } }
        """, """
        using console = System.Console;
        namespace App { public class Svc { public void Run() { console.WriteLine("x"); } } }
        """)
    assert _calls_from(items, "Run") == ["extern://csharp/System.Console.WriteLine"]


def test_receiver_generic_arity_selects_the_project_type():
    items = _resolve("""
        namespace Acme {
            public class Repo { public void Save() { } }
            public class Repo<T> { }
            public class Svc { public void Run(Repo<int> r) { r.Save(); } }
        }""")
    assert _calls_from(items, "Run") == []


def test_dynamic_member_shadows_an_inherited_typed_one():
    items = _resolve(REPO, """
        namespace Acme.Data {
            public class Base { protected Repo repo; }
            public class Derived : Base {
                new dynamic repo;
                public void Run() { repo.Save(); }
            }
        }""")
    assert _calls_from(items, "Run") == []


def test_inherited_field_from_any_part_of_a_partial_base():
    items = _resolve(REPO, """
        namespace Acme.Data { public partial class Base { } }
        """, """
        namespace Acme.Data { public partial class Base { protected Repo repo; } }
        """, """
        namespace Acme.Data { public class Derived : Base { public void Run() { repo.Save(); } } }
        """)
    assert _calls_from(items, "Run") == [SAVE]


def test_name_only_bare_match_does_not_hide_an_http_route():
    items = _resolve("""
        namespace Acme.App {
            public class Cache { public object GetAsync(string key) => null; }
            public class ApiClient : System.Net.Http.HttpClient {
                public void Load() { GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS_API", "Load") == ["extern://http/GET:/api/items"]
    assert _edges_from(items, "CALLS", "Load") == []


# -- Review follow-ups, round 3 (PR #963) ------------------------------------------------------


def test_alias_receiver_naming_an_external_type_keeps_its_placeholder():
    items = _resolve("""
        using C = System.Console;
        namespace Acme {
            public class Box { }
            public static class BoxExt { public static void WriteLine(this Box b, string s) { } }
            public class Svc { public void Run() { C.WriteLine("x"); } }
        }""")
    assert _calls_from(items, "Run") == ["extern://csharp/System.Console.WriteLine"]


def test_constructed_generic_alias_takes_the_targets_arity():
    items = _resolve("""
        namespace Acme {
            public class Repo { public void Save() { } public static void Create() { } }
            public class Repo<T> { public void Save() { } public static void Create() { } }
        }
        """, """
        using R = Acme.Repo<int>;
        namespace App {
            public class Svc {
                public void Run(R r) { r.Save(); }
                public void Make() { R.Create(); }
            }
        }""")
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.class.repo`1.method.save()"]
    assert _calls_from(items, "Make") == ["csharp://demo/ns/acme.class.repo`1.method.create()"]


def test_captured_variable_keeps_its_type_inside_a_generic_local_function():
    items = _resolve("""
        using System.Text;
        namespace App {
            public class Svc {
                public void Run(StringBuilder b) {
                    void Local<StringBuilder>(StringBuilder own) { b.Clear(); own.Missing(); }
                }
            }
        }""")
    # `b` is captured: the local function's `StringBuilder` type parameter doesn't retype it.
    # `own` IS typed with the type parameter: no placeholder.
    assert _calls_from(items, "Run") == ["extern://csharp/System.Text.StringBuilder.Clear"]


def test_enclosing_namespaces_are_searched_nearest_first():
    items = _resolve("""
        namespace A { public class Repo { public void Save() { } } }
        namespace A.B { public class Repo { public void Save() { } } }
        namespace A.B.C { public class Svc { public void Run(Repo r) { r.Save(); } } }
        """)
    assert _calls_from(items, "Run") == ["csharp://demo/ns/a.b.class.repo.method.save()"]


def test_qualified_project_struct_nullable_is_system_nullable():
    items = _resolve("""
        namespace Acme { public struct Money { public void GetValueOrDefault() { } } }
        """, """
        namespace App { public class Svc { public void Run(Acme.Money? m) { m.GetValueOrDefault(); } } }
        """)
    assert _calls_from(items, "Run") == ["extern://csharp/System.Nullable.GetValueOrDefault"]


def test_bare_http_call_keeps_its_route_when_the_own_method_cannot_take_it():
    items = _resolve("""
        namespace Acme.App {
            public class ApiClient : System.Net.Http.HttpClient {
                public object GetAsync(int key, int flags) => null;
                public void Load() { GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS_API", "Load") == ["extern://http/GET:/api/items"]
    assert _edges_from(items, "CALLS", "Load") == []


def test_static_call_on_a_generic_parameter_binds_nothing():
    items = _resolve("""
        namespace Acme {
            public class T { public static void Create() { } }
            public class U { public static void Create() { } }
            public class Svc<T> {
                public void Run() { T.Create(); }
                public void Local() { void L<U>() { U.Create(); } }
            }
        }""")
    assert _calls_from(items, "Run") == []
    assert _calls_from(items, "Local") == []
    assert _placeholder_ids(items) == []


def test_imported_project_type_and_imported_external_type_are_ambiguous():
    items = _resolve("""
        namespace Vendor.Text { public class StringBuilder { public void Clear() { } } }
        """, """
        using System.Text;
        using Vendor.Text;
        namespace App { public class Svc { public void Run(StringBuilder b) { b.Clear(); } } }
        """)
    assert _calls_from(items, "Run") == []
    assert _placeholder_ids(items) == []


def test_tuple_and_array_type_arguments_count_as_one():
    items = _resolve("""
        namespace Acme {
            public class Repo<T> { public void Save() { } }
            public class Svc {
                public void Tuple(Repo<(int, string)> r) { r.Save(); }
                public void Array(Repo<int[,]> r) { r.Save(); }
            }
        }""")
    save = "csharp://demo/ns/acme.class.repo`1.method.save()"
    assert _calls_from(items, "Tuple") == [save]
    assert _calls_from(items, "Array") == [save]


def test_overloads_left_after_the_argument_count_bind_nothing():
    items = _resolve("""
        namespace Acme {
            public class Repo { public void M(int a) { } public void M(string a) { } }
            public class Widget { public void Frob(int a) { } public void Frob(string a) { } }
            public class Svc {
                public void Typed(Repo r) { r.M("x"); }
                public void Untyped() { var w = Make(); w.Frob("x"); }
                object Make() => null;
            }
        }""")
    assert _calls_from(items, "Typed") == []
    assert _calls_from(items, "Untyped") == ["csharp://demo/ns/acme.class.svc.method.make()"]


def test_class_receiver_does_not_reach_interface_members():
    items = _resolve("""
        namespace Acme {
            public interface IFoo { void Ping() { } }
            public class Foo : IFoo { }
            public class Svc {
                public void ViaClass(Foo f) { f.Ping(); }
                public void ViaInterface(IFoo f) { f.Ping(); }
            }
        }""")
    assert _calls_from(items, "ViaClass") == []
    assert _calls_from(items, "ViaInterface") == ["csharp://demo/ns/acme.interface.ifoo.method.ping()"]


def test_nullable_dynamic_is_untyped():
    items = _resolve("""
        namespace Acme {
            public class Svc {
                dynamic? _d;
                public void Run(dynamic? x) { x.Missing(); _d.Other(); }
            }
        }""")
    assert _placeholder_ids(items) == []


def test_only_a_visible_fitting_project_extension_suppresses_a_placeholder():
    items = _resolve("""
        namespace Hidden { public static class E1 { public static void SendAsync(this object o, int a) { } } }
        namespace Acme.Ext { public static class E2 { public static void CancelPendingRequests(this object o, int a, int b) { } } }
        namespace Acme.Ext2 { public static class E3 { public static void Dispose(this object o) { } } }
        """, """
        using System.Net.Http;
        using Acme.Ext;
        using Acme.Ext2;
        namespace App {
            public class Svc {
                public void Run(HttpClient c, HttpRequestMessage req) {
                    c.SendAsync(req);              // E1 is not imported
                    c.CancelPendingRequests();     // E2 takes two arguments
                    c.Dispose();                   // E3: visible and fitting -> could be it
                }
            }
        }""")
    assert _calls_from(items, "Run") == [
        "extern://csharp/System.Net.Http.HttpClient.CancelPendingRequests",
        "extern://csharp/System.Net.Http.HttpClient.SendAsync",
    ]


# -- Review follow-ups, round 4 (PR #963) ------------------------------------------------------


def test_receiver_naming_two_imported_project_types_binds_nothing():
    items = _resolve("""
        namespace Alpha { public class Repo { public void Save() { } public static void Create() { } } }
        namespace Beta { public class Repo { } }
        """, """
        using Alpha;
        using Beta;
        namespace App {
            public class Svc {
                public void Run(Repo r) { r.Save(); }
                public void Make() { Repo.Create(); }
            }
        }""")
    # Only Alpha.Repo has the methods, but `Repo` itself is ambiguous in C#: no edge.
    assert _calls_from(items, "Run") == []
    assert _calls_from(items, "Make") == []


def test_untyped_receiver_never_binds_another_types_private_method():
    items = _resolve("""
        namespace Acme {
            public class Hidden { private void Ping() { } }
            public class Svc { public void Run() { var x = Make(); x.Ping(); } object Make() => null; }
        }""")
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.class.svc.method.make()"]


def test_switch_expression_arm_pattern_variable_is_scoped_to_its_arm():
    items = _resolve("""
        namespace Acme {
            public class Repo { public int Read() => 0; }
            public class Other { public int Read() => 0; }
            public class Svc {
                Other item;
                public int Run(object value) => value switch { Repo item => item.Read(), _ => item.Read() };
            }
        }""")
    assert _calls_from(items, "Run") == [
        "csharp://demo/ns/acme.class.other.method.read()",
        "csharp://demo/ns/acme.class.repo.method.read()",
    ]


def test_competing_base_interface_overloads_bind_nothing():
    items = _resolve("""
        namespace Acme {
            public interface INumbers { void Ping(int n); }
            public interface IText { void Ping(string s); }
            public interface ICombined : INumbers, IText { }
            public class Svc { public void Run(ICombined i) { i.Ping("x"); } }
        }""")
    assert _calls_from(items, "Run") == []


def test_ambiguous_nullable_project_type_is_not_system_nullable():
    items = _resolve("""
        namespace Alpha { public struct Money { } }
        namespace Beta { public struct Money { } }
        """, """
        using Alpha;
        using Beta;
        namespace App { public class Svc { public void Run(Money? m) { m.GetValueOrDefault(); } } }
        """)
    assert _calls_from(items, "Run") == []
    assert _placeholder_ids(items) == []


def test_project_receiver_ambiguous_overload_is_not_a_route():
    items = _resolve("""
        namespace Acme.App {
            public class Store {
                public object GetAsync<T>(string key) => null;
                public object GetAsync<T>(string key, int flags = 0) => null;
            }
            public class Svc {
                Store store;
                public void Run() { store.GetAsync<int>("cache/items"); }
                public void Generic<T>() { T.GetAsync<int>("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS_API", "Run") == [] and _edges_from(items, "CALLS", "Run") == []
    assert _edges_from(items, "CALLS_API", "Generic") == []


def test_bare_http_call_binds_the_fitting_own_overload():
    items = _resolve("""
        namespace Acme.App {
            public class ApiClient : System.Net.Http.HttpClient {
                public object GetAsync(int key, int flags) => null;
                public object GetAsync(string url) => null;
                public void Load() { GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS", "Load") == ["csharp://demo/ns/acme.app.class.apiclient.method.getasync(string)"]
    assert _edges_from(items, "CALLS_API", "Load") == []


def test_interface_default_method_does_not_hide_a_class_callers_route():
    items = _resolve("""
        namespace Acme.App {
            public interface IRoute { object GetAsync(string url) => null; }
            public class Client : System.Net.Http.HttpClient, IRoute {
                public void Load() { GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS_API", "Load") == ["extern://http/GET:/api/items"]


def test_extension_visibility_uses_the_callers_imports_for_an_inherited_member():
    items = _resolve("""
        namespace Ext { public static class E { public static void Mark(this object o) { } } }
        """, """
        using System.Net.Http;
        namespace Lib { public class Base { protected HttpClient client; } }
        """, """
        using Ext;
        namespace Lib { public class Derived : Base { public void Run() { client.Mark(); } } }
        """)
    # `Ext` is imported where the call is written, so `client.Mark()` may be the project extension:
    # no `HttpClient.Mark` placeholder.
    assert _placeholder_ids(items) == []


# -- Review follow-ups, round 5 (PR #963) ------------------------------------------------------


def test_bare_call_in_an_overriding_class_binds_the_override():
    items = _resolve("""
        namespace Acme.App {
            public class Base : System.Net.Http.HttpClient { public virtual object GetAsync(string url) => null; }
            public class Derived : Base {
                public override object GetAsync(string url) => null;
                public void Load() { GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS", "Load") == ["csharp://demo/ns/acme.app.class.derived.method.getasync(string)"]
    assert _edges_from(items, "CALLS_API", "Load") == []


def test_private_base_method_does_not_hide_the_route():
    items = _resolve("""
        namespace Acme.App {
            public class Base : System.Net.Http.HttpClient { private object GetAsync(string url) => null; }
            public class Derived : Base { public void Load() { GetAsync("/api/items"); } }
        }""")
    assert _edges_from(items, "CALLS", "Load") == []
    assert _edges_from(items, "CALLS_API", "Load") == ["extern://http/GET:/api/items"]


def test_member_without_access_modifier_is_private():
    items = _resolve("""
        namespace Acme {
            public class Hidden { void Ping() { } }
            public class Svc { public void Run() { var x = Make(); x.Ping(); } object Make() => null; }
        }""")
    assert _calls_from(items, "Run") == ["csharp://demo/ns/acme.class.svc.method.make()"]


def test_this_call_considers_instance_methods_only():
    items = _resolve("""
        namespace Acme.App {
            public class ApiClient : System.Net.Http.HttpClient {
                public object GetAsync(string url) => null;
                public static object GetAsync(int key) => null;
                public void Load() { this.GetAsync("/api/items"); }
            }
        }""")
    assert _edges_from(items, "CALLS", "Load") == ["csharp://demo/ns/acme.app.class.apiclient.method.getasync(string)"]


_BARE = """
using static Lib.Tools;
using static Acme.Text;
namespace Acme {
    public static class Text { public static void Pad() { } public static void Hidden(int a) { } }
    public class Util { public static void Build() { } public void Guess() { } }
    public class Base { protected void Inherited() { } }
    public class Outer {
        static void Enclosing() { }
        public class Main : Base {
            public void Run() { Build(); Guess(); Pad(); Inherited(); Enclosing(); Mine(); }
            void Mine() { }
        }
    }
}
namespace Lib {
    public static class Tools { %s }
}
"""


def test_bare_call_binds_only_where_csharp_looks():
    # `Build` comes from Lib.Tools (outside the project), not from the same namespace's Util.
    items = _resolve(_BARE % "")
    ns = "csharp://demo/ns/acme.class."
    assert _calls_from(items, "Run") == sorted([
        ns + "text.method.pad()", ns + "base.method.inherited()", ns + "outer.method.enclosing()",
        ns + "outer.class.main.method.mine()",
    ])


def test_using_static_of_a_project_type_in_every_scope():
    text = "namespace Acme { public static class Text { public static void Pad() { } } public class Fake { public void Pad() { } } }"
    main = "namespace App { %s public class Main { public void Run() { Pad(); } } }"
    pad = ["csharp://demo/ns/acme.class.text.method.pad()"]
    assert _calls_from(_resolve(text, "using static Acme.Text; " + main % ""), "Run") == pad
    assert _calls_from(_resolve(text, main % "using static Acme.Text;"), "Run") == pad
    assert _calls_from(_resolve(text, "global using static Acme.Text;", main % ""), "Run") == pad
    assert _calls_from(_resolve(text, main % ""), "Run") == []


def test_chained_call_keeps_the_name_guess():
    items = _resolve(REPO, "namespace Acme.App { public class S { public void Run(string s) { s.Trim().Load(1); } } }")
    assert "csharp://demo/ns/acme.data.class.repo.method.load(int)" in _calls_from(items, "Run")


def test_a_member_an_external_base_may_have_is_not_guessed():
    # `GetBaseException` is System.Exception's; the project can't see that, only that the base isn't its own.
    text = ("namespace Acme { public static class Text { public static void Pad() { } public static void GetBaseException() { } }"
            " public class Mine : System.Exception { } public interface IOwn { } }")
    main = "using static Acme.Text; namespace App { public class Main%s { public void Run() { GetBaseException(); Pad(); } } }"
    both = ["csharp://demo/ns/acme.class.text.method.getbaseexception()", "csharp://demo/ns/acme.class.text.method.pad()"]
    assert _calls_from(_resolve(text, main % " : System.Exception"), "Run") == []
    assert _calls_from(_resolve(text, main % " : Acme.Mine"), "Run") == []  # the project's own base has one
    assert _calls_from(_resolve(text, main % " : System.IDisposable, Acme.IOwn"), "Run") == both  # interfaces give none
    assert _calls_from(_resolve(text, main % ""), "Run") == both
    # a struct's bases are interfaces only, whatever their names
    struct = "using static Acme.Text; namespace App { public struct Main : System.Contract { public void Run() { GetBaseException(); Pad(); } } }"
    assert _calls_from(_resolve(text, struct), "Run") == both
    assert _calls_from(_resolve(text, struct.replace("struct", "record struct")), "Run") == both
    assert _calls_from(_resolve(text, struct.replace("struct", "record")), "Run") == []


def test_a_using_static_is_read_where_it_is_written():
    tools = "public static class Tools { public static void Ping() { } }"
    app = "namespace App { public class Tools { } public class Main { public void Run() { Ping(); } } }"
    # the file's `Tools` is the global one, not App's
    assert _calls_from(_resolve(tools, "using static Tools; " + app), "Run") == ["csharp://demo.class.tools.method.ping()"]
    # one in the namespace block comes before the file's
    inner = "namespace App { public static class ZTools { public static void Ping() { } } }"
    main = "using static Tools; namespace App { using static ZTools; public class Main { public void Run() { Ping(); } } }"
    assert _calls_from(_resolve(tools, inner, main), "Run") == ["csharp://demo/ns/app.class.ztools.method.ping()"]


def test_a_using_static_after_a_file_scoped_namespace_is_read_inside_it():
    tools = "public static class Tools { public static void Ping() { } }"
    main = "namespace App;\nusing static Tools;\npublic class Main { public void Run() { Ping(); } }"
    assert _calls_from(_resolve(tools, "namespace App { " + tools + " }", main), "Run") == [
        "csharp://demo/ns/app.class.tools.method.ping()"]


def test_a_using_static_gives_no_protected_method():
    tools = "namespace %s { public class Tools { %s static void Ping() { } } }"
    main = "using static A.Tools; using static B.Tools; namespace B { public class Main { public void Run() { Ping(); } } }"
    for access in ("protected", "private protected"):
        assert _calls_from(_resolve(tools % ("A", access), tools % ("B", "public"), main), "Run") == [
            "csharp://demo/ns/b.class.tools.method.ping()"]


# -- `#else` branches: read as further parts of their types (#1321) ------------------------------

SERVICES = """
namespace Alpha { public class Service { public void Go() { } public static void Run() { } } }
namespace Beta { public class Service { public void Go() { } public static void Run() { } } }
"""
ALPHA, BETA = "csharp://demo/ns/alpha.class.service.method.", "csharp://demo/ns/beta.class.service.method."


def test_a_call_in_an_else_branch_is_read_with_that_branchs_fields_and_usings():
    items = _resolve(SERVICES, """
#if A
using R = Alpha.Service;
using Alpha;
using static Alpha.Service;
#else
using R = Beta.Service;
using Beta;
using static Beta.Service;
#endif
class S {
    R shared;
#if A
    R svc;
    void First() { svc.Go(); R.Run(); Service.Run(); }
#else
    Beta.Service svc;
    void Second() { svc.Go(); R.Run(); }
    void Third() { shared.Go(); Run(); }
    void Unclear() { Service.Run(); }
#endif
}""")
    assert _calls_from(items, "First") == [ALPHA + "go()", ALPHA + "run()"]
    assert _calls_from(items, "Second") == [BETA + "go()", BETA + "run()"]
    assert _calls_from(items, "Third") == [BETA + "go()", BETA + "run()"]
    assert _calls_from(items, "Unclear") == []  # both imports are seen there: no guess


def test_a_member_of_an_else_branch_stays_in_its_own_part_of_a_partial_type():
    items = _resolve(SERVICES, """
namespace N { using R = Alpha.Service; partial class C { void A() { R.Run(); } } }
namespace N { using R = Beta.Service; partial class C {
#if A
#else
    void B() { R.Run(); }
#endif
} }""")
    assert _calls_from(items, "A") == [ALPHA + "run()"]
    assert _calls_from(items, "B") == [BETA + "run()"]


def test_a_method_of_two_branches_keeps_each_ones_type_parameters_and_the_first_ones_lines():
    items = _resolve("""class T { public static void Go() { } }
class S {
#if A
    void M<T>() { T x = default; x.ToString(); T.Go(); }
#else
    void M<U>() { U x = default; x.ToString(); }
#endif
    void M() { }
}""")
    assert _calls_from(items, "M") == []
    items = _resolve("class S {\n#if A\n  void M() { }\n#else\n  static void M() { }\n#endif\n}\n")
    assert [(i.properties["line_start"], i.properties["is_static"]) for i in items
            if isinstance(i, GraphNode) and i.label == "Method"][-1] == (3, False)
    items = _resolve("class S {\n#if A\n#elif B\n  void M() { }\n#else\n  void M() {  }\n#endif\n}\n")
    assert [i.properties["line_start"] for i in items if isinstance(i, GraphNode) and i.label == "Method"][-1] == 4


def test_an_outer_types_parameters_are_known_in_every_branch():
    items = _resolve("""
#if A
class C<T> { class N { void M(T x) { x.ToString(); } } }
#else
class C<U> { class N { void Q(U x) { x.ToString(); } } }
#endif""")
    assert _calls_from(items, "M") == _calls_from(items, "Q") == []


def test_another_branchs_type_parameter_hides_no_class():
    items = _resolve("""class U { public static void Go() { } }
#if A
class C<T> { void M() { U.Go(); } }
#else
class C<U> { void N() { U.Go(); } }
#endif""")
    assert _calls_from(items, "M") == ["csharp://demo.class.u.method.go()"]
    assert _calls_from(items, "N") == []


def test_an_inherited_field_is_read_in_the_callers_branch():
    items = _resolve(SERVICES, """class Base {
#if A
    protected Alpha.Service svc;
#else
    protected Beta.Service svc;
#endif
}""", """class Derived : Base {
    void Plain() { svc.Go(); }
#if A
    void First() { svc.Go(); }
#else
    void Second() { svc.Go(); }
#endif
}""")
    assert _calls_from(items, "Plain") == _calls_from(items, "First") == [ALPHA + "go()"]
    assert _calls_from(items, "Second") == [BETA + "go()"]


def test_a_type_of_another_kind_in_an_else_branch_is_the_same_type():
    items = _resolve("""namespace N {
#if A
    public class C { public void F() { } }
#else
    public struct C { public void F() { } public void G() { } }
#endif
    class U {
        void M(C c) { c.F(); c.G(); }
#if A
        class I { public void F() { } }
#else
        struct I { public void F() { } }
#endif
        void P(I i) { i.F(); }
    }
}""")
    assert _calls_from(items, "M") == ["csharp://demo/ns/n.class.c.method.f()", "csharp://demo/ns/n.class.c.method.g()"]
    assert _calls_from(items, "P") == ["csharp://demo/ns/n.class.u.class.i.method.f()"]


def test_an_inherited_field_of_two_branches_has_its_first_branchs_type():
    items = _resolve(SERVICES, """
class Base {
#if A
    protected Alpha.Service svc;
#else
    protected Beta.Service svc;
#endif
}""", """
class Derived : Base {
#if A
    void First() { svc.Go(); }
#endif
    void Plain() { svc.Go(); }
}""")
    assert _calls_from(items, "First") == _calls_from(items, "Plain") == [ALPHA + "go()"]


def test_a_call_that_fits_an_overload_of_each_branch_goes_to_the_first_branchs():
    items = _resolve("""class S {
#if A
    void Check(Zed z) { }
#else
    void Check(Any a) { }
#endif
    void M(object o) { Check(o); }
}""")
    assert _calls_from(items, "M") == ["csharp://demo.class.s.method.check(zed)"]


def test_a_method_of_two_branches_has_the_first_ones_parameters_and_shape():
    items = _resolve("class S {\n#if A\n  void M(int first) { }\n#else\n  void M(int later) { }\n#endif\n}\n")
    assert [i.to_key["id"].rsplit(".", 1)[-1] for i in items if isinstance(i, GraphEdge) and i.rel_type == "HAS_PARAMETER"] == [
        "first"]
    # an earlier file's `#else` doesn't replace how the first branch's declaration is called
    items = _resolve("partial class S {\n#if A\n#else\n  public static void Ping(int x) { }\n#endif\n}\n",
                     "partial class S { public static void Ping(int x = 0) { } }\nclass U { void M() { S.Ping(); } }\n")
    assert _calls_from(items, "M") == ["csharp://demo.class.s.method.ping(int)"]
