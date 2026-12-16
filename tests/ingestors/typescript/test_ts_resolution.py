"""Unit tests for the project-wide TS resolution pass (no FalkorDB): the RawFile list -> graph
nodes/edges, exercising the cross-file decisions -- relative import resolution (incl.
extensionless and cross-dialect .js), EXTENDS/IMPLEMENTS to project types only, RETURNS/
REFERENCES to project types, and CALLS resolution (bare function, receiver-typed method,
`new` -> constructor)."""

from __future__ import annotations

from auryn.ingestors.typescript.file_parser import parse_source
from auryn.ingestors.typescript import resolution
from auryn.ingestors.typescript.ids import project_id

_PROJ = project_id("demo")


def _resolve(files: dict[str, str]):
    raw = [parse_source(src.encode(), path) for path, src in files.items()]
    items = resolution.resolve(raw, _PROJ)
    nodes = [i for i in items if type(i).__name__ == "GraphNode"]
    edges = [i for i in items if type(i).__name__ == "GraphEdge"]
    return nodes, edges


def _edges(edges, rel):
    """(from-id-tail, to-id-tail, props) for every edge of a rel-type, ids shortened."""
    def tail(k):
        return k["id"].replace(_PROJ + "/module/", "").replace(_PROJ, "~")
    return {(tail(e.from_key), tail(e.to_key)): e.properties for e in edges if e.rel_type == rel}


def test_module_nodes_carry_dialect_and_declaration():
    nodes, edges = _resolve({
        "src/a.ts": "export const x = 1;",
        "src/b.js": "export function y() {}",
        "src/c.d.ts": "export interface I { n: number }",
    })
    mods = {n.properties["path"]: n.properties for n in nodes if n.label == "Module"}
    assert mods["src/a.ts"]["dialect"] == "ts" and mods["src/a.ts"]["is_declaration"] is False
    assert mods["src/b.js"]["dialect"] == "js"
    assert mods["src/c.d.ts"]["is_declaration"] is True
    # every module hangs off the Project.
    assert len(_edges(edges, "HAS_MODULE")) == 3


def test_import_resolution_relative_extensionless_and_crossdialect():
    _, edges = _resolve({
        "src/index.ts": 'import { y } from "./util";\nimport { z } from "./sub/z";',
        "src/util.js": "export function y() {}",
        "src/sub/z.ts": "export const z = 1;",
    })
    imports = _edges(edges, "IMPORTS")
    assert ("src/index.ts", "src/util.js") in imports  # extensionless -> .js (cross-dialect)
    assert ("src/index.ts", "src/sub/z.ts") in imports  # nested relative path
    # a bare/package specifier surfaces as an external placeholder Module (ADR 0004) -- the
    # dependency stays visible; no node_modules is invented.
    nodes2, edges2 = _resolve({"src/index.ts": 'import x from "react";'})
    assert _edges(edges2, "IMPORTS") == {
        ("src/index.ts", "extern://typescript/react"): {"kind": "default", "resolution": "external"}
    }
    react = next(n for n in nodes2 if n.key["id"] == "extern://typescript/react")
    assert react.label == "Module" and react.properties["resolved"] is False
    assert react.properties["origin"] == "external"


def test_extends_implements_resolve_to_project_types_only():
    _, edges = _resolve({
        "src/base.ts": "export class Component {}",
        "src/m.ts": "export interface Named { name: string }",
        "src/w.ts": (
            'import { Component } from "./base";\n'
            'import { Named } from "./m";\n'
            "export class Widget extends Component implements Named {}\n"
            "export class Orphan extends External {}"
        ),
    })
    assert ("src/w.ts.class.Widget", "src/base.ts.class.Component") in _edges(edges, "EXTENDS")
    assert ("src/w.ts.class.Widget", "src/m.ts.iface.Named") in _edges(edges, "IMPLEMENTS")
    # `External` is not a project type -> no edge (honest name resolution).
    assert not any("Orphan" in f for f, _ in _edges(edges, "EXTENDS"))


