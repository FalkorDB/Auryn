"""TypeScript/JavaScript deep pass (scip-typescript / SCIP) -- the `deep_sync` engine mirroring
Python/C#/Rust.

Most tests are pure and need no toolchain: they drive the shared SCIP reader/resolver with a committed
`index.scip` captured from a real `scip-typescript index` run (fixtures/tsprobe.scip + its source), so CI
exercises the resolution without scip-typescript installed. The end-to-end ingest test is gated on the
tool actually being available."""

from __future__ import annotations

import dataclasses

import subprocess
from pathlib import Path

import pytest
from auryn.core import ingest, scip
from auryn.core.graph_client import GraphWriter
from auryn.core.scip_resolve import _is_callable_symbol, _simple_name, resolve_calls
from auryn.ingestors.typescript import resolution, scip_typescript
from auryn.ingestors.typescript.file_parser import parse_source
from auryn.ingestors.typescript.ids import project_id

_FIX = Path(__file__).parent / "fixtures"
_SCIP = _FIX / "tsprobe.scip"
_SRC = _FIX / "tsprobe_src"


def _fixture_files():
    return [parse_source((_SRC / "src" / f).read_bytes(), f"src/{f}") for f in ("lib.ts", "other.ts")]


def _fixture_locations():
    return resolution.callable_locations(_fixture_files(), project_id("tsprobe"))


# -- SCIP reader (shared core reader, scip-typescript output) ------------------------------------

def test_scip_reader_decodes_documents_and_occurrences():
    docs = scip.parse_index(_SCIP.read_bytes())
    by_path = {d.relative_path: d for d in docs}
    assert set(by_path) == {"src/lib.ts", "src/other.ts"}
    lib = by_path["src/lib.ts"]
    # the cross-module callee `deep()` is referenced (not defined) in lib.ts
    refs = {_simple_name(o.symbol) for o in lib.occurrences if not o.is_definition and _is_callable_symbol(o.symbol)}
    assert "deep" in refs
    # and `helper` is defined in lib.ts
    assert any(o.is_definition and o.symbol.endswith("helper().") for o in lib.occurrences)


def test_symbol_helpers_on_typescript_symbols():
    pre = "scip-typescript npm tsprobe 1.0.0 "
    assert _is_callable_symbol(pre + "src/`lib.ts`/Fast#run().")
    assert _is_callable_symbol(pre + "src/`lib.ts`/helper().")
    assert not _is_callable_symbol(pre + "src/`lib.ts`/arrow.")       # an arrow-const term, not a callable
    assert not _is_callable_symbol(pre + "src/`lib.ts`/Fast#")        # a type
    assert not _is_callable_symbol("local 2")
    assert _simple_name(pre + "src/`lib.ts`/Fast#run().") == "run"
    assert _simple_name(pre + "src/`other.ts`/deep().") == "deep"
    assert _simple_name(pre + "src/`lib.ts`/helper().") == "helper"
    # backtick-escaped names (e.g. filenames, <constructor>, TS private members) are unwrapped
    assert _simple_name(pre + "src/`lib.ts`/Fast#`<constructor>`().") == "<constructor>"
    assert _simple_name(pre + "src/`lib.ts`/C#`#priv`().") == "#priv"


def test_symbol_helpers_handle_overload_disambiguators():
    # Java packs an overload index into the parens (`(+1)`), scip-clang a hash (`(9b79fb6aee4c0440)`);
    # both still end `).` and must yield the bare name -- the shared helpers are cross-indexer.
    assert _is_callable_symbol("scip-java maven . . minimized/Methods#overload(+1).")
    assert _is_callable_symbol("cxx . pkg v0$ arithmetic/multiply(9b79fb6aee4c0440).")
    assert _simple_name("scip-java maven . . minimized/Methods#overload(+1).") == "overload"
    assert _simple_name("cxx . pkg v0$ arithmetic/multiply(9b79fb6aee4c0440).") == "multiply"
    assert _simple_name("scip-java maven . . minimized/Methods#`<init>`().") == "<init>"
    assert not _is_callable_symbol("scip-java maven . . minimized/Methods#field.")   # a term, not a call
    assert not _is_callable_symbol("rust-analyzer cargo c 1.0 via_dyn().(x)")        # a parameter


# Fixture fixtures/tsns_src (indexed with `scip-typescript index` into fixtures/tsns.scip).
def _tsns():
    src = _FIX / "tsns_src" / "src"
    return [parse_source((src / f).read_bytes(), f"src/{f}") for f in ("a.ts", "b.ts")]


def _short(i):
    return i.rsplit("/", 1)[-1]


