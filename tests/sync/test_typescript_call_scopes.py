"""A TypeScript/JavaScript call links to what its name means where it is written, not to any project function
or method that happens to have that name."""

import pytest

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo, walk_and_assert

_BUILD = "export function build(d: number) { return d; }\n"
_JS_BUILD = "function build(d) { return d; }\nmodule.exports = { build };\n"
_STORE = ("export class Store {\n  get(key: string, fallback: number) {}\n  trim() {}\n  parse(s: string) {}\n"
          "  body(x: number) {}\n  frob(a: number, b?: number) {}\n  static make() {}\n"
          "  static has(k: string) {}\n}\n")


def _calls(graph) -> set[tuple[str, str]]:
    return {(a, b.split("/module/", 1)[-1]) for a, b in graph.ro_query(
        "MATCH (a)-[:CALLS]->(b) RETURN a.name, b.id").result_set}


def _check(connection, tmp_path, files, expected, project="app"):
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write(files).commit("one"), repo.write({"other.ts": "export const z = 1;\n"}).commit("two")]
    _assert_ran(walk_and_assert(connection, repo, tmp_path / "cache", refs, project=project, label="TS scopes",
                                check_hop=lambda graph, _ref: _assert_calls(graph, expected)))


def _assert_ran(reports) -> None:
    """An ingest that failed has no wrong links either."""
    assert [lang.error for report in reports for lang in report.languages] == [None] * len(reports)


def _assert_calls(graph, expected) -> None:
    assert _calls(graph) == expected


@pytest.mark.parametrize("caller", [
    'import { build } from "esbuild";\nexport function go() { build({}); }\n',
    'import build from "esbuild";\nexport function go() { build({}); }\n',
    'import { build } from "@acme/tools";\nexport function go() { build({}); }\n',
    'export function go(build: any) { build(1); }\n',
    'export function go({ build }: any) { [1].map((x) => build(x)); }\n',
    'export function go() { const build = pick(); build(1); }\n',
    'export function go() { for (const build of all) build(1); }\n',
    'export function go() { later(); function later() { build(1); } var build = pick(); }\n',
    'import { wrap } from "lib";\nconst build = wrap();\nexport function go() { build(1); }\n',
    'export function go() { build(1); }\n',  # a global: no other module's function is in scope
    'export function go(a: any) { a.b.build(1); a().build(2); a[0].build(3); }\n',
    'import tools from "esbuild";\nexport function go() { tools.build(1); }\n',
    # a switch's cases share one scope, and a loop header's `var` is the function's
    'import { build } from "./tools";\nexport function go(n: number) {\n'
    '  switch (n) { case 0: const build = pick(); case 1: build(1); }\n}\n',
    'import { build } from "./tools";\nexport function go() { for (var build of all) {} build(1); }\n',
    'import { Tool } from "./tools";\nexport function go() { return class Tool { x = new Tool(); }; }\n',
])
def test_a_name_that_means_something_else_is_not_linked(tmp_path, falkordb_connection, caller):
    _check(falkordb_connection, tmp_path, {"a.ts": caller, "tools.ts": _BUILD + "export class Tool { constructor() {} }\n"}, set())


@pytest.mark.parametrize("caller", [
    'const { build } = require("esbuild");\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'const { bundle: build } = require("esbuild");\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'const build = require("esbuild").build;\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'function go() { const { build } = require("esbuild"); build({}); }\nmodule.exports = go;\n',
    # the `var` is assigned after the hoisted function
    'function build() {}\nvar build = require("esbuild").build;\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'function build() {}\nvar build;\nvar build = require("esbuild").build;\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'const { build } = (require("esbuild"));\nfunction go() { build({}); }\nmodule.exports = go;\n',
])
def test_a_required_package_is_not_linked(tmp_path, falkordb_connection, caller):
    _check(falkordb_connection, tmp_path, {"a.js": caller, "b.js": _JS_BUILD}, set())


