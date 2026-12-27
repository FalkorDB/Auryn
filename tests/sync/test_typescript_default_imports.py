"""A TypeScript/JavaScript default import links to the declaration its module exports as the default, whatever
either side calls it, and a resync follows a change of which one that is."""

import pytest

from auryn.ingestors.typescript import resolution
from auryn.ingestors.typescript.file_parser import parse_source

from ._helpers import GitRepo, walk_and_assert
from .test_typescript_call_scopes import _assert_calls, _assert_ran, _check

_GO = 'import run from "./b";\nexport function go() { run(); }\n'
_START = ("go", "b.ts.func.start()")
# a project function with the importer's name for it, and one named as the module's own `start`
_NAMESAKES = {"z.ts": "export function run() {}\n", "y.ts": "export function start() {}\n"}


@pytest.mark.parametrize("caller", [
    _GO,
    'import { default as run } from "./b";\nexport function go() { run(); }\n',
    'import run, { other } from "./b";\nexport function go() { run(); }\n',
    'import start from "./b";\nexport function go() { start(); }\n',
    'import * as b from "./b";\nexport function go() { b.default(); }\n',
    'export async function go() { const { default: run } = await import("./b"); run(); }\n',
    'const run = require("./b").default;\nexport function go() { run(); }\n',
])
def test_every_way_to_import_a_default_is_linked(tmp_path, falkordb_connection, caller):
    _check(falkordb_connection, tmp_path, {
        "a.ts": caller, "b.ts": "export default function start() {}\nexport function other() {}\n", **_NAMESAKES}, {_START})


@pytest.mark.parametrize("module", [
    "function start() {}\nexport default start;\n",
    "export default start;\nconst start = () => {};\n",
    "function start() {}\nexport default (start as any);\n",
    "export function start() {}\nexport { start as default };\n",
    "export default interface Options {}\nexport default function start() {}\n",
    "function run() {}\nfunction start() {}\nexport default start;\n",  # not its own `run`
    "function start() {}\nconst run = start as Runner;\nexport default run;\n",
    'import React, { memo } from "react";\nfunction start() {}\nexport default memo(React.forwardRef<A, B>(start)) as C;\n',
    'import { memo } from "react";\nfunction start() {}\nexport default memo(/* pure */ start);\n',
    'import * as React from "react";\nfunction start() {}\nconst Ref = React.memo(start);\nexport default Ref;\n',
])
def test_every_way_to_export_a_default_is_linked(tmp_path, falkordb_connection, module):
    _check(falkordb_connection, tmp_path, {"a.ts": _GO, "b.ts": module, **_NAMESAKES}, {_START})


@pytest.mark.parametrize("module", [
    "export default function () {}\n",  # no name, so no node
    "export default () => {};\n",
    "export default class { constructor() {} }\n",
    "export default 1;\n",
    "function start() {}\nexport default wrap(start);\n",  # `run` may not be `start`
    "function start() {}\nconst run = wrap(start);\nexport default run;\n",
    'import { memo } from "./memo";\nfunction start() {}\nexport default memo(start);\n',  # not React's
    "function run() {}\nfunction start() {}\nexport default wrap(run)(start);\n",  # wraps `start`
    "function run() {}\nexport default wrap({ run }, () => run);\n",
    "const run = wrap(start);\nconst start = wrap(run);\nexport default run;\n",
    'import run from "lib";\nexport default wrap(run);\n',
    "function run() {}\nlet start = run;\nexport default start;\n",  # it can be assigned again
    "function run() {}\nconst a = b;\nconst b = a;\nexport default a;\n",
    "function run() {}\nexport { run };\n",  # there is no default
    'import run from "lib";\nexport default run;\n',
    'export { default } from "lib";\n',
    'export * from "./z";\n',  # leaves the default out
    'export { default } from "./b";\n',  # never gets anywhere
])
def test_a_default_without_a_declaration_is_not_linked(tmp_path, falkordb_connection, module):
    _check(falkordb_connection, tmp_path, {"a.ts": _GO, "b.ts": module, **_NAMESAKES}, set())


_CARD = 'import Card from "./b";\nexport function Page() { return <Card />; }\n'
_LIB = 'import { connect, observer, withRouter, styled } from "lib";\nfunction state() {}\nfunction Card() {}\n'
_OTHER_CARD = {"z.tsx": "export function Card() {}\n"}