def test_super_calls_reach_the_base_class():
    # `super(2)` -> Base's constructor; `super.m()` -> Base.m (not Child.m itself).
    calls = {(_short(e.from_key["id"]), _short(e.to_key["id"]))
             for e in resolution.resolve(_tsns(), project_id("p"))
             if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"}
    assert ("a.ts.class.Child.method.constructor()", "a.ts.class.Base.method.constructor(n)") in calls
    assert ("a.ts.class.Child.method.m()", "a.ts.class.Base.method.m()") in calls
    assert ("a.ts.class.Child.method.m()", "a.ts.class.Child.method.m()") not in calls


def test_deep_pass_keeps_a_jsx_class_component_edge():
    # `<Panel />` for a class component reaches `Panel.render`, but scip-typescript reports the tag as the class
    # symbol, never as a call to `render`, so the deep pass can't replace that edge. The overlay drops a fast edge
    # by its target's name: here a call to the local function `render()` in the same caller marks `render` seen,
    # which would retire the component's edge with nothing in its place. The fast pass flags it deep-blind, as it
    # does `super(...)`; the plain `render()` edge stays replaceable. (CodeRabbit, #1143)
    from auryn.core.deep_sync import should_drop_name_edge
    from auryn.core.scip_resolve import DeepCalls

    src = (b"class Panel {\n  props = {};\n  render() { return null; }\n}\n"
           b"function render() { return 1; }\n"
           b"export const App = () => {\n  render();\n  return <Panel />;\n};\n")
    files = [parse_source(src, "src/app.tsx")]
    locs = resolution.callable_locations(files, project_id("p"))
    edges = {_short(e.to_key["id"]): e for e in resolution.resolve(files, project_id("p"))
             if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS" and _short(e.from_key["id"]) == "app.tsx.func.App()"}
    jsx_edge, fn_edge = edges["app.tsx.class.Panel.method.render()"], edges["app.tsx.func.render()"]
    assert jsx_edge.properties.get("_deep_blind") is True
    assert not fn_edge.properties.get("_deep_blind")
    app = jsx_edge.from_key["id"]
    deep = DeepCalls(edges=[], seen_by_caller={app: {"render"}}, covered_ids={app}, metrics={})
    loc_by_id = {loc.id: loc for loc in locs}
    assert not should_drop_name_edge(jsx_edge, deep, loc_by_id)
    assert should_drop_name_edge(fn_edge, deep, loc_by_id)


def _fast_calls(src: bytes, path: str):
    """{(caller short id, target short id): edge properties} for the fast pass over one source file."""
    files = [parse_source(src, path)]
    return {(_short(e.from_key["id"]), _short(e.to_key["id"])): e.properties
            for e in resolution.resolve(files, project_id("p"))
            if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"}


def test_a_plain_call_to_the_base_constructor_does_not_unprotect_the_super_edge():
    # Only constructor calls decide a super edge's protection: a `new` call is deep-visible, `super(...)` is
    # not. A plain call that also reaches the base constructor (`other.constructor(2)` on a `Base`-typed
    # receiver) must not unprotect it -- SCIP names it `Object#constructor`, which would retire the super edge
    # by name. (CodeRabbit, #1143)
    src = (b"class Base {\n  constructor(n: number) {}\n}\n"
           b"class Child extends Base {\n  constructor(other: Base) {\n    super(1);\n    other.constructor(2);\n  }\n}\n")
    edge = _fast_calls(src, "src/a.ts")[("a.ts.class.Child.method.constructor(other)", "a.ts.class.Base.method.constructor(n)")]
    assert edge["_deep_blind"] is True


def test_a_guessed_render_call_does_not_unprotect_a_jsx_class_component_edge():
    # `root.render(<Panel />)` with an untyped `root`: the fast pass guesses `root.render` is Panel.render (the
    # only project `render`), but SCIP will call it external and retire the edge by name -- while the JSX tag,
    # which SCIP reports as the class symbol, still needs it. A JSX class-component edge stays protected
    # whatever else reaches it; a real deep edge for the same pair still replaces it in the write. (CodeRabbit,
    # #1143)
    src = (b"class Panel {\n  props = {};\n  render() { return null; }\n}\n"
           b"function mount(root: any) {\n  root.render(<Panel />);\n}\n")
    edge = _fast_calls(src, "src/a.tsx")[("a.tsx.func.mount(root)", "a.tsx.class.Panel.method.render()")]
    assert edge["_deep_blind"] is True


def test_deep_pass_keeps_the_super_edge():
    # scip-typescript records no occurrence for `super(...)`, so the fast edge is the only one the call gets:
    # the overlay must keep it, even though Child's constructor also makes a deep-resolved constructor call
    # (`new Other()`).
    from auryn.core.deep_sync import should_drop_name_edge

    files = _tsns()
    locs = resolution.callable_locations(files, project_id("p"))
    deep = resolve_calls((_FIX / "tsns.scip").read_bytes(), locs, require_call_site=True, emit_self_calls=True)
    loc_by_id = {loc.id: loc for loc in locs}
    edge = next((e for e in resolution.resolve(files, project_id("p"))
                 if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"
                 and _short(e.to_key["id"]) == "a.ts.class.Base.method.constructor(n)"), None)
    assert edge is not None and _short(edge.from_key["id"]) == "a.ts.class.Child.method.constructor()"
    # Make the overlay's coverage guard live for this caller (deep analyzed Child's constructor), so the
    # assertion tests the keep rule, not an uncovered caller: `super(...)` must still not be dropped.
    deep = dataclasses.replace(deep, covered_ids=deep.covered_ids | {edge.from_key["id"]})
    assert edge.from_key["id"] in deep.covered_ids
    # deep identified `new Other()` in the same constructor as a `constructor` call (#995), so the by-name rule
    # alone would drop it; the fast pass flags it deep-blind and the overlay keeps it.
    assert edge.properties.get("_deep_blind") is True
    assert not should_drop_name_edge(edge, deep, loc_by_id)
    assert should_drop_name_edge(dataclasses.replace(edge, properties={**edge.properties, "_deep_blind": None}),
                                 deep, loc_by_id)
    # `super.m()` is not blind: scip-typescript records it, so its deep edge replaces the fast one.
    m_edge = next(e for e in resolution.resolve(files, project_id("p"))
                  if type(e).__name__ == "GraphEdge" and e.rel_type == "CALLS"
                  and _short(e.to_key["id"]) == "a.ts.class.Base.method.m()")
    assert "_deep_blind" not in m_edge.properties


def test_namespace_members_are_callables_the_deep_pass_resolves():
    # `export namespace Ev { export function signal() }` -- VS Code's `Event.any`, `ThemeIcon.asClassName`.
    # Each member (nested namespaces and `const f = () =>` included) is a Function, and the deep pass
    # resolves `Ev.signal(...)` / `Ev.Inner.deep()` / `Ev.twice(1)` to it. (`twice` is a `const` arrow, which
    # SCIP names as a term, `Ev/twice.`; its location is flagged `is_function_value` so the term resolves.)
    files = _tsns()
    a = files[0]
    assert {f.name for f in a.functions} == {"signal", "helper", "twice", "deep"}
    assert not a.module_calls  # the members' bodies belong to the members, not to module-scope code
    locs = resolution.callable_locations(files, project_id("p"))
    deep = resolve_calls((_FIX / "tsns.scip").read_bytes(), locs, require_call_site=True, emit_self_calls=True)
    pairs = {(_short(e.from_key["id"]), _short(e.to_key["id"])) for e in deep.edges}
    # ids carry the namespace path (`Ev.Inner.deep`); `name` stays simple, which is what the SCIP join matches
    assert {f.namespace for f in a.functions if f.name == "deep"} == {"Ev.Inner"}
    assert {("b.ts.func.use()", "a.ts.func.Ev.signal(x)"), ("b.ts.func.use()", "a.ts.func.Ev.Inner.deep()"),
            ("a.ts.func.Ev.signal(x)", "a.ts.func.Ev.helper(x)"),
            ("a.ts.func.Ev.Inner.deep()", "a.ts.func.Ev.signal(x)"),
            ("a.ts.func.Ev.twice(x)", "a.ts.func.Ev.signal(x)"),
            ("b.ts.func.use()", "a.ts.func.Ev.twice(x)")} <= pairs


# Fixture fixtures/tsarrow_src (indexed with `scip-typescript index` into fixtures/tsarrow.scip; its absolute
# project path masked with `x`s, as in the other fixtures). Functions written as consts -- `const f = () =>`,
# `const g = function () {}` -- which scip-typescript names as terms (`f.`), not callables (`f().`).
_TSARROW = ("src/Card.tsx", "src/admin/Card.tsx", "src/ambient.d.ts", "src/caller.tsx", "src/hooks/index.ts",
            "src/ctx.ts", "src/hooks/shapes.tsx", "src/hooks/useThing.ts", "src/legacy/useThing.ts")


def _tsarrow():
    src = _FIX / "tsarrow_src"
    files = [parse_source((src / f).read_bytes(), f) for f in _TSARROW]
    locs = resolution.callable_locations(files, project_id("p"))
    deep = resolve_calls((_FIX / "tsarrow.scip").read_bytes(), locs, require_call_site=True, emit_self_calls=True)
    return files, locs, deep


def _at(locs, path, name):
    """The id of the callable `name` in file `path` (ids carry parameter names; tests name the function)."""
    (hit,) = [loc.id for loc in locs if loc.rel_path == path and loc.name == name]
    return hit


def _callees(deep, caller_id):
    return {e.to_key["id"] for e in deep.edges if e.from_key["id"] == caller_id}


def test_only_a_const_binding_is_flagged_a_function_value():
    # `export let f = () => 1; f = other;`: SCIP's symbol names the variable, and a `let` / `var` can be
    # reassigned, so `f()` may run `other`. Only a `const` binding always holds the function it was declared
    # with; a `let` / `var` keeps its name-matched edge, labelled a guess, as on main. (Review, #1143)
    src = (b"function other() { return 2; }\n"
           b"export let f = () => 1;\nf = other;\n"
           b"export var g = function () { return 3; };\n"
           b"export const h = () => 4;\n"
           b"export function viaLet() { return f() + g() + h(); }\n")
    files = [parse_source(src, "src/a.ts")]
    flagged = {loc.name: loc.is_function_value for loc in resolution.callable_locations(files, project_id("p"))}
    assert flagged["h"] is True
    assert flagged["f"] is False and flagged["g"] is False


def test_function_valued_consts_are_flagged_function_values():
    files, locs, _ = _tsarrow()
    shapes = next(f for f in files if f.path == "src/hooks/shapes.tsx")
    kinds = {f.name: f.kind for f in shapes.functions}
    # `Wrapped = memo(...)` and `answer = 42` are not functions; a generic `<T,>` arrow in .tsx still is.
    assert kinds == {"memo": "ARROW", "fnExpr": "FUNCTION_EXPR", "Typed": "ARROW", "generic": "ARROW",
                     "load": "ARROW", "splitDecl": "ARROW"}
    flagged = {(loc.rel_path, loc.name): loc.is_function_value for loc in locs}
    assert flagged[("src/hooks/shapes.tsx", "fnExpr")] and flagged[("src/caller.tsx", "Page")]
    assert not flagged[("src/caller.tsx", "direct")]  # a function declaration is a callable, not a term
    # Prettier's split `export const splitDecl =\n  async (...) => {`: SCIP defines it on the name's line (11),
    # the fast pass spans the arrow from line 12.
    split = next(loc for loc in locs if loc.name == "splitDecl")
    assert (split.name_line, split.line_start) == (11, 12)


def test_a_call_to_an_arrow_const_resolves_to_the_imported_twin():
    # The reported case: `useThing` in hooks/ and in legacy/, both arrow consts. The fast pass can't choose
    # between them and drops the call; SCIP knows the import, so the deep edge goes to hooks/ alone.
    _, locs, deep = _tsarrow()
    assert _callees(deep, _at(locs, "src/caller.tsx", "direct")) == {_at(locs, "src/hooks/useThing.ts", "useThing")}


def test_every_function_valued_const_shape_resolves():
    # a function expression, a typed (`FC<Props>`) arrow, a generic `<T,>` arrow, an `async` arrow, and a
    # declaration Prettier split across lines
    _, locs, deep = _tsarrow()
    shapes = "src/hooks/shapes.tsx"
    assert _callees(deep, _at(locs, "src/caller.tsx", "shapes")) == {
        _at(locs, shapes, n) for n in ("fnExpr", "Typed", "generic", "splitDecl")}
    assert _callees(deep, _at(locs, "src/caller.tsx", "awaited")) == {_at(locs, shapes, "load")}


def test_import_styles_all_resolve_to_the_original_arrow_const():
    # An aliased import, a `@/` tsconfig path alias, a renamed barrel re-export (`useThing as useOther`) and a
    # namespace import (`hooks.fnExpr`): scip-typescript points each at the original definition.
    _, locs, deep = _tsarrow()
    imports = _at(locs, "src/caller.tsx", "imports")
    use_thing = _at(locs, "src/hooks/useThing.ts", "useThing")
    assert _callees(deep, imports) == {use_thing, _at(locs, "src/hooks/shapes.tsx", "fnExpr")}
    (edge,) = [e for e in deep.edges if (e.from_key["id"], e.to_key["id"]) == (imports, use_thing)]
    assert edge.properties["lines"] == [25, 26, 27]  # useIt(), useAliased(), useOther()


def test_jsx_resolves_arrow_components_through_a_default_import_and_a_barrel():
    # `<Card />` (default import) and `<BarrelCard></BarrelCard>` (`export { default as Card }` in a barrel)
    # both reach src/Card.tsx, not its same-named twin in admin/. `<Wrapped />` is `memo(...)`: no Function.
    _, locs, deep = _tsarrow()
    assert _callees(deep, _at(locs, "src/caller.tsx", "Page")) == {_at(locs, "src/Card.tsx", "Card")}


def test_function_valued_consts_passed_as_values_are_not_calls():
    # `register(useThing)`, `[fnExpr].map(...)`, `action={load}`, `onClick={generic}`: references, not calls.
    # No edge -- and not marked seen, or the overlay would drop a fast edge of that name with no replacement.
    _, locs, deep = _tsarrow()
    values = _at(locs, "src/caller.tsx", "values")
    assert _callees(deep, values) == set()
    assert not {"useThing", "fnExpr", "load", "generic"} & deep.seen_by_caller.get(values, set())


def test_a_shadowing_local_and_an_ambient_declaration_are_not_resolved():
    # `const useThing = () => 0` inside the function is a `local` symbol, and `declare const declared` has no
    # Function node: neither call gets a deep edge, and neither name is marked seen.
    _, locs, deep = _tsarrow()
    shadowed = _at(locs, "src/caller.tsx", "shadowed")
    assert _callees(deep, shadowed) == set()
    assert not {"useThing", "declared"} & deep.seen_by_caller.get(shadowed, set())


def test_an_arrow_const_is_a_covered_caller_and_resolves_its_own_recursion():
    # Arrow consts were never covered, so the overlay left their own fast guesses alone. Now they are.
    _, locs, deep = _tsarrow()
    walk = _at(locs, "src/caller.tsx", "walk")
    assert {walk, _at(locs, "src/caller.tsx", "Page")} <= deep.covered_ids
    assert _callees(deep, walk) == {walk}


def test_a_call_through_a_getter_resolves_to_the_getter():
    # `class Ctx { get send() { return (s) => s } }` called as `c.send('hi')`: scip-typescript names the getter
    # `Ctx#`<get>send`().`, the fast pass names it `send`. A covered caller (here an arrow const) must get the
    # resolved edge, not lose its fast one to a call wrongly counted as external.
    _, locs, deep = _tsarrow()
    greet = _at(locs, "src/caller.tsx", "greet")
    assert _callees(deep, greet) == {_at(locs, "src/ctx.ts", "send")}
    assert "send" in deep.seen_by_caller[greet]


def test_new_expression_resolves_to_the_constructor():
    # scip-typescript names a constructor `<constructor>` and points `new Foo(1)` at it; the fast pass names
    # the method `constructor`. The two must match, else the call counts as external and gets no deep edge.
    # `new Bar()` (no explicit constructor) checks that an implicit constructor is not counted either. Fixture: fixtures/tsctor_src, indexed with `scip-typescript index` into fixtures/tsctor.scip.
    src = _FIX / "tsctor_src" / "src"
    files = [parse_source((src / f).read_bytes(), f"src/{f}") for f in ("a.ts", "b.ts")]
    locs = resolution.callable_locations(files, project_id("p"))
    deep = resolve_calls((_FIX / "tsctor.scip").read_bytes(), locs, require_call_site=True, emit_self_calls=True)
    pairs = {(e.from_key["id"].rsplit("/", 1)[-1], e.to_key["id"].rsplit("/", 1)[-1]) for e in deep.edges}
    assert ("b.ts.func.make()", "a.ts.class.Foo.method.constructor(x)") in pairs
    assert ("b.ts.func.make()", "a.ts.class.Foo.method.m()") in pairs
    assert deep.metrics["external"] == 0  # `new Bar()` has no constructor: a type reference, not counted


def test_overlay_retires_a_wrong_fast_constructor_guess():
    # d.ts: `import {Real as Foo} from './c'; new Foo(2)`. The fast pass resolves `new Foo` by class name and
    # guesses the unrelated project class Foo (a.ts); SCIP ties the call to Real's constructor. The overlay
    # drops a fast edge by its TARGET's name (`constructor`), so the call site must report that name -- else
    # the wrong guess survives beside the deep edge.
    from auryn.core.deep_sync import is_name_calls_edge, should_drop_name_edge

    src = _FIX / "tsctor_src" / "src"
    files = [parse_source((src / f).read_bytes(), f"src/{f}") for f in ("a.ts", "b.ts", "c.ts", "d.ts")]
    proj = project_id("p")
    locs = resolution.callable_locations(files, proj)
    deep = resolve_calls((_FIX / "tsctor.scip").read_bytes(), locs, require_call_site=True, emit_self_calls=True)
    tail = lambda e: (e.from_key["id"].rsplit("/", 1)[-1], e.to_key["id"].rsplit("/", 1)[-1])  # noqa: E731
    assert ("d.ts.func.build()", "c.ts.class.Real.method.constructor(n)") in {tail(e) for e in deep.edges}
    loc_by_id = {loc.id: loc for loc in locs}
    fast = [it for it in resolution.resolve(files, proj) if is_name_calls_edge(it)]
    kept = {tail(e) for e in fast if not should_drop_name_edge(e, deep, loc_by_id)}
    assert not any(frm == "d.ts.func.build()" for frm, _ in kept), kept  # the wrong a.ts Foo guess is retired
    assert ("b.ts.func.make()", "a.ts.class.Foo.method.constructor(x)") not in kept  # replaced by its deep edge


# -- callable_locations parity (deep edges must land on the fast pass's node ids) ----------------

def test_callable_locations_match_resolution_node_ids():
    proj = project_id("tsprobe")
    files = _fixture_files()
    locs = resolution.callable_locations(files, proj)
    node_ids = {
        item.key["id"]
        for item in resolution.resolve(files, proj)
        if type(item).__name__ == "GraphNode" and item.label in ("Function", "Method")
    }
    assert {loc.id for loc in locs} <= node_ids  # every location is a real callable node
    assert {loc.name for loc in locs} >= {"caller", "helper", "deep", "run"}


# -- call-site recording (the line-precise gate's input) -----------------------------------------

def test_callable_locations_record_call_sites_at_the_callee_identifier_line():
    # The deep pass gates on (callee name, callee-identifier line). A member call's site line is the
    # PROPERTY's line -- which for a multi-line chain differs from the call expression's first line --
    # so a SCIP occurrence (anchored at the identifier) matches. A value reference is not a call site.
    src = (
        b"function caller(obj: any) {\n"       # line 1
        b"  target();\n"                        # line 2  -- call `target`
        b"  obj\n"                              # line 3  -- call expression starts here...
        b"    .method();\n"                     # line 4  -- ...but `method` is on line 4
        b"  const ref = target;\n"              # line 5  -- value reference, NOT a call site
        b"}\n"
        b"function target() {}\n"
    )
    locs = resolution.callable_locations([parse_source(src, "src/a.ts")], project_id("p"))
    caller = next(l for l in locs if l.name == "caller")
    assert ("target", 2) in caller.called_sites       # callee-identifier line of `target()`
    assert ("method", 4) in caller.called_sites       # the property line, not the line-3 expr start
    assert not any(name == "target" and line == 5 for name, line in caller.called_sites)  # value ref


def test_call_sites_keep_every_line_of_a_repeated_call():
    # The line-precise gate needs EVERY call site's line: a name-only dedup would keep just one, so a call
    # to the same function on two lines must record both.
    src = (
        b"function caller() {\n"       # line 1
        b"  target();\n"               # line 2
        b"  target();\n"               # line 3
        b"}\n"
        b"function target() {}\n"
    )
    locs = resolution.callable_locations([parse_source(src, "src/a.ts")], project_id("p"))
    caller = next(l for l in locs if l.name == "caller")
    assert ("target", 2) in caller.called_sites and ("target", 3) in caller.called_sites


def test_call_sites_record_transparent_callee_wrappers():
    # Callees wrapped in a parenthesized / non-null-assertion / `as` expression are transparent to the call
    # target; unwrap them so the call site is recorded (else the line-precise gate filters SCIP's resolved
    # call). Each inner identifier line is what SCIP anchors its occurrence to.
    src = (
        b"function caller(b: any) {\n"   # line 1
        b"  (b.run)();\n"                # line 2 -- parenthesized
        b"  b.ping!();\n"                # line 3 -- non-null assertion
        b"  (b.send as any)();\n"        # line 4 -- `as` cast (type comes 2nd)
        b"  (<any>b.recv)();\n"          # line 5 -- angle-bracket assertion (type comes 1st)
        b"}\n"
    )
    locs = resolution.callable_locations([parse_source(src, "src/a.ts")], project_id("p"))
    caller = next(l for l in locs if l.name == "caller")
    assert {("run", 2), ("ping", 3), ("send", 4), ("recv", 5)} <= caller.called_sites


def test_call_cols_record_callee_columns_in_utf16_not_bytes():
    # The column-precise gate (#802) joins on (line, column), and scip-typescript emits occurrence columns in
    # UTF-16 code units. call_cols must use the SAME encoding -- tree-sitter gives a BYTE column, which differs
    # when non-ASCII precedes the callee. `éé` = 4 bytes but 2 UTF-16 units; `😀` (astral) = 4 bytes but 2.
    src = (
        b"function g() {\n"
        b'  const s = "\xc3\xa9\xc3\xa9"; foo();\n'   # line 2: `"éé"; foo()` -- byte col 20, UTF-16 col 18
        b'  const e = "\xf0\x9f\x98\x80"; bar();\n'   # line 3: `"😀"; bar()` -- byte col 20, UTF-16 col 18
        b"}\n"
        b"function foo() {}\n"
        b"function bar() {}\n"
    )
    locs = resolution.callable_locations([parse_source(src, "src/a.ts")], project_id("p"))
    cols = next(l for l in locs if l.name == "g").call_cols
    assert {(2, 18, "foo"), (3, 18, "bar")} <= cols     # UTF-16 columns (byte columns would be 20)
    assert (2, 20, "foo") not in cols and (3, 20, "bar") not in cols


def test_call_cols_are_populated_so_the_column_gate_activates():
    # When call_cols is non-empty the resolver switches from the (name, line) gate to the (line, column)
    # position gate -- the whole point of the TS adoption. The fixture's locations must carry them.
    assert any(loc.call_cols for loc in _fixture_locations())


# -- the resolver: inferred-receiver dispatch, same-name disambiguation, cross-module ------------

def test_resolve_calls_resolves_what_the_name_pass_cannot():
    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs, require_call_site=True)  # as the TS overlay runs it
    by_id = {loc.id: loc for loc in locs}
    for e in deep.edges:
        assert e.properties["resolution"] == "resolved"
    pairs = {(by_id[e.from_key["id"]].name, e.to_key["id"]) for e in deep.edges}

    def to_id(caller_name, contains):
        return any(name == caller_name and contains in tid for name, tid in pairs)

    # `const f = new Fast(); f.run()` -- inferred receiver, resolved to Fast#run (NOT Slow#run); the name
    # pass drops it because ".run" is ambiguous across the two classes.
    assert to_id("caller", ".class.Fast.method.run(")
    assert not to_id("caller", ".class.Slow.method.run(")
    # a cross-module import call and an intra-class free-function call
    assert to_id("caller", ".func.deep(")
    assert to_id("run", ".func.helper(")


def test_resolve_calls_tracks_coverage_and_what_scip_resolved():
    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs, require_call_site=True)
    by_name = {loc.name: loc for loc in locs}
    # every fixture callable SCIP defined is covered (the overlay scope)
    assert {by_name[n].id for n in ("caller", "helper", "deep")} <= deep.covered_ids
    # SCIP tied caller's two calls to concrete callables
    assert deep.seen_by_caller[by_name["caller"].id] == {"run", "deep"}
    assert deep.metrics["resolved"] == 3 and deep.metrics["external"] == 0


def test_value_reference_is_not_emitted_as_a_call_when_gated():
    # `getHelper` returns `helper` as a VALUE (no call). Without gating, SCIP's reference becomes a
    # spurious CALLS edge; both the name gate and the line-precise call-site gate (the overlay's) drop it.
    locs = _fixture_locations()
    by_name = {loc.name: loc for loc in locs}
    gh = by_name["getHelper"].id
    ungated = {(e.from_key["id"], e.to_key["id"]) for e in resolve_calls(_SCIP.read_bytes(), locs).edges}
    assert (gh, by_name["helper"].id) in ungated      # the false positive the gates remove
    for gate in ({"require_syntactic_call": True}, {"require_call_site": True}):
        gated = {(e.from_key["id"], e.to_key["id"])
                 for e in resolve_calls(_SCIP.read_bytes(), locs, **gate).edges}
        assert not any(frm == gh for frm, _ in gated)  # gated: getHelper makes no CALLS


def test_self_recursion_is_resolved_under_emit_self_calls():
    # The TS overlay runs with emit_self_calls=True, so the resolver authors the recursive self-edge
    # (fib -> fib) -- precisely replacing the fast guess and surviving even a dropped duplicate-name guess.
    # Without the flag (Rust's mode, whose fast pass omits self-CALLS) no self-edge is emitted.
    locs = _fixture_locations()
    fib = {loc.id for loc in locs if loc.name == "fib"}

    def has_self(**kw):
        return any(e.from_key["id"] in fib and e.to_key["id"] in fib
                   for e in resolve_calls(_SCIP.read_bytes(), locs, **kw).edges)

    assert has_self(require_call_site=True, emit_self_calls=True)   # as the TS overlay runs it
    assert not has_self(require_call_site=True)


def test_resolve_calls_is_empty_without_matching_locations():
    # SCIP for a different project (no overlapping files) resolves nothing -- never crashes.
    deep = resolve_calls(_SCIP.read_bytes(), [])
    assert deep.edges == [] and deep.metrics["resolved"] == 0 and deep.covered_ids == set()


# -- graceful fallback: deep mode with the tool unavailable yields the fast graph ----------------

def _depth(graph, name):
    r = graph.ro_query("MATCH (p:Project {name:$n}) RETURN p.depth", {"n": name}).result_set
    return r[0][0] if r else None


def test_deep_falls_back_to_treesitter_when_unavailable(graph, monkeypatch):
    def _boom(_root):
        raise scip_typescript.ScipTypescriptUnavailable("forced: no scip-typescript in this test")

    monkeypatch.setattr(scip_typescript, "run_scip", _boom)
    report = ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="tsfb", deep="inline")

    ts = next(r for r in report.languages if r.language == "typescript")
    assert ts.error is None
    assert _depth(graph, "tsfb") == "fast"  # deep couldn't run -> stayed at the fast graph