@pytest.mark.parametrize("files, target", [
    ({"a.ts": 'import { build } from "./b";\nexport function go() { build(1); }\n'}, "b.ts"),
    ({"a.ts": 'import { build as b } from "./b.js";\nexport function go() { b(1); }\n'}, "b.ts"),
    ({"a.ts": 'import { "build" as b } from "./b";\nexport function go() { b(1); }\n'}, "b.ts"),
    ({"a.js": 'const { "build": b } = require("./b");\nfunction go() { b(1); }\nmodule.exports = go;\n'}, "b.ts"),
    ({"a.ts": 'import * as tools from "./b";\nexport function go() { tools.build(1); }\n'}, "b.ts"),
    ({"a.ts": 'export async function go() { const { build } = await import("./b"); build(1); }\n'}, "b.ts"),
    ({"a.ts": 'import tools = require("./b");\nexport function go() { tools.build(1); }\n'}, "b.ts"),
    ({"a.ts": 'import { build } from "./all";\nexport function go() { build(1); }\n',
      "all.ts": 'export * from "./b";\n'}, "b.ts"),  # through a barrel
    ({"a.ts": 'export async function go() { const tools = await import("./all"); tools.build(1); }\n',
      "all.ts": 'export * from "./b";\n'}, "b.ts"),
    ({"a.ts": 'export async function go() { const { build: f } = await import("./all"); f(1); }\n',
      "all.ts": 'export * from "./b";\n'}, "b.ts"),
    # a module in parentheses or with a type
    ({"a.js": 'const { build } = (require("./b"));\nfunction go() { build(1); }\nmodule.exports = go;\n'}, "b.ts"),
    ({"a.ts": 'const { build } = require("./b") as typeof import("./b");\nexport function go() { build(1); }\n'}, "b.ts"),
    ({"a.ts": 'export async function go() { const { build } = (await import("./b")) as any; build(1); }\n'}, "b.ts"),
    ({"a.ts": 'const f = (require("./b") as any).build;\nexport function go() { f(1); }\n'}, "b.ts"),
    # a class static block keeps its `var`
    ({"a.ts": 'import { build } from "./b";\nclass C { static { var build = pick(); build(2); } }\n'
              'export function go() { build(1); }\n'}, "b.ts"),
    # its own function, though another module has one of that name
    ({"a.ts": "export function go() { build(1); }\nfunction build(d: number) {}\n"}, "a.ts"),
    ({"a.js": "function build(d) {}\nvar build;\nfunction go() { build(1); }\nmodule.exports = go;\n"}, "a.js"),
    # after a loop whose own `build` ended with it
    ({"a.ts": 'import { build } from "./b";\nexport function go() { for (const build of all) {} build(1); }\n'},
     "b.ts"),
    # the module it names, though another one has the function too
    ({"a.ts": 'import { build } from "./b";\nexport function go() { build(1); }\n', "c.ts": _BUILD}, "b.ts"),
])
def test_an_imported_function_is_linked(tmp_path, falkordb_connection, files, target):
    _check(falkordb_connection, tmp_path, {"b.ts": _BUILD, **files}, {("go", f"{target}.func.build(d)")})


@pytest.mark.parametrize("spec, path", [
    ("@/lib/b", "src/lib/b.ts"), ("~/b", "app/b.ts"), ("#b", "src/b.ts"), ("$lib/b", "src/lib/b.ts"),
    ("@lib/b", "src/lib/b.ts"),  # a tsconfig path
    ("src/lib/b", "src/lib/b.ts"),  # a tsconfig baseUrl
    ("@acme/tools", "packages/tools/src/b.ts"), ("tools", "packages/tools/index.ts"),
    ("tools", "web/tools/src/b.ts"), ("tools/lib/b", "web/tools/lib/b.ts"),
    ("app", "src/b.ts"),  # the project's own name, as its tests import it
])
def test_an_alias_or_a_workspace_package_is_linked(tmp_path, falkordb_connection, spec, path):
    caller = f'import {{ build }} from "{spec}";\nexport function go() {{ build(1); }}\n'
    _check(falkordb_connection, tmp_path, {"tests/a.ts": caller, path: _BUILD},
           {("go", f"{path}.func.build(d)")})


