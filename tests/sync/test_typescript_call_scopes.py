"""A TypeScript/JavaScript call links to what its name means where it is written, not to any project function
or method that happens to have that name."""

import pytest

from ._helpers import GitRepo, walk_and_assert

_BUILD = "export function build(d: number) { return d; }\n"
_JS_BUILD = "function build(d) { return d; }\nmodule.exports = { build };\n"
_STORE = ("export class Store {\n  get(key: string, fallback: number) {}\n  trim() {}\n  parse(s: string) {}\n"
          "  body(x: number) {}\n  frob(a: number, b?: number) {}\n  static make() {}\n}\n")


def _calls(graph) -> set[tuple[str, str]]:
    return {(a, b.split("/module/", 1)[-1]) for a, b in graph.ro_query(
        "MATCH (a)-[:CALLS]->(b) RETURN a.name, b.id").result_set}


def _check(connection, tmp_path, files, expected, project="app"):
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write(files).commit("one"), repo.write({"other.ts": "export const z = 1;\n"}).commit("two")]
    walk_and_assert(connection, repo, tmp_path / "cache", refs, project=project, label="TS scopes",
                    check_hop=lambda graph, _ref: _assert_calls(graph, expected))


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
])
def test_a_name_that_means_something_else_is_not_linked(tmp_path, falkordb_connection, caller):
    _check(falkordb_connection, tmp_path, {"a.ts": caller, "tools.ts": _BUILD}, set())


@pytest.mark.parametrize("caller", [
    'const { build } = require("esbuild");\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'const { bundle: build } = require("esbuild");\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'const build = require("esbuild").build;\nfunction go() { build({}); }\nmodule.exports = go;\n',
    'function go() { const { build } = require("esbuild"); build({}); }\nmodule.exports = go;\n',
])
def test_a_required_package_is_not_linked(tmp_path, falkordb_connection, caller):
    _check(falkordb_connection, tmp_path, {"a.js": caller, "b.js": _JS_BUILD}, set())


@pytest.mark.parametrize("files, target", [
    ({"a.ts": 'import { build } from "./b";\nexport function go() { build(1); }\n'}, "b.ts"),
    ({"a.ts": 'import { build as b } from "./b.js";\nexport function go() { b(1); }\n'}, "b.ts"),
    ({"a.ts": 'import * as tools from "./b";\nexport function go() { tools.build(1); }\n'}, "b.ts"),
    ({"a.ts": 'export async function go() { const { build } = await import("./b"); build(1); }\n'}, "b.ts"),
    ({"a.ts": 'import tools = require("./b");\nexport function go() { tools.build(1); }\n'}, "b.ts"),
    ({"a.ts": 'import { build } from "./all";\nexport function go() { build(1); }\n',
      "all.ts": 'export * from "./b";\n'}, "b.ts"),  # through a barrel
    # its own function, though another module has one of that name
    ({"a.ts": "export function go() { build(1); }\nfunction build(d: number) {}\n"}, "a.ts"),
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


def test_a_package_is_not_a_folder_of_its_name(tmp_path, falkordb_connection):
    # Regression: Prometheus's `useLocalStorage` from @mantine/hooks was linked to its own hooks/useLocalStorage.
    files = {"src/a.ts": 'import { build } from "@mantine/hooks";\nexport function go() { build(1); }\n',
             "src/hooks/b.ts": _BUILD}
    _check(falkordb_connection, tmp_path, files, set())


def test_a_plain_scripts_functions_are_global(tmp_path, falkordb_connection):
    files = {"a.js": "function go() { build(1); }\n", "b.js": "function build(d) { return d; }\n",
             "m.js": 'export function other() { build(2); }\n'}
    _check(falkordb_connection, tmp_path, files, {("go", "b.js.func.build(d)"), ("other", "b.js.func.build(d)")})


@pytest.mark.parametrize("call", [
    "x.trim()", "x.get(1)", "JSON.parse(x)", "x.y.trim()", "console.body(1)",
    "x.body()", "x.body(1, 2)", "x.frob()", "x.frob(1, 2, 3)",  # argument counts the method can't take
])
def test_an_unknown_receiver_is_not_linked_to_a_built_ins_name_or_an_unfit_method(tmp_path, falkordb_connection, call):
    _check(falkordb_connection, tmp_path, {"a.ts": f"export function go(x) {{ {call}; }}\n", "s.ts": _STORE}, set())


@pytest.mark.parametrize("receiver, call, method", [
    ("x", "x.get('k', 1)", "get(key,fallback)"),  # no built-in `get` takes two arguments
    ("x", "x.parse(1)", "parse(s)"), ("x", "x.frob(1)", "frob(a,b)"), ("x", "x.frob(...x)", "frob(a,b)"),
    ("x: Store", "x.trim()", "trim()"), ("x", "Store.make()", "make()"),
])
def test_a_method_call_that_fits_is_linked(tmp_path, falkordb_connection, receiver, call, method):
    caller = f'import {{ Store }} from "./s";\nexport function go({receiver}) {{ {call}; }}\n'
    _check(falkordb_connection, tmp_path, {"a.ts": caller, "s.ts": _STORE}, {("go", f"s.ts.class.Store.method.{method}")})


def test_an_interface_receiver_is_not_linked_to_another_class(tmp_path, falkordb_connection):
    files = {"a.ts": "interface Ctx { frob(a: number): void }\nexport function go(x: Ctx) { x.frob(1); }\n", "s.ts": _STORE}
    _check(falkordb_connection, tmp_path, files, set())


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