def test_deep_falls_back_to_treesitter_on_a_core_without_the_function_value_fields(graph, monkeypatch, caplog):
    # auryn-core is an unversioned dependency, so a plugin-only upgrade can meet a core whose CallableLocation
    # predates `is_function_value` / `name_line`. The deep pass must take the documented tree-sitter fallback --
    # before running scip-typescript -- rather than fail on a TypeError, as Go does for a core missing a
    # resolve_calls keyword. (CodeRabbit, #1143)
    from auryn.core import scip_resolve

    older = dataclasses.make_dataclass(
        "CallableLocation",
        [(f.name, f.type, dataclasses.field(default=f.default))
         if f.default is not dataclasses.MISSING else (f.name, f.type)
         for f in dataclasses.fields(scip_resolve.CallableLocation)
         if f.name not in ("is_function_value", "name_line")],
        frozen=True)
    monkeypatch.setattr(scip_resolve, "CallableLocation", older)

    def _not_called(_root):
        raise AssertionError("scip-typescript must not run against a core that can't take its locations")

    monkeypatch.setattr(scip_typescript, "run_scip", _not_called)
    report = ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="tsold", deep="inline")

    ts = next(r for r in report.languages if r.language == "typescript")
    assert ts.error is None
    assert _depth(graph, "tsold") == "fast"
    assert "is_function_value" in caplog.text
    # the reason auryn_status shows while the project stays fast, as when scip-typescript is unavailable
    (reason,), = graph.query("MATCH (p:Project {name:'tsold'}) RETURN p.deep_unavailable").result_set
    assert "is_function_value" in reason