@pytest.mark.parametrize("module", [
    "export const build = makeBuilder();\n", "const build = memo(other);\nexport default build;\n",
])
def test_a_value_the_module_exports_is_not_another_modules_function(tmp_path, falkordb_connection, module):
    imported = "build" if "default" in module else "{ build }"
    repo = GitRepo.init(tmp_path / "repo")
    refs = {repo.write({"a.ts": f'import {imported} from "./b";\nexport function go() {{ build(1); }}\n',
                        "b.ts": module, "c.ts": _BUILD}).commit("value"): set()}
    refs[repo.write({"b.ts": 'export { build, build as default } from "./c";\n'}).commit("barrel")] = {
        ("go", "c.ts.func.build(d)")}
    value, barrel = refs
    refs[repo.write({"b.ts": module, "a.ts": f'import {imported} from "./b";\nexport function go() {{ build(2); }}\n'}
                    ).commit("value again")] = set()
    refs[repo.write({"a.ts": f'import {imported} from "./b";\nexport function go() {{ build(3); }}\n'}
                    ).commit("only the caller")] = set()
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, barrel, value], project="app",
                                label="TS value", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref])))


def test_a_package_is_not_a_folder_of_its_name(tmp_path, falkordb_connection):
    # Regression: Prometheus's `useLocalStorage` from @mantine/hooks was linked to its own hooks/useLocalStorage.
    files = {"src/a.ts": 'import { build } from "@mantine/hooks";\nexport function go() { build(1); }\n',
             "src/hooks/b.ts": _BUILD}
    _check(falkordb_connection, tmp_path, files, set())


def test_a_plain_scripts_functions_are_global(tmp_path, falkordb_connection):
    files = {"a.js": "function go() { build(1); }\n", "b.js": "function build(d) { return d; }\n",
             "m.js": 'export function other() { build(2); }\n'}
    _check(falkordb_connection, tmp_path, files, {("go", "b.js.func.build(d)"), ("other", "b.js.func.build(d)")})


@pytest.mark.parametrize("more, is_script", [
    ("function inspect(module) { return module.name; }\n", True),
    ("function fill(exports) { exports.x = 1; }\n", True),
    ("define(function (exports, module) { return () => { module.exports = 1; }; });\n", True),
    ('var module = angular.module("app");\nmodule.controller("c", 1);\n', True),
    ('function run(require) { require("./x"); }\n', True),
    ("function inspect(module) { return module.name; }\nmodule.exports = build;\n", False),
    ("{ const exports = {}; exports.x = 1; }\nexports.build = build;\n", False),
    ('function run(require) { require("./x"); }\nfunction load() { return require("./y"); }\n', False),
    ("(function () { exports.build = build; })();\n", False),
    ("var exports = module.exports = {};\nexports.build = build;\n", False),
])
def test_only_an_unbound_commonjs_name_makes_a_script_a_module(tmp_path, falkordb_connection, more, is_script):
    files = {"a.js": "function go() { build(1); }\n", "b.js": "function build(d) { return d; }\n" + more}
    _check(falkordb_connection, tmp_path, files, {("go", "b.js.func.build(d)")} if is_script else set())


@pytest.mark.parametrize("module", [
    'var m = require("./c");\nvar m = require("./b");\nvar m;\n',
    'if (x) { var m = require("./c"); } else { var m = require("./b"); }\n',
])
def test_the_last_assigned_var_counts(tmp_path, falkordb_connection, module):
    exported = "function build(d) {}\nmodule.exports = { build };\n"
    _check(falkordb_connection, tmp_path, {
        "a.js": module + "function go() { m.build(1); }\n", "b.js": exported, "c.js": exported,
        "d.js": 'var build = require("./b").build;\nvar build = pick();\nfunction other() { build(1); }\n',
    }, {("go", "b.js.func.build(d)")})


