"""A change re-resolves the TypeScript/JavaScript files that looked a name up in the whole project, though no
edge ties them to the changed file (their Module's `_resolution_refs`)."""

import pytest

from ._helpers import GitRepo, walk_and_assert
from .test_typescript_call_scopes import _BUILD, _STORE, _assert_calls, _assert_ran


_GO = "export function go(x: any) { x.frob(1); }\n"
_FROB = "export class %s { frob(a: number) {} }\n"
_LINK = ("go", "b.ts.class.B.method.frob(a)")


@pytest.mark.parametrize("caller, one, other, target", [
    # an unknown receiver's method, unique or not in the whole project
    (_GO, _FROB % "B", _FROB % "C", _LINK),
    # an import through a barrel, a tsconfig alias, a workspace package
    ('import { build } from "./all";\nexport function go() { build(1); }\n', _BUILD, _BUILD,
     ("go", "b.ts.func.build(d)")),
    ('import { build } from "@/b";\nexport function go() { build(1); }\n', _BUILD, _BUILD,
     ("go", "b.ts.func.build(d)")),
    # module-level code, a class a barrel exports, a component
    ('import { build } from "@/b";\nbuild(1);\n', _BUILD, _BUILD, ("a.tsx", "b.ts.func.build(d)")),
    ('import { S } from "./all";\nexport function go() { new S(); }\n', "export class S { constructor() {} }\n",
     "export class S {}\n", ("go", "b.ts.class.S.method.constructor()")),
    ('import { Card } from "./all";\nexport function go() { return <Card />; }\n', "export function Card() {}\n",
     "export class Card { render() {} }\n", ("go", "b.ts.func.Card()")),
])
def test_a_same_named_declaration_elsewhere_relinks_untouched_callers(tmp_path, falkordb_connection, caller, one,
                                                                       other, target):
    # Regression: the caller was looked at again only if it already pointed at a changed file, so it kept its
    # link when a second declaration made the name ambiguous, and got none when the first one appeared.
    repo = GitRepo.init(tmp_path / "repo")
    refs = {}
    refs[repo.write({"a.tsx": caller, "all.ts": 'export * from "./src";\n', "z.ts": "export const z = 1;\n"}
                    ).commit("none")] = set()
    refs[repo.write({"b.ts": one}).commit("one")] = {target}
    refs[repo.write({"c.ts": other}).commit("two")] = set()
    none, first, both = refs
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [none, first, both, first, none, both, first],
                    project="app", label="TS new callee", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref]))


def _walk_versions(connection, tmp_path, base, versions):
    """Commit `base`, then each version's files in turn, and drive one graph through them and back; returns the
    reports of the way there."""
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write(base).commit("base"), *(repo.write(v).commit(str(i)) for i, v in enumerate(versions))]
    reports = walk_and_assert(connection, repo, tmp_path / "cache", [*refs, *reversed(refs)], project="app",
                              label="TS versions")
    _assert_ran(reports)
    return reports