def test_fast_rerun_does_not_downgrade_a_deep_graph(graph):
    # Simulate a completed deep pass by stamping the marker, then prove a fast re-run no-ops (the depth
    # short-circuit) rather than overwriting depth back to "fast" -- no scip-typescript needed.
    ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="tsdg", deep="off")
    assert _depth(graph, "tsdg") == "fast"
    # as the deep pass leaves it: deep, by the installed deep engine (core/parser_version.py)
    graph.query("MATCH (p:Project {name:'tsdg'}) SET p.depth='deep', p._deep_parse_version=$v",
                {"v": ingest.discover_git_languages()["typescript"].deep_parser_version()})
    ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="tsdg", deep="off")
    assert _depth(graph, "tsdg") == "deep"  # a fast pass must never downgrade a deep graph


# -- end-to-end with a real scip-typescript (gated on availability) ------------------------------

def _scip_typescript_available() -> bool:
    try:
        cmd = scip_typescript._tool_command()
    except scip_typescript.ScipTypescriptUnavailable:
        return False
    try:
        return subprocess.run([*cmd, "--version"], capture_output=True, timeout=120, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _scip_typescript_available(),
                    reason="requires a working scip-typescript (npm i -g @sourcegraph/scip-typescript)")
def test_deep_inline_resolves_calls_end_to_end(graph, tmp_path):
    import shutil

    proj = tmp_path / "tsprobe"
    shutil.copytree(_SRC, proj)
    report = ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="tse", deep="inline")

    ts = next(r for r in report.languages if r.language == "typescript")
    assert ts.deep_status == "inline"
    assert _depth(graph, "tse") == "deep"  # a working scip-typescript upgraded the graph in place

    # the inferred-receiver method dispatch the name pass can't make: caller -> Fast#run, resolved to the
    # CONCRETE class (not Slow#run).
    hit = graph.query(
        "MATCH (:Function {name:'caller'})-[c:CALLS {resolution:'resolved'}]->(m:Method {name:'run'}) "
        "WHERE m.id CONTAINS '.class.Fast.method.run' RETURN 1"
    ).result_set
    assert hit == [[1]]
    # and no resolved edge to the wrong same-named method
    wrong = graph.query(
        "MATCH (:Function {name:'caller'})-[:CALLS]->(m:Method) WHERE m.id CONTAINS '.class.Slow.method.run' "
        "RETURN count(*)"
    ).result_set
    assert wrong == [[0]]
    # recursion survives deep (the self CALLS edge is preserved, not dropped by the overlay)
    rec = graph.query("MATCH (f:Function {name:'fib'})-[:CALLS]->(f) RETURN 1").result_set
    assert rec == [[1]]
    # a function used as a VALUE (`return helper`) is not a call -- no CALLS edge from getHelper
    val = graph.query(
        "MATCH (:Function {name:'getHelper'})-[:CALLS]->(:Function {name:'helper'}) RETURN count(*)"
    ).result_set
    assert val == [[0]]