@pytest.mark.parametrize("module", [
    "export default observer(Card);\n",
    "export default connect(state)(Card);\n",
    "export default withRouter(connect(state)(Card));\n",
    "export default withErrors(Card, Fallback);\n",
    "export default styled(Card)`color: red`;\n",
    "const Wrapped = observer(Card);\nexport default withRouter(Wrapped);\n",
    "export { Wrapped as default };\nconst Wrapped = observer(Card);\n",
    "module.exports = observer(Card);\n",
])
def test_a_wrapped_default_is_linked_under_its_own_name(tmp_path, falkordb_connection, module):
    _check(falkordb_connection, tmp_path, {"a.tsx": _CARD, "b.tsx": _LIB + module, **_OTHER_CARD},
           {("Page", "b.tsx.func.Card()")})


def test_a_hook_made_from_a_callback_does_not_call_it(tmp_path, falkordb_connection):
    _check(falkordb_connection, tmp_path, {
        "a.ts": 'import useStyle from "./style";\nexport function go() { useStyle(); }\n',
        "style.ts": 'import { genStyleHooks } from "lib";\nfunction prepareToken() {}\n'
                    'export default genStyleHooks("Card", prepareToken);\n'}, set())


@pytest.mark.parametrize("container", [
    'import Card from "../ui/card";\nexport default connect(state)(Card);\n',
    'import { Card } from "../ui";\nexport default connect(state)(Card);\n',
    'const Card = require("../ui/card").default;\nmodule.exports = connect(state)(Card);\n',
])
def test_a_container_wraps_a_component_of_another_file(tmp_path, falkordb_connection, container):
    _check(falkordb_connection, tmp_path, {
        "a.tsx": _CARD.replace("./b", "./containers/card"), "containers/card.jsx": container,
        "ui/card.tsx": "function CardView() {}\nexport default CardView;\n",
        "ui/index.ts": 'export { default as Card } from "./card";\n', **_OTHER_CARD},
           {("Page", "ui/card.tsx.func.CardView()")})


def test_a_default_class_and_component(tmp_path, falkordb_connection):
    _check(falkordb_connection, tmp_path, {
        "a.tsx": 'import K from "./k";\nimport Btn from "./button";\nimport Old from "./old";\n'
                 "export function make(k: K) { new K(); K.of(); k.m(); }\nexport function Page() { return <Btn><Old /></Btn>; }\n"
                 "export class Sub extends K { constructor() { super(); } }\n",
        "k.ts": "export default class Klass { constructor() {} static of() {} m() {} }\n",
        "button.tsx": "export default function Button() { return null; }\n",
        "old.tsx": "class OldCard { render() { return null; } }\nexport default OldCard;\n",
        "z.ts": "export class K { constructor() {} static of() {} m() {} }\nexport function Btn() {}\n"
                "export class Old { render() {} }\n",
    }, {("make", "k.ts.class.Klass.method.constructor()"), ("make", "k.ts.class.Klass.method.of()"),
        ("make", "k.ts.class.Klass.method.m()"), ("Page", "button.tsx.func.Button()"),
        ("Page", "old.tsx.class.OldCard.method.render()"), ("constructor", "k.ts.class.Klass.method.constructor()")})


@pytest.mark.parametrize("index", [
    'export { default as Btn } from "./button";\n',
    'import Btn from "./button";\nexport { Btn };\n',
    'import X from "./button";\nexport { X as Btn };\n',
    'export { default as Btn } from "./deeper";\n',
])
def test_an_index_file_passes_a_default_on(tmp_path, falkordb_connection, index):
    _check(falkordb_connection, tmp_path, {
        "a.tsx": 'import { Btn } from "./ui";\nexport function Page() { return <Btn />; }\n',
        "ui/index.ts": index, "ui/deeper/index.ts": 'export { default } from "../button";\n',
        "ui/button.tsx": "export default function Button() { return null; }\n", "z.tsx": "export function Btn() {}\n",
    }, {("Page", "ui/button.tsx.func.Button()")})


@pytest.mark.parametrize("module, linked", [
    ("function start() {}\nmodule.exports = start;\n", True),
    ("function start() {}\nexports = module.exports = start;\n", True),
    ("function start() {}\nmodule.exports = exports = start;\nmodule.exports.default = start;\n", True),
    ('module.exports = require("./c");\n', True),
    ("function start() {}\nfunction run() {}\nexports.default = run;\nmodule.exports = start;\n", True),  # replaces it
    # `exports` is still the object `module.exports` replaced, so its `default` is no export
    ("function start() {}\nfunction run() {}\nmodule.exports = start;\nexports.default = run;\n", True),
    ("function start() {}\nfunction run() {}\nexports = module.exports = {};\nexports.default = start;\n", True),
    ("function run() {}\nmodule.exports = wrap(run);\nmodule.exports = {};\n", False),
    ("function run() {}\nmodule.exports = { run };\n", False),
    ("function run() {}\nmodule.exports = function () {};\n", False),
    ("function run() {}\nexports.run = run;\n", False),
])
def test_a_commonjs_module_is_its_own_default(tmp_path, falkordb_connection, module, linked):
    target = "c.js" if "./c" in module else "b.js"
    _check(falkordb_connection, tmp_path, {
        "a.js": _GO, "b.js": module, "c.js": "function start() {}\nmodule.exports = start;\n",
        "z.js": "export function run() {}\n",
    }, {("go", f"{target}.func.start()")} if linked else set())