@pytest.mark.parametrize("base, versions", [
    # a method whose parameters (not its id) change what a call can be: `frob(a)` -> `frob(a?)`
    ({"a.ts": "export function go(x: any) { x.frob(); }\n", "b.ts": _FROB % "B"},
     [{"b.ts": "export class B { frob(a?: number) {} }\n"}]),
    # a plain script, whose functions are global, becomes a module
    ({"a.js": "function go() { build(1); }\n", "b.js": "function build(d) {}\n"},
     [{"b.js": "function build(d) {}\nmodule.exports = build;\n"}]),
    # one of two identical declarations goes: they are one node, so one candidate, before and after
    ({"a.js": "function go() { build(1); }\n", "b.js": "function build(d) {}\nfunction build(d) {}\n"},
     [{"b.js": "function build(d) {}\n"}]),
    ({"a.ts": 'import { S } from "./all";\nexport function go(x) { x.frob(1); new S(); }\n',
      "all.ts": 'export * from "./b";\n',
      "b.ts": "export class S { constructor() {} frob(a) {} frob(a) {} }\ninterface T {}\ninterface T {}\n",
      "c.ts": "export function use(t: T): T {}\n"},
     [{"b.ts": "export class S { constructor() {} frob(a) {} }\ninterface T {}\n"}]),
    # a second method of the name in the same class, before the one the class's own table keeps
    ({"a.ts": "server.addService(desc, { put: B.prototype.frob });\n", "b.ts": "export class B { frob(b) {} }\n"},
     [{"b.ts": "export class B { frob(a) {} frob(b) {} }\n"}]),
    # a `require`d module's name turns from another module's function into a value
    ({"a.js": 'const { build } = require("./b");\nfunction go() { build(1); }\nmodule.exports = go;\n',
      "b.js": 'module.exports = require("./c");\n', "c.js": "function build(d) {}\nmodule.exports = { build };\n"},
     [{"b.js": "const build = memo(1);\nmodule.exports = { build };\n"}]),
    # the same behind a barrel, where the importer has no edge to the module: a function, a value, a function
    ({"a.ts": 'import { build } from "./all";\nexport function go() { build(1); }\n', "all.ts": 'export * from "./b";\n',
      "b.ts": _BUILD}, [{"b.ts": "export const build = memo(1);\n"}, {"b.ts": _BUILD}]),
    # and in the module the importer names, a barrel for another one before and after
    ({"a.ts": 'import { build } from "./b";\nexport function go() { build(1); }\n', "b.ts": 'export * from "./c";\n',
      "c.ts": _BUILD}, [{"b.ts": "export const build = memo(1);\n"}, {"b.ts": 'export * from "./c";\n'}]),
    # what a class of a `require`d or `import()`ed module, which has no IMPORTS edge, gains: a constructor, `render`
    ({"a.ts": 'export async function go() { const { S } = await import("./b"); new S(); }\n',
      "b.ts": "export class S {}\n"}, [{"b.ts": "export class S { constructor() {} }\n"}]),
    ({"a.js": 'const { S } = require("./b");\nfunction go() { new S(); }\nmodule.exports = go;\n',
      "b.js": "class S {}\nmodule.exports = { S };\n"},
     [{"b.js": "class S { constructor() {} }\nmodule.exports = { S };\n"}]),
    ({"a.js": 'const b = require("./b");\nfunction go() { new b.S(); }\nmodule.exports = go;\n',
      "b.js": "class S {}\nmodule.exports = { S };\n"},
     [{"b.js": "class S { constructor() {} }\nmodule.exports = { S };\n"}]),
    ({"a.jsx": 'const { Card } = require("./b");\nfunction go() { return <Card />; }\nmodule.exports = go;\n',
      "b.js": "class Card {}\nmodule.exports = { Card };\n"},
     [{"b.js": "class Card { render() {} }\nmodule.exports = { Card };\n"}]),
    # a global function appears
    ({"a.js": "function go() { build(1); }\n"}, [{"b.js": "function build(d) {}\n"}]),
    # the constructor of a class a barrel exports
    ({"a.ts": 'import { S } from "./all";\nexport function go() { new S(); }\n', "all.ts": 'export * from "./b";\n',
      "b.ts": "export class S {}\n"}, [{"b.ts": "export class S { constructor() {} }\n"}]),
    # a component's `render` stops being static, its id unchanged: through a barrel, and as a global class
    ({"a.tsx": 'import { Card } from "./all";\nexport function go() { return <Card />; }\n',
      "all.ts": 'export * from "./b";\n', "b.ts": "export class Card { static render() {} }\n"},
     [{"b.ts": "export class Card { render() {} }\n"}]),
    ({"a.jsx": "function go() { return <Card />; }\n", "b.js": "class Card { static render() {} }\n"},
     [{"b.js": "class Card { render() {} }\n"}]),
    # `super.m()` and an inherited `this.m()`
    ({"a.ts": 'import { B } from "./b";\nexport class A extends B { go() { super.m(); this.n(); } }\n',
      "b.ts": "export class B {}\n"}, [{"b.ts": "export class B { m() {} n() {} }\n"}]),
    # types: a base class, a parameter, a return, a property, an alias and an interface receiver
    ({"a.ts": "export class A extends Base { p: Prop; go(x: Arg): Ret { x.frob(1); } }\nexport type T = Alias | null;\n",
      "s.ts": _STORE}, [
        {"t.ts": "export class Base {}\nexport class Prop {}\nexport interface Arg {}\nexport enum Ret {}\n"
                 "export type Alias = string;\n"},
        {"u.ts": "export class Base {}\nexport class Prop {}\nexport interface Arg {}\nexport enum Ret {}\n"
                 "export type Alias = string;\n"}]),
    # a class declared twice in one file is one node, so its method is one candidate
    ({"a.ts": _GO, "b.ts": "export class B { frob(a: number) {} }\nclass B { frob(a: number) {} }\n"},
     [{"a.ts": "export function go(x: any) { x.frob(2); }\n"}]),
    ({"a.ts": 'import { B } from "./b";\nexport function go() { B.frob(); }\n',
      "b.ts": "export class B { static frob() {} }\nclass B { frob() {} }\n"},
     [{"a.ts": 'import { B } from "./b";\nexport function go() { B.frob(); B.frob(); }\n'}]),
    # a handler registered by name
    ({"a.ts": 'import { put } from "@/h";\nserver.addService(desc, { put: put });\n'},
     [{"h.ts": "export function put(c) {}\n"}, {"i.ts": "export function put(c) {}\n"}]),
])
def test_a_resync_equals_a_full_ingest_when_only_the_looked_up_name_changes(tmp_path, falkordb_connection, base,
                                                                           versions):
    _walk_versions(falkordb_connection, tmp_path, base, versions)


def test_a_new_name_re_reads_only_the_files_that_looked_it_up(tmp_path, falkordb_connection):
    base = {f"n{i}.ts": f"export function f{i}(x: any) {{ x.other{i}(1); }}\n" for i in range(8)}
    reports = _walk_versions(falkordb_connection, tmp_path, {**base, "a.ts": _GO}, [{"b.ts": _FROB % "B"}])
    [language] = reports[1].languages
    assert language.result.files_parsed == 2, language