def test_calls_bare_receiver_and_new():
    _, edges = _resolve({
        "src/models.ts": "export class Store { put(v: string): void {} }",
        "src/index.ts": (
            'import { Store } from "./models";\n'
            "export function make(s: Store): Store { return new Store(); }\n"  # no explicit ctor -> new drops
            "export function helper(): void {}\n"
            "export const run = (s: Store): void => { helper(); s.put(\"x\"); };"
        ),
    })
    calls = _edges(edges, "CALLS")
    # bare call -> unique project function
    assert ("src/index.ts.func.run(s)", "src/index.ts.func.helper()") in calls
    # receiver-typed method: s: Store -> Store.put
    put = next((p for (f, t), p in calls.items() if t.endswith("Store.method.put(v)")), None)
    assert put is not None and put.get("receiver_type") == "Store"


def test_new_resolves_to_constructor_when_present():
    _, edges = _resolve({
        "src/w.ts": "export class Widget { constructor(n: number) {} }",
        "src/index.ts": (
            'import { Widget } from "./w";\n'
            "export function make(): Widget { return new Widget(1); }"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert any(t.endswith("Widget.method.constructor(n)") for (_f, t) in calls)


def test_jsx_resolves_to_function_and_class_components():
    _, edges = _resolve({
        "src/Card.tsx": "export function Card() { return <div />; }",
        "src/Panel.tsx": "export class Panel { render() { return null; } }",
        "src/page.tsx": (
            'import { Card } from "./Card";\n'
            'import { Panel } from "./Panel";\n'
            "export function Page() { return <main><Card /><Panel /></main>; }"
        ),
    })
    calls = _edges(edges, "CALLS")
    card = calls.get(("src/page.tsx.func.Page()", "src/Card.tsx.func.Card()"))
    assert card is not None and card["resolution"] == "name"
    # a class component's usage targets its render method (React invokes it), as `new X()` targets X's ctor
    assert any(f == "src/page.tsx.func.Page()" and t.endswith("Panel.method.render()") for (f, t) in calls)
    # the intrinsic <main>/<div> resolve to nothing
    assert len(calls) == 2


def test_jsx_member_and_ambiguous_tags_are_left_unresolved():
    # Emit no edge rather than a wrong one: `<Tabs.Panel>` is a property of a value, not a class method, so
    # a unique same-named method must not capture it; a component name defined twice is ambiguous.
    _, edges = _resolve({
        "src/a.tsx": "export function Dup() { return null; }",
        "src/b.tsx": "export function Dup() { return null; }",
        "src/tabs.ts": "export class Registry { Panel(): void {} }",
        "src/page.tsx": "export function Page() { return <><Dup /><Tabs.Panel /></>; }",
    })
    assert not any(f.startswith("src/page.tsx") for (f, _t) in _edges(edges, "CALLS"))


def test_jsx_same_name_function_and_class_is_left_unresolved():
    # PR #854 review: `function Card` in one file + `class Card` in another is a coin flip the deep
    # pass cannot correct (SCIP's reference to a class component is the class symbol, which the
    # overlay's callable gate skips) -- so the fast pass must not pick the function.
    _, edges = _resolve({
        "src/a.tsx": "export function Card() { return null; }",
        "src/b.tsx": "export class Card { render() { return null; } }",
        "src/page.tsx": "export function Page() { return <Card />; }",
    })
    assert not any(f.startswith("src/page.tsx") for (f, _t) in _edges(edges, "CALLS"))


def test_jsx_function_plus_duplicate_classes_is_left_unresolved():
    # class_by_name keeps only unambiguous names, so two same-named classes vanish from it -- the
    # per-name class COUNT must still block the unique function from winning (1 func + 2 classes).
    _, edges = _resolve({
        "src/a.tsx": "export function Card() { return null; }",
        "src/b.tsx": "export class Card { render() { return null; } }",
        "src/c.tsx": "export class Card { render() { return null; } }",
        "src/page.tsx": "export function Page() { return <Card />; }",
    })
    assert not any(f.startswith("src/page.tsx") for (f, _t) in _edges(edges, "CALLS"))


def test_module_scope_calls_have_the_module_as_caller():
    _, edges = _resolve({
        "src/util.ts": "export function helper(): number { return 1; }",
        "src/Card.tsx": "export function Card() { return null; }",
        "src/util.test.tsx": (
            'import { helper } from "./util";\n'
            'import { Card } from "./Card";\n'
            "describe('helper', () => { it('works', () => { helper(); render(<Card />); }); });"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("src/util.test.tsx", "src/util.ts.func.helper()") in calls
    assert ("src/util.test.tsx", "src/Card.tsx.func.Card()") in calls
    caller = next(e for e in edges if e.rel_type == "CALLS" and e.from_key["id"].endswith("src/util.test.tsx"))
    assert caller.from_label == "Module"


def test_module_scope_resolves_only_plain_calls_new_and_bare_jsx():
    # PR #854 review (galshubeli): Modules are not deep-pass callers, so a guessed module-scope edge
    # is never retired. A chained callee (`createRoot(el).render(…)`) must not degrade to the bare
    # test-utils `render`, and a member call on an untyped receiver (`app.get(…)`) must not fall back
    # to the unique project method (Cache.get). Ambiguous -> NO edge, as in #884.
    _, edges = _resolve({
        "src/test-utils.tsx": "export function render(ui: any) { return ui }",
        "src/App.tsx": "export function App() { return null; }",
        "src/main.tsx": (
            "import { App } from './App';\n"
            "createRoot(document.getElementById('root')!).render(<App />);\n"
        ),
        "src/cache.ts": "export class Cache { get(k: string) { return k } }",
        "src/server.ts": "const app = express();\napp.get('/users', (req, res) => res.send([]));\n",
    })
    calls = _edges(edges, "CALLS")
    assert not any(t.endswith("render(ui)") for (_f, t) in calls)
    assert not any(t.endswith("Cache.method.get(k)") for (_f, t) in calls)
    # the bare JSX tag in the chained call's argument still resolves from module scope
    assert ("src/main.tsx", "src/App.tsx.func.App()") in calls


def test_module_scope_plain_call_and_new_still_resolve():
    _, edges = _resolve({
        "src/util.ts": "export function setup(): void {}",
        "src/w.ts": "export class Widget { constructor(n: number) {} }",
        "src/main.ts": (
            "import { setup } from './util';\n"
            "import { Widget } from './w';\n"
            "setup();\n"
            "const w = new Widget(1);\n"
        ),
    })
    calls = _edges(edges, "CALLS")
    assert ("src/main.ts", "src/util.ts.func.setup()") in calls
    assert any(f == "src/main.ts" and t.endswith("Widget.method.constructor(n)") for (f, t) in calls)


def test_returns_and_references_to_project_types():
    _, edges = _resolve({
        "src/models.ts": "export class Store {}",
        "src/index.ts": (
            'import { Store } from "./models";\n'
            "export function make(s: Store): Store { return s; }"
        ),
    })
    returns = _edges(edges, "RETURNS")
    refs = _edges(edges, "REFERENCES")
    assert ("src/index.ts.func.make(s)", "src/models.ts.class.Store") in returns  # return type
    assert ("src/index.ts.func.make(s)", "src/models.ts.class.Store") in refs  # param type


def test_ambiguous_type_name_is_left_unresolved():
    # two project classes named `Store` -> a bare `Store` reference resolves to neither.
    _, edges = _resolve({
        "src/a.ts": "export class Store {}",
        "src/b.ts": "export class Store {}",
        "src/c.ts": 'export function f(s: Store): void {}',
    })
    assert _edges(edges, "REFERENCES") == {}


def test_doc_property_reaches_nodes():
    nodes, _ = _resolve({
        "src/widget.ts": (
            "/** Widget is drawable. */\n"
            "export class Widget {\n"
            "  /** save persists it. */\n"
            "  save(): void {}\n"
            "}\n"
            "/** make builds a Widget. */\n"
            "export function make(): void {}\n"
        ),
    })
    def by(label, name):
        return next(n for n in nodes if n.label == label and n.properties.get("name") == name)
    assert by("Class", "Widget").properties["doc"] == "Widget is drawable."
    assert by("Method", "save").properties["doc"] == "save persists it."
    assert by("Function", "make").properties["doc"] == "make builds a Widget."


def test_http_client_call_emits_route_keyed_apiendpoint_placeholder():
    # ADR 0006: an HTTP-client call materializes a route-keyed APIEndpoint placeholder (shared
    # extern://http/ namespace, resolved:false) that the caller CALLS_API -> ; the stitch hook
    # resolves it to the handler later, cross-repo. Route is normalized (lowercased, no query).
    nodes, edges = _resolve({
        "src/api.js": """
            export function load() {
                fetch("/api/Widgets/List?page=1");
                $.post("/api/Widgets/Save");
            }
        """,
    })
    endpoints = {n.key["id"]: n.properties for n in nodes if n.label == "APIEndpoint"}
    assert set(endpoints) == {
        "extern://http/ANY:/api/widgets/list",   # fetch, no verb -> ANY; query stripped; lowercased
        "extern://http/POST:/api/widgets/save",  # $.post -> POST
    }
    ep = endpoints["extern://http/ANY:/api/widgets/list"]
    assert ep["resolved"] is False and ep["route"] == "/api/widgets/list" and ep["provenance"] == "http-derived"

    calls_api = {e.to_key["id"] for e in edges if e.rel_type == "CALLS_API"}
    assert calls_api == set(endpoints)
    assert all(e.properties.get("provenance") == "http-derived" for e in edges if e.rel_type == "CALLS_API")


def test_same_named_namespace_members_are_distinct_nodes():
    # `Range.from(value)` and `Position.from(value)` (VS Code) plus a top-level `from(value)`: one id each,
    # keyed by the namespace path, so no node merges two bodies and their callers. `name` stays simple.
    nodes, edges = _resolve({"src/a.ts": (
        "export function from(value: number) { return top(); }\n"
        "export namespace Range { export function from(value: number) { return r(); } function r() {} }\n"
        "export namespace Position { export function from(value: number) { return p(); } function p() {} }\n"
        "export namespace Range.Deep { export class C {} }\n"
        "function top() {}\n"
    )})
    froms = {n.key["id"].replace(_PROJ + "/module/", ""): n.properties for n in nodes
             if n.label == "Function" and n.properties["name"] == "from"}
    assert set(froms) == {"src/a.ts.func.from(value)", "src/a.ts.func.Range.from(value)",
                          "src/a.ts.func.Position.from(value)"}
    assert froms["src/a.ts.func.Range.from(value)"]["namespace"] == "Range"
    assert "namespace" not in froms["src/a.ts.func.from(value)"]
    assert any(n.key["id"].endswith("src/a.ts.class.Range.Deep.C") for n in nodes if n.label == "Class")
    calls = set(_edges(edges, "CALLS"))
    assert calls == {("src/a.ts.func.from(value)", "src/a.ts.func.top()"),
                     ("src/a.ts.func.Range.from(value)", "src/a.ts.func.Range.r()"),
                     ("src/a.ts.func.Position.from(value)", "src/a.ts.func.Position.p()")}


def test_a_bare_name_reaches_a_namespace_member_only_from_inside_its_namespace():
    # A namespace member is not in scope outside its namespace: a module-scope or other-file `parseInt(...)`
    # is the global one, never `Hidden.parseInt`. Inside the namespace (nested ones too, walking outward) a
    # bare call does reach it, and a namespace member shadows a same-named top-level function there.
    _, edges = _resolve({
        "src/a.ts": (
            "namespace Hidden {\n"
            "  function parseInt(v: string) { return 0; }\n"
            "  export function use() { return parseInt('1') + shadow(); }\n"
            "  function shadow() { return 1; }\n"
            "  export namespace Inner { export function deep() { return parseInt('2'); } }\n"
            "  export class W { run() { return new Box(); } }\n"
            "  class Box {}\n"
            "}\n"
            "function shadow() { return 2; }\n"
            "const result = parseInt('42');\n"
            "export function outside() { return parseInt('3') + shadow(); }\n"
        ),
        "src/b.ts": "export function other() { return parseInt('4'); }\nconst b = new Box();\n",
    })
    calls = set(_edges(edges, "CALLS"))
    assert calls == {
        ("src/a.ts.func.Hidden.use()", "src/a.ts.func.Hidden.parseInt(v)"),
        ("src/a.ts.func.Hidden.use()", "src/a.ts.func.Hidden.shadow()"),
        ("src/a.ts.func.Hidden.Inner.deep()", "src/a.ts.func.Hidden.parseInt(v)"),
        ("src/a.ts.func.outside()", "src/a.ts.func.shadow()"),
    }  # no edge from module scope, `outside`, or b.ts to Hidden.parseInt / Hidden.Box


def test_heritage_inside_a_namespace_prefers_the_namespace_then_the_file_import():
    # Inside `namespace N`, `extends Base` is N's own `Base` (innermost namespace first), never the imported or
    # top-level one; a name N doesn't declare follows the file's import / same file as at top level. A
    # top-level `extends Base` never reaches `N.Base`. Merged `class I` + `interface I` in N: implements -> I.
    _, edges = _resolve({
        "src/lib.ts": "export class Base {}\nexport class Shared {}",
        "src/other.ts": "export class Shared {}",
        "src/w.ts": ('import { Base, Shared } from "./lib";\n'
                     "namespace N {\n"
                     "  class Base {}\n"
                     "  class I {}\n  interface I {}\n"
                     "  export class A extends Base implements I {}\n"
                     "  export class S extends Shared {}\n"
                     "  export namespace Inner { export class D extends Base {} }\n"
                     "}\n"
                     "export class Top extends Base {}\n"),
    })
    ext = set(_edges(edges, "EXTENDS"))
    assert ("src/w.ts.class.N.A", "src/w.ts.class.N.Base") in ext
    assert ("src/w.ts.class.N.Inner.D", "src/w.ts.class.N.Base") in ext  # walks outward to N
    assert ("src/w.ts.class.N.S", "src/lib.ts.class.Shared") in ext  # not in N -> the file's import
    assert ("src/w.ts.class.Top", "src/lib.ts.class.Base") in ext  # top level never sees N.Base
    assert ("src/w.ts.class.N.A", "src/w.ts.iface.N.I") in set(_edges(edges, "IMPLEMENTS"))


def test_base_class_resolves_through_the_import_when_its_name_is_not_unique():
    # Two modules declare `Disposable`; `extends Disposable` follows the file's import, or the same file.
    _, edges = _resolve({
        "src/lifecycle.ts": "export class Disposable { dispose() {} }\nexport interface IDisposable {}",
        "src/other.ts": "export class Disposable {}\nexport interface IDisposable {}",
        "src/w.ts": 'import { Disposable, IDisposable } from "./lifecycle";\n'
                    "export class W extends Disposable implements IDisposable {}",
        "src/local.ts": "class Disposable {}\nexport class L extends Disposable {}",
    })
    ext = _edges(edges, "EXTENDS")
    assert ("src/w.ts.class.W", "src/lifecycle.ts.class.Disposable") in ext
    assert ("src/local.ts.class.L", "src/local.ts.class.Disposable") in ext  # same-file base first
    assert ("src/w.ts.class.W", "src/lifecycle.ts.iface.IDisposable") in _edges(edges, "IMPLEMENTS")
    assert not any(b.startswith("src/other.ts") for _, b in ext)


def test_super_follows_the_imported_base_class():
    # Two modules declare `Disposable`; `super()` / `super.dispose()` reach the one the file imports.
    _, edges = _resolve({
        "src/lifecycle.ts": "export class Disposable { constructor() {} dispose() {} }",
        "src/other.ts": "export class Disposable { constructor() {} dispose() {} }",
        "src/w.ts": 'import { Disposable } from "./lifecycle";\n'
                    "export class W extends Disposable { constructor() { super(); } dispose() { super.dispose(); } }",
        "src/local.ts": "class Disposable { constructor() {} }\nexport class L extends Disposable { constructor() { super(); } }",
    })
    calls = _edges(edges, "CALLS")
    assert ("src/w.ts.class.W.method.constructor()", "src/lifecycle.ts.class.Disposable.method.constructor()") in calls
    assert ("src/w.ts.class.W.method.dispose()", "src/lifecycle.ts.class.Disposable.method.dispose()") in calls
    assert ("src/local.ts.class.L.method.constructor()", "src/local.ts.class.Disposable.method.constructor()") in calls
    assert not any(b.startswith("src/other.ts") for _, b in calls)


def test_renamed_import_qualified_base_and_merged_declaration():
    # `{ Real as Base }`: the base is the module's `Real`, not a `Base` it (or another module) also declares.
    # `implements X` takes the Interface of a merged `class X` + `interface X`. A qualified `extends m.Base`
    # / `Outer.Nested` names no bare type, so no edge (never the qualifier's class).
    _, edges = _resolve({
        "src/a.ts": "export class Real {}\nexport class Base {}\nexport class Outer {}",
        "src/other.ts": "export class Base {}\nexport class Real {}",
        "src/w.ts": 'import { Real as Base } from "./a";\nexport class W extends Base {}',
        "src/m.ts": "export class Disposable {}\nexport interface Disposable { dispose(): void }",
        "src/x.ts": 'import { Disposable } from "./m";\nexport class X implements Disposable {}',
        "src/q.ts": 'import { Outer } from "./a";\nexport class Q extends Outer.Nested {}',
    })
    ext = _edges(edges, "EXTENDS")
    assert ("src/w.ts.class.W", "src/a.ts.class.Real") in ext
    assert not any(a == "src/w.ts.class.W" and b != "src/a.ts.class.Real" for a, b in ext)
    assert ("src/x.ts.class.X", "src/m.ts.iface.Disposable") in _edges(edges, "IMPLEMENTS")
    assert not any(a == "src/q.ts.class.Q" for a, _ in ext)


def test_only_a_super_constructor_call_is_deep_blind():
    # `_deep_blind` (hidden) marks the calls scip-typescript can't see: `super(...)`. A `new X()` reaching the
    # same constructor makes it visible (None, so a resync clears a stale flag); `super.m()` gets no key.
    edges = resolution.resolve([parse_source(src.encode(), path) for path, src in {
        "src/a.ts": ("export class B { constructor() {} m() {} }\n"
                     "export class C extends B { constructor() { super(); } m() { super.m(); } }\n"
                     "export class D extends B { constructor() { super(); new B(); } }"),
    }.items()], project_id("p"))
    blind = {(e.from_key["id"].rsplit("/", 1)[-1], e.to_key["id"].rsplit("/", 1)[-1]): e.properties.get("_deep_blind", "absent")
             for e in edges if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"}
    assert blind[("a.ts.class.C.method.constructor()", "a.ts.class.B.method.constructor()")] is True
    assert blind[("a.ts.class.C.method.m()", "a.ts.class.B.method.m()")] == "absent"
    assert blind[("a.ts.class.D.method.constructor()", "a.ts.class.B.method.constructor()")] is None


def test_super_never_guesses_and_ignores_a_nested_class_super():
    # `super.flush()` with no `flush` on the base: no edge (not the project's only `flush`). A `super()` in a
    # class declared inside a method belongs to that nested class, not to the outer class's base.
    _, edges = _resolve({
        "src/a.ts": ("export class G { constructor() {} }\nexport class Other { constructor() {} }\n"
                     "export class Unrelated { flush() {} }\n"
                     "export class C extends G {\n  run() { super.flush(); }\n"
                     "  make() { class Inner extends Other { constructor() { super(); } } return new Inner(); }\n}"),
    })
    calls = _edges(edges, "CALLS")
    assert not any(b.endswith("Unrelated.method.flush()") for _, b in calls)
    assert ("src/a.ts.class.C.method.make()", "src/a.ts.class.G.method.constructor()") not in calls


def test_parenthesized_bare_base_keeps_its_edge():
    # `extends (Base)` is a bare base in parentheses -- as `extends Base`; a parenthesized qualified base or a
    # mixin call still names no bare type.
    _, edges = _resolve({
        "src/a.ts": "export class Base {}\nexport class Outer {}",
        "src/w.ts": ('import { Base, Outer } from "./a";\nexport class W extends (Base) {}\n'
                     "export class V extends ((Base)) {}\nexport class Q extends (Outer.Nested) {}\n"
                     "export class M extends (Mixin(Base)) {}"),
    })
    ext = _edges(edges, "EXTENDS")
    assert ("src/w.ts.class.W", "src/a.ts.class.Base") in ext
    assert ("src/w.ts.class.V", "src/a.ts.class.Base") in ext
    assert not any(a in ("src/w.ts.class.Q", "src/w.ts.class.M") for a, _ in ext)


def test_aliased_import_from_a_package_does_not_fall_back_to_its_exported_name():
    # `{ Real as Base } from "pkg"` names the package's `Real`; an unrelated project class `Real` (or `Base`)
    # is not it, so no edge.
    _, edges = _resolve({
        "src/a.ts": "export class Real {}\nexport class Base {}",
        "src/w.ts": 'import { Real as Base } from "pkg";\nexport class W extends Base {}',
    })
    assert not any(a == "src/w.ts.class.W" for a, _ in _edges(edges, "EXTENDS"))


def test_esm_js_specifier_resolves_to_the_ts_source():
    # ESM-style TS names the emitted file: `from "./util.js"` for util.ts (VS Code, NodeNext projects).
    _, edges = _resolve({
        "src/index.ts": ('import { y } from "./util.js";\nimport { C } from "./c.jsx";\n'
                         'import { D } from "./d.jsx";\nimport { j } from "./both.js";'),
        "src/util.ts": "export function y() {}",
        "src/c.tsx": "export class C {}",
        "src/d.d.ts": "export declare class D {}",
        "src/both.js": "export function j() {}",
        "src/both.ts": "export function j() {}",
    })
    imports = _edges(edges, "IMPORTS")
    assert ("src/index.ts", "src/util.ts") in imports
    assert ("src/index.ts", "src/c.tsx") in imports
    assert ("src/index.ts", "src/d.d.ts") in imports  # `.jsx` -> its declaration file
    assert ("src/index.ts", "src/both.js") in imports  # a real `.js` file still wins
    assert ("src/index.ts", "src/both.ts") not in imports


def test_super_in_a_namespace_reaches_the_namespace_base():
    # A namespace member's `extends B` / `super()` take the namespace's `B` over a same-named top-level one.
    _, edges = _resolve({
        "src/a.ts": ("export class B { constructor() {} }\nexport namespace N {\n"
                     "  export class B { constructor() {} }\n"
                     "  export class C extends B { constructor() { super(); } }\n}"),
    })
    calls = _edges(edges, "CALLS")
    assert ("src/a.ts.class.N.C.method.constructor()", "src/a.ts.class.N.B.method.constructor()") in calls
    assert ("src/a.ts.class.N.C.method.constructor()", "src/a.ts.class.B.method.constructor()") not in calls


def test_super_method_takes_the_callers_static_or_instance_kind():
    # `super.m()` in a static method is the base's static `m`, in an instance method its instance `m`; with
    # no base method of that kind there is no edge (not the other kind's).
    _, edges = _resolve({
        "src/a.ts": ("export class B { static m(x: number) {} m() {} static only() {} inst() {} }\n"
                     "export class C extends B {\n"
                     "  static s() { super.m(1); super.inst(); }\n"
                     "  i() { super.m(); super.only(); }\n}"),
    })
    calls = _edges(edges, "CALLS")
    assert ("src/a.ts.class.C.method.s()", "src/a.ts.class.B.method.m(x)") in calls
    assert ("src/a.ts.class.C.method.i()", "src/a.ts.class.B.method.m()") in calls
    assert ("src/a.ts.class.C.method.s()", "src/a.ts.class.B.method.m()") not in calls
    assert ("src/a.ts.class.C.method.i()", "src/a.ts.class.B.method.m(x)") not in calls
    assert ("src/a.ts.class.C.method.s()", "src/a.ts.class.B.method.inst()") not in calls
    assert ("src/a.ts.class.C.method.i()", "src/a.ts.class.B.method.only()") not in calls


def test_this_method_takes_the_callers_static_or_instance_kind():
    # In a static method `this` is the constructor, so `this.m()` is the static `m`; in an instance method the
    # instance `m`. Own class first, then the base; with no method of that kind there is no edge.
    _, edges = _resolve({
        "src/a.ts": ("export class B { static bs() {} bi() {} }\n"
                     "export class C extends B {\n"
                     "  static m(x: number) {}\n  m() {}\n  static onlyStatic() {}\n  onlyInst() {}\n"
                     "  static s() { this.m(1); this.bs(); this.onlyInst(); this.bi(); }\n"
                     "  i() { this.m(); this.bi(); this.onlyStatic(); this.bs(); }\n}"),
    })
    calls = _edges(edges, "CALLS")
    c = "src/a.ts.class.C.method."
    b = "src/a.ts.class.B.method."
    assert (c + "s()", c + "m(x)") in calls and (c + "s()", c + "m()") not in calls
    assert (c + "i()", c + "m()") in calls and (c + "i()", c + "m(x)") not in calls
    assert (c + "s()", b + "bs()") in calls and (c + "i()", b + "bi()") in calls
    assert (c + "s()", c + "onlyInst()") not in calls and (c + "s()", b + "bi()") not in calls
    assert (c + "i()", c + "onlyStatic()") not in calls and (c + "i()", b + "bs()") not in calls


def test_this_method_inherited_from_a_grandparent_keeps_its_edge():
    # Neither the own class nor the direct base has `g`: `this.g()` falls through to the unique-name lookup, as
    # before, and reaches the grandparent's `g`. Only a candidate of the wrong kind is discarded there.
    _, edges = _resolve({
        "src/a.ts": ("export class A { g() {} static sg() {} }\nexport class B extends A {}\n"
                     "export class C extends B {\n  i() { this.g(); this.sg(); }\n  static s() { this.sg(); this.g(); }\n}"),
    })
    calls = _edges(edges, "CALLS")
    c, a = "src/a.ts.class.C.method.", "src/a.ts.class.A.method."
    assert (c + "i()", a + "g()") in calls
    assert (c + "s()", a + "sg()") in calls
    assert (c + "i()", a + "sg()") not in calls and (c + "s()", a + "g()") not in calls


def test_esm_and_commonjs_typescript_files():
    """`.mts`/`.cts` (and their `.d.mts`) are TypeScript: the plain grammar (a `<T>x` cast parses),
    and an import of `./a.mjs` names the emitted file of `a.mts`."""
    from auryn.ingestors.typescript import grammar
    from auryn.ingestors.typescript.plugin import FILE_SUFFIXES
    assert {".mts", ".cts"} <= set(FILE_SUFFIXES) and grammar.is_declaration("x.d.mts")
    assert not grammar.new_parser("a.mts").parse(b"export const f = (x: unknown) => <number>x;\n").root_node.has_error
    nodes, edges = _resolve({
        "src/a.mts": "export function f(x: number) {\n  return x + 1;\n}\n",
        "src/b.cts": "import { f } from './a.mjs';\nexport function g() {\n  return f(1);\n}\n",
    })
    mods = {n.properties["path"]: n.properties for n in nodes if n.label == "Module"}
    assert mods["src/a.mts"]["dialect"] == "ts" and mods["src/b.cts"]["dialect"] == "ts"
    assert any(a.startswith("src/b.cts") and b.startswith("src/a.mts") for a, b in _edges(edges, "IMPORTS"))


def test_an_extensionless_import_never_picks_mts():
    """TypeScript never omits `.mts`/`.cts`: `./a` beside a.js and a.mts is a.js."""
    nodes, edges = _resolve({"src/a.js": "export function f() {}\n", "src/a.mts": "export function f() {}\n",
                             "src/b.ts": "import { f } from './a';\nf();\n"})
    targets = [b for a, b in _edges(edges, "IMPORTS") if a.startswith("src/b.ts")]
    assert targets and all(t.startswith("src/a.js") for t in targets)