def test_requiring_a_module_that_is_one_function(tmp_path, falkordb_connection):
    _check(falkordb_connection, tmp_path, {
        "a.js": 'const run = require("./b");\nfunction go() { run(); }\nmodule.exports = go;\n',
        "b.js": "function run() {}\nfunction start() {}\nmodule.exports = start;\n"}, {("go", "b.js.func.start()")})


_TWO = "function start() {}\nfunction stop() {}\n"
_STOP = ("go", "b.ts.func.stop()")


@pytest.mark.parametrize("files", [
    {"a.ts": _GO},
    # behind an index file, which doesn't change either
    {"a.ts": 'import { run } from "./all";\nexport function go() { run(); }\n',
      "all.ts": 'export { default as run } from "./b";\n'},
    {"a.ts": 'import run from "./all";\nexport function go() { run(); }\n',
      "all.ts": 'import x from "./more";\nexport default x;\n', "more.ts": 'export { default } from "./b";\n'},
    # a `require`, which has no IMPORTS edge
    {"a.ts": 'export async function go() { const { default: run } = await import("./b"); run(); }\n'},
])
def test_a_resync_follows_the_default_of_an_untouched_importer(tmp_path, falkordb_connection, files):
    repo = GitRepo.init(tmp_path / "repo")
    refs = {repo.write({**files, "b.ts": _TWO + "export {};\n", **_NAMESAKES}).commit("no default"): set()}
    for i, (module, expected) in enumerate([
        (_TWO + "export default start;\n", {_START}), (_TWO + "export default stop;\n", {_STOP}),
        (_TWO + "export default wrap(stop);\n", set()), ("const start = wrap(1);\nexport default start;\n", set()),
        ("const start = () => {};\nexport default start;\n", {_START}),
    ]):
        refs[repo.write({"b.ts": module}).commit(str(i))] = expected
    refs[repo.rm("b.ts").commit("gone")] = set()
    walk = [*refs, *reversed(refs)]
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="app", label="TS default",
                                check_hop=lambda graph, ref: _assert_calls(graph, refs[ref])))


def test_a_resync_follows_what_a_required_module_is(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    caller = 'const run = require("./b");\nfunction go() { run(); }\nmodule.exports = go;\n'
    refs = {repo.write({"a.js": caller, "b.js": _TWO + "module.exports = { start, stop };\n"}).commit("both"): set()}
    refs[repo.write({"b.js": _TWO + "module.exports = start;\n"}).commit("start")] = {("go", "b.js.func.start()")}
    refs[repo.write({"b.js": _TWO + "module.exports = stop;\n"}).commit("stop")] = {("go", "b.js.func.stop()")}
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs)], project="app",
                                label="TS module.exports", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref])))


@pytest.mark.parametrize("versions", [
    ["class K {}\n", "class K { constructor() {} }\n"],
    ["class K { constructor() {} }\n", "function K() {}\n", "class K { render() {} }\n", "class K { static of() {} }\n"],
])
def test_a_default_class_behind_an_index_file_changes(tmp_path, falkordb_connection, versions):
    # what the index file passes on is the same declaration all along
    repo = GitRepo.init(tmp_path / "repo")
    refs = [repo.write({
        "a.tsx": 'import { Card } from "./all";\nexport function go() { new Card(); Card.of(); return <Card />; }\n',
        "all.ts": 'export { default as Card } from "./b";\n', "b.ts": v + "export default K;\n"}).commit(v)
        for v in versions]
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs)], project="app",
                                label="TS default class"))


@pytest.mark.parametrize("files", [
    {"a.tsx": _CARD},
    {"a.tsx": 'import { Card } from "./all";\nexport function Page() { return <Card />; }\n',
      "all.ts": 'export { default as Card } from "./b";\n'},
    {"a.tsx": _CARD.replace("./b", "./container"),
      "container.ts": 'import Card from "./b";\nexport default connect(state)(Card);\n'},
    {"a.tsx": 'export async function Page() { const { default: Card } = await import("./b"); Card(); }\n'},
])
def test_a_resync_follows_a_wrapper_added_and_removed(tmp_path, falkordb_connection, files):
    repo = GitRepo.init(tmp_path / "repo")
    b, card = "function Card() {}\nfunction View() {}\n", {("Page", "b.tsx.func.Card()")}
    refs = {repo.write({**files, "b.tsx": b + "export default Card;\n", **_OTHER_CARD}).commit("plain"): card}
    for module, expected in [
        ("export default observer(Card);\n", card), ("export default observer(View);\n", set()),
        ("export default connect(View)(Card);\n", card), ("export default View;\n", {("Page", "b.tsx.func.View()")}),
        ("const Wrapped = observer(Card);\nexport default Wrapped;\n", card), ("export {};\n", set()),
    ]:
        refs[repo.write({"b.tsx": b + module}).commit(module)] = expected
    walk = [*refs, *reversed(refs)]
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="app", label="TS wrapper",
                                check_hop=lambda graph, ref: _assert_calls(graph, refs[ref])))