@pytest.mark.skipif(not _scip_typescript_available(),
                    reason="requires a working scip-typescript (npm i -g @sourcegraph/scip-typescript)")
def test_deep_inline_resolves_jsx_components_end_to_end(graph, tmp_path):
    # Two `Card` components make the name pass ambiguous (no edge); the compiler knows which one the page
    # imported, so the deep pass emits exactly that edge. The module-scope caller (no enclosing callable,
    # not a deep callable) keeps its fast edge through the overlay.
    proj = tmp_path / "tsxprobe"
    (proj / "src" / "admin").mkdir(parents=True)
    (proj / "tsconfig.json").write_text('{"compilerOptions": {"jsx": "preserve", "strict": false}, "include": ["src"]}')
    (proj / "src" / "Card.tsx").write_text("export function Card() {\n  return null;\n}\n")
    (proj / "src" / "admin" / "Card.tsx").write_text("export function Card() {\n  return null;\n}\n")
    (proj / "src" / "Page.tsx").write_text(
        "import { Card } from './Card';\n\nexport function Page() {\n  return <section><Card /></section>;\n}\n"
    )
    (proj / "src" / "main.tsx").write_text("import { Page } from './Page';\n\nmount(<Page />);\n")
    report = ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="tsx", deep="inline")

    ts = next(r for r in report.languages if r.language == "typescript")
    assert ts.deep_status == "inline" and _depth(graph, "tsx") == "deep"
    hits = graph.query(
        "MATCH (:Function {name:'Page'})-[c:CALLS]->(t:Function {name:'Card'}) RETURN t.id, c.resolution"
    ).result_set
    assert [(tid.endswith("/module/src/Card.tsx.func.Card()"), res) for tid, res in hits] == [(True, "resolved")]
    mod = graph.query(
        "MATCH (:Module {path:'src/main.tsx'})-[c:CALLS]->(:Function {name:'Page'}) RETURN c.resolution"
    ).result_set
    assert mod == [["name"]]


