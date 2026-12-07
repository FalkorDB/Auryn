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


def test_project_extension_method_on_an_external_typed_local():
    items = _resolve("""
        using Microsoft.Extensions.DependencyInjection;
        namespace Acme.App {
            public static class Setup {
                public static IServiceCollection AddAcme(this IServiceCollection services) => services;
            }
            public class Program {
                public void Main() { var services = new ServiceCollection(); services.AddAcme(); services.BuildServiceProvider(); }
            }
        }""")
    assert _calls_from(items, "Main") == [
        "csharp://demo/ns/acme.app.class.setup.method.addacme(iservicecollection)",
        "extern://csharp/Microsoft.Extensions.DependencyInjection.ServiceCollection.BuildServiceProvider",
    ]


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