@pytest.mark.parametrize("module, target", [
    # the file's own function, after a `require` of the same name
    ('var run = require("./b").build;\nvar run = () => {};\n', "a.js.func.run()"),
    ('var { other: run, build: run } = require("./b");\n', "b.js.func.build(d)"),
])
def test_the_last_binding_of_a_repeated_name_counts(tmp_path, falkordb_connection, module, target):
    _check(falkordb_connection, tmp_path, {
        "a.js": module + "function go() { run(1); }\n",
        "b.js": "function build(d) {}\nfunction other() {}\nmodule.exports = { build, other };\n"}, {("go", target)})


def test_files_with_the_same_content_are_read_by_their_own_suffix(tmp_path, falkordb_connection):
    # they share one cached parse, whichever is read first
    code = "function build(d) {}\nclass Store { frob(a, b) {} }\n"
    repo = GitRepo.init(tmp_path / "repo")
    caller = "function go(x) { build(1); x.frob(1); }\n"
    refs = {repo.write({"a.js": caller, "b.mjs": code}).commit("mjs"): {("go", "b.mjs.class.Store.method.frob(a,b)")}}
    refs[repo.mv("b.mjs", "b.js").commit("js")] = {
        ("go", "b.js.func.build(d)"), ("go", "b.js.class.Store.method.frob(a,b)")}
    refs[repo.mv("b.js", "b.ts").commit("ts")] = {("go", "b.ts.func.build(d)")}
    mjs, js, ts = refs
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [mjs, js, ts, js, mjs], project="app",
                                label="TS suffix", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref])))


def test_a_declared_variable_is_the_environments(tmp_path, falkordb_connection):
    # `declare var require` only gives Node's own a type
    _check(falkordb_connection, tmp_path, {
        "a.ts": "function go() { build(1); }\n",
        "b.ts": 'declare var require: any;\nvar x = require("./x");\nfunction build(d: number) {}\n'}, set())


def test_a_namespace_hides_a_global_class(tmp_path, falkordb_connection):
    _check(falkordb_connection, tmp_path, {
        "a.ts": "namespace Cache { export const size = 1; }\nexport function go() { Cache.get(1); build(1); }\n"
                "function build(d: number) {}\nnamespace build { export const x = 1; }\n",
        "b.ts": "class Cache { static get(k: number) {} }\n", "c.ts": "export class D { get(k: number) {} }\n",
    }, {("go", "a.ts.func.build(d)")})


@pytest.mark.parametrize("call", [
    "x.trim()", "x.get(1)", "JSON.parse(x)", "x.y.trim()", "console.body(1)",
    "x.body()", "x.body(1, 2)", "x.frob()", "x.frob(1, 2, 3)",  # argument counts the method can't take
])
def test_an_unknown_receiver_is_not_linked_to_a_built_ins_name_or_an_unfit_method(tmp_path, falkordb_connection, call):
    _check(falkordb_connection, tmp_path, {"a.ts": f"export function go(x) {{ {call}; }}\n", "s.ts": _STORE}, set())


@pytest.mark.parametrize("call", ["x.then()", "x.catch()", "x.finally()"])
def test_a_promise_callback_left_out_is_still_a_built_ins_call(tmp_path, falkordb_connection, call):
    # Review (#1267): the Promise callbacks are optional, so `p.then()` is a built-in's call too
    tasks = "export class Task {\n  then() {}\n  catch() {}\n  finally() {}\n}\n"
    _check(falkordb_connection, tmp_path, {"a.ts": f"export function go(x) {{ {call}; }}\n", "t.ts": tasks}, set())