@pytest.mark.skipif(not _scip_typescript_available(),
                    reason="requires a working scip-typescript (npm i -g @sourcegraph/scip-typescript)")
def test_deep_inline_resolves_arrow_consts_end_to_end(graph, tmp_path):
    # The tsarrow fixture through a real ingest: each call below is one the name pass can't make (a same-named
    # twin) or a const the deep pass used to skip, and each lands as one resolved edge on the right target.
    import shutil

    proj = tmp_path / "tsarrow"
    shutil.copytree(_FIX / "tsarrow_src", proj)
    report = ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="tsa", deep="inline")
    ts = next(r for r in report.languages if r.language == "typescript")
    assert ts.deep_status == "inline" and _depth(graph, "tsa") == "deep"

    def callees(caller):
        rows = graph.query(
            "MATCH (:Function {name:$caller})-[c:CALLS]->(t:Function) RETURN t.id, c.resolution ORDER BY t.id",
            {"caller": caller},
        ).result_set
        return [(tid.split("/module/", 1)[-1], res) for tid, res in rows]

    # the reported case: an arrow-const hook with a same-named twin
    assert callees("direct") == [("src/hooks/useThing.ts.func.useThing()", "resolved")]
    # an arrow component through a default import and a barrel, not its twin in admin/
    assert callees("Page") == [("src/Card.tsx.func.Card()", "resolved")]
    # a declaration Prettier split across lines, among the other const shapes
    assert ("src/hooks/shapes.tsx.func.splitDecl()", "resolved") in callees("shapes")
    # passing a function as a value is not a call
    assert callees("values") == []