def test_a_name_with_the_separator_is_left_out_of_the_defaults():
    # not only when they are read back, so that a full ingest and a resync resolve the same
    raw_file = parse_source(b'export { default as Btn } from "./a\x1fb";\nexport { default as Card } from "./c";\n', "a.ts")
    assert raw_file.default_exports == {"Card": ("./c", "default")}
    assert resolution.read_defaults(resolution.stored_defaults(raw_file)) == raw_file.default_exports


def _assert_heritage(graph, expected):
    rows = graph.ro_query("MATCH (a)-[r:EXTENDS|IMPLEMENTS]->(b) RETURN a.name, type(r), b.id").result_set
    assert {(name, rel, target.split("/module/")[1]) for name, rel, target in rows} == expected


@pytest.mark.parametrize("name", ["Base", "Other"])
@pytest.mark.parametrize("module, target", [
    ("export default interface Base {}\n", "iface"),
    ("interface Base {}\nexport default Base;\n", "iface"),
    ("interface Base {}\nexport type { Base as default };\n", "iface"),
    ("export default abstract class Base {}\n", "class"),
    ("type Base = { a: number };\nexport default Base;\n", "type"),
])
def test_a_default_type_is_extended(tmp_path, falkordb_connection, name, module, target):
    repo = GitRepo.init(tmp_path / "repo")
    a = f'import {name} from "./b";\nexport interface Derived extends {name} {{}}\nexport class Impl implements {name} {{}}\n'
    refs = [repo.write({"a.ts": a, "b.ts": module, "z.ts": "export interface Other {}\n"}).commit("one"),
            repo.write({"a.ts": a + "\n"}).commit("two")]
    expected = {("Derived", "EXTENDS", f"b.ts.{target}.Base")}
    if target == "iface":
        expected.add(("Impl", "IMPLEMENTS", "b.ts.iface.Base"))
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", refs, project="app", label="TS default type",
                                check_hop=lambda graph, _ref: _assert_heritage(graph, expected)))


def test_a_resync_follows_a_base_behind_an_index_file(tmp_path, falkordb_connection):
    # its name stays the module's default, whether it is a class or not
    repo = GitRepo.init(tmp_path / "repo")
    files = {"a.ts": 'import { Card } from "./all";\nexport class Sub extends Card {}\n',
             "all.ts": 'export { default as Card } from "./b";\n'}
    refs = {repo.write({**files, "b.ts": "function K() {}\nexport default K;\n"}).commit("function"): set()}
    refs[repo.write({"b.ts": "class K {}\nexport default K;\n"}).commit("class")] = {("Sub", "EXTENDS", "b.ts.class.K")}
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs)], project="app",
                                label="TS default base", check_hop=lambda graph, ref: _assert_heritage(graph, refs[ref])))


@pytest.mark.parametrize("relay, module", [
    ('module.exports = require("./c");\n', "module.exports = start;\n"),
    ('exports.default = require("./c").default;\n', "exports.default = start;\n"),
])
def test_a_resync_follows_a_module_that_only_requires_another(tmp_path, falkordb_connection, relay, module):
    repo = GitRepo.init(tmp_path / "repo")
    refs = {repo.write({"a.js": _GO, "b.js": relay}).commit("no file"): set()}
    refs[repo.write({"c.js": _TWO + "module.exports = {};\n"}).commit("object")] = set()
    refs[repo.write({"c.js": _TWO + module}).commit("function")] = {("go", "c.js.func.start()")}
    _assert_ran(walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs)], project="app",
                                label="TS relay", check_hop=lambda graph, ref: _assert_calls(graph, refs[ref])))


def test_a_module_without_constants_is_scanned_for_them_once(monkeypatch):
    """Each name of a long `export { .. }` list looks for its constant."""
    from auryn.ingestors.typescript import scopes

    scans, constants = [], scopes.FileScopes._constants
    monkeypatch.setattr(scopes.FileScopes, "_constants", lambda self, root: scans.append(1) or constants(self, root))
    parse_source(b"let a = 0, b = 0, c = 0;\nexport { a, b, c };\n", "a.ts")
    assert len(scans) == 1