@pytest.mark.parametrize("receiver, call, method", [
    ("x", "x.get('k', 1)", "get(key,fallback)"),  # no built-in `get` takes two arguments
    ("x", "x.parse(1)", "parse(s)"), ("x", "x.frob(1)", "frob(a,b)"), ("x", "x.frob(...x)", "frob(a,b)"),
    ("x: Store", "x.trim()", "trim()"), ("x", "Store.make()", "make()"),
    ("x", "Store.has(1)", "has(k)"),  # the class's static method, though it is a built-in's name
])
def test_a_method_call_that_fits_is_linked(tmp_path, falkordb_connection, receiver, call, method):
    caller = f'import {{ Store }} from "./s";\nexport function go({receiver}) {{ {call}; }}\n'
    _check(falkordb_connection, tmp_path, {"a.ts": caller, "s.ts": _STORE}, {("go", f"s.ts.class.Store.method.{method}")})


@pytest.mark.parametrize("caller, expected", [
    ("class Map { static get(k) {} }\nexport function go(k) { Map.get(k); }\n", {("go", "a.ts.class.Map.method.get(k)")}),
    ('import { Map } from "immutable";\nexport function go(k) { Map.get(k); }\n', set()),
    ("export function go(k, Store) { Store.has(k); }\n", set()),
    # an instance method is no answer for a call on the class
    ('import { Store } from "./s";\nexport function go(k) { Store.frob(k); }\n', set()),
    ('import * as Store from "./s";\nexport function go(k) { Store.has(k); }\n', set()),
])
def test_a_class_receiver_means_that_class(tmp_path, falkordb_connection, caller, expected):
    _check(falkordb_connection, tmp_path, {"a.ts": caller, "s.ts": _STORE}, expected)


def test_a_function_expressions_own_name_is_the_function(tmp_path, falkordb_connection):
    files = {"a.ts": "export const run = function run() { run(); };\n"
                     "export function go() { const build = function build() { build(); }; build(); }\n", "b.ts": _BUILD}
    _check(falkordb_connection, tmp_path, files, {("run", "a.ts.func.run()")})


def test_a_parameter_hides_the_namespaces_component(tmp_path, falkordb_connection):
    files = {"a.tsx": "namespace N {\n  export function Card() {}\n  export function Page(Card: any) { return <Card />; }\n"
                      "  export function Own() { return <Card />; }\n}\n"}
    _check(falkordb_connection, tmp_path, files, {("Own", "a.tsx.func.N.Card()")})


@pytest.mark.parametrize("suffix", ["mjs", "cjs", "mts", "cts"])
def test_a_file_named_as_a_module_declares_no_globals(tmp_path, falkordb_connection, suffix):
    _check(falkordb_connection, tmp_path, {"a.js": "function go() { build(1); }\n",
                                           f"b.{suffix}": "function build(d) {}\n"}, set())


def test_an_interface_receiver_is_not_linked_to_another_class(tmp_path, falkordb_connection):
    files = {"a.ts": "interface Ctx { frob(a: number): void }\nexport function go(x: Ctx) { x.frob(1); }\n", "s.ts": _STORE}
    _check(falkordb_connection, tmp_path, files, set())


def test_a_callbacks_parameter_has_not_the_outer_ones_type(tmp_path, falkordb_connection):
    caller = ("export function go(x: Store, y: Store) {\n  all.map((x: Item) => { x.trim(); y.make(); });\n"
              "  { const y = 1; y.frob(1, 2, 3); } { const x = require('external'); x.has('k'); x.frob(1); }\n}\nexport function own(x: Store) { all.map(() => x.trim()); }\n")
    _check(falkordb_connection, tmp_path, {"a.ts": 'import { Store } from "./s";\n' + caller, "s.ts": _STORE},
           {("go", "s.ts.class.Store.method.make()"), ("own", "s.ts.class.Store.method.trim()")})


def test_a_librarys_class_or_component_is_not_the_projects(tmp_path, falkordb_connection):
    own = {"card.tsx": "export function Card() {}\n",
           "store.ts": "export class Store { constructor() {} save() {} }\n"}
    library = ('import { Card } from "@mantine/core";\nimport { Store } from "redux";\n'
               "export class Mine extends Store {}\n"
               "export function go(s: Store) { new Store(); s.save(); return <Card />; }\n")
    _check(falkordb_connection, tmp_path, {**own, "a.tsx": library}, set())
    ours = library.replace("@mantine/core", "./card").replace("redux", "./store")
    _check(falkordb_connection, tmp_path / "own", {**own, "a.tsx": ours}, {
        ("go", "card.tsx.func.Card()"), ("go", "store.ts.class.Store.method.constructor()"),
        ("go", "store.ts.class.Store.method.save()")})


def test_a_module_that_appears_or_goes_relinks_its_importers(tmp_path, falkordb_connection):
    # The importers don't change, and no edge ties them to a module that isn't there yet.
    repo = GitRepo.init(tmp_path / "repo")
    refs = {}
    refs[repo.write({
        "src/a.ts": 'import { fresh } from "./late";\nexport function rel() { fresh(1); }\n',
        "src/p.ts": 'import { build } from "@acme/tools";\nexport function pkg() { build(1); }\n',
        "src/r.js": 'const { build } = require("@acme/tools");\nfunction req() { build(1); }\nmodule.exports = req;\n',
        "lib/b.ts": _BUILD}).commit("no tools, no late")] = set()
    linked = {(n, "lib/b.ts.func.build(d)") for n in ("pkg", "req")}
    refs[repo.write({"packages/tools/index.ts": 'export * from "../../lib/b";\n'}).commit("tools")] = linked
    refs[repo.write({"src/late.ts": "export function fresh(n: number) {}\n"}).commit("late")] = {
        *linked, ("rel", "src/late.ts.func.fresh(n)")}

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs)], project="app",
                    label="TS relink", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref]))


@pytest.mark.parametrize("caller", [
    'import { build } from "./b";\nexport function go() { build(1); }\n',
    'const { build } = require("./b");\nfunction go() { build(1); }\nmodule.exports = go;\n',
])
def test_a_module_that_an_import_now_prefers_relinks_it(tmp_path, falkordb_connection, caller):
    # `./b` means `b.js` until `b.ts` exists: a barrel, so which `build` it re-exports is ambiguous by name.
    repo = GitRepo.init(tmp_path / "repo")
    linked = {("go", "b.js.func.build(d)")}
    refs = {repo.write({"a.js": caller, "b.js": "export function build(d) {}\n", "c.ts": _BUILD}).commit("js"): linked}
    refs[repo.write({"b.ts": 'export * from "./c";\n'}).commit("ts")] = set()
    js, ts = refs
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [js, ts, js, ts], project="app",
                    label="TS preferred module", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref]))


def test_a_graph_that_does_not_know_which_files_are_scripts_keeps_their_links(tmp_path, falkordb_connection):
    # Regression: a graph written before Module._is_script would lose `go -> build` when only `a.js` changed.
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({"a.js": "function go() { build(1); }\n", "b.js": "function build(d) {}\n"}).commit("one")
    second = repo.write({"a.js": "function go() { build(2); }\n"}).commit("two")
    graph = fresh_graph(falkordb_connection, "old")
    try:
        ingest_repo(GraphWriter(graph), repo, first, tmp_path / "cache", "app")
        graph.query("MATCH (m:Module) SET m._is_script = NULL, m._import_specs = NULL")
        _assert_ran([ingest_repo(GraphWriter(graph), repo, second, tmp_path / "cache", "app")])
        _assert_calls(graph, {("go", "b.js.func.build(d)")})
    finally:
        drop(graph)
