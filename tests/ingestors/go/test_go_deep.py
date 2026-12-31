"""Go deep pass (scip-go / SCIP) -- the `deep_sync` engine mirroring Python/C#/Rust/TypeScript.

Most tests are pure and need no toolchain: they drive the shared SCIP reader/resolver with a committed
`index.scip` captured from a real `scip-go index` run (fixtures/goprobe.scip + its source module), so CI
exercises the resolution without scip-go installed. The end-to-end ingest test is gated on the tool
actually being available."""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from auryn.core import ingest, scip
from auryn.core.graph_client import GraphWriter
from auryn.core.scip_resolve import _is_callable_symbol, _simple_name, resolve_calls
from auryn.ingestors.go import resolution, scip_go
from auryn.ingestors.go.file_parser import parse_source
from auryn.ingestors.go.ids import project_id

_FIX = Path(__file__).parent / "fixtures"
_SCIP = _FIX / "goprobe.scip"
_SRC = _FIX / "goprobe_src"
_PROJ = project_id("goprobe")


def _fixture_files():
    # Normalize to forward slashes so the relative path matches scip-go's (and what the real ingest
    # emits via LocalSource.as_posix()); os.path.relpath would hand back backslashes on Windows.
    return [parse_source((_SRC / rel).read_bytes(), rel)
            for rel in sorted(os.path.relpath(p, _SRC).replace(os.sep, "/")
                              for p in glob.glob(str(_SRC / "**/*.go"), recursive=True))]


def _fixture_locations():
    return resolution.callable_locations(_fixture_files(), _PROJ)


# -- SCIP reader (shared core reader; scip-go uses the TYPED single_line_range, not the deprecated one) --

def test_scip_reader_decodes_typed_ranges():
    docs = scip.parse_index(_SCIP.read_bytes())
    assert {d.relative_path for d in docs} >= {"app/service.go", "model/store.go"}
    # scip-go emits single_line_range(8)/multi_line_range(9); the reader must still surface occurrences
    total = sum(len(d.occurrences) for d in docs)
    assert total > 0
    svc = next(d for d in docs if d.relative_path == "app/service.go")
    assert any(o.is_definition and o.symbol.endswith("Save().") for o in svc.occurrences)


def test_symbol_helpers_on_go_symbols():
    pre = "scip-go gomod example.com/acme/proj 4b6486384ae2 "
    assert _is_callable_symbol(pre + "`example.com/acme/proj/app`/Run().")
    assert _is_callable_symbol(pre + "`example.com/acme/proj/app`/Service#Save().")
    assert not _is_callable_symbol(pre + "`example.com/acme/proj/app`/Service#")   # the type
    assert not _is_callable_symbol("local 2")
    # the backtick-wrapped import path holds `/` and `.`, which must NOT be mistaken for separators
    assert _simple_name(pre + "`example.com/acme/proj/app`/Run().") == "Run"
    assert _simple_name(pre + "`example.com/acme/proj/app`/Service#Save().") == "Save"
    assert _simple_name(pre + "`example.com/acme/proj/model`/New().") == "New"


# -- callable_locations parity (deep edges must land on the fast pass's node ids) -----------------

def test_callable_locations_match_resolution_node_ids():
    files = _fixture_files()
    locs = resolution.callable_locations(files, _PROJ)
    node_ids = {
        item.key["id"]
        for item in resolution.resolve(files, _PROJ, {})
        if type(item).__name__ == "GraphNode" and item.label in ("Function", "Method")
    }
    assert {loc.id for loc in locs} <= node_ids  # every location is a real callable node
    assert {loc.name for loc in locs} >= {"Run", "NewService", "Save", "Count", "New", "Put"}


def test_callable_locations_record_every_call_site_including_chained_selectors():
    """The #802 line-precise bridge: a CallableLocation's called_sites carries (name, line) for EVERY
    syntactic call -- including a chained-selector call (`s.store.Put()`) the fast `calls` list omits -- so
    the deep pass's require_call_site gate keeps those resolutions while value references stay absent."""
    src = b"""package app

type Store struct{}

func (s *Store) Put() {}

type Service struct {
\tstore *Store
}

func (s *Service) Save() {
\ts.store.Put()
\thelper()
\ts.local()
\t_ = helper
}

func (s *Service) local() {}

func helper() {}
"""
    locs = resolution.callable_locations([parse_source(src, "app/svc.go")], _PROJ)
    save = next(loc for loc in locs if loc.name == "Save")
    names = {n for n, _ in save.called_sites}
    assert names == {"Put", "helper", "local"}  # chained `s.store.Put()` captured though it has no RawCall
    # `_ = helper` is a value reference, not a call -> helper is recorded exactly once (the helper() call)
    assert sum(1 for n, _ in save.called_sites if n == "helper") == 1
    # every site's line is the callee identifier's, 1-based, inside Save's body span
    assert all(save.line_start <= line <= save.line_end for _, line in save.called_sites)
    assert save.called_names == names  # called_names mirrors the call-site names (attribute() disambiguation)


def test_call_sites_cover_paren_generic_and_shadowed_new():
    """Forms the fast `calls` list omits but scip-go still resolves -- so the strict require_call_site gate
    must find a call site for each, or it would silently drop the deep edge (regression guard)."""
    src = b"""package app

func gen() {
\thelper()
\t(helper)()
\tF[int](x)
\tnew()
\ty.M[int](z)
}

func helper() {}

func new() {}
"""
    locs = resolution.callable_locations([parse_source(src, "app/gen.go")], _PROJ)
    sites = set(next(loc for loc in locs if loc.name == "gen").called_sites)
    # exact (name, callee-identifier line) so each form is guarded DISTINCTLY -- a name-only check would let
    # the bare `helper()` mask the parenthesized `(helper)()`, and would miss a wrong line:
    #   line 4 helper()   5 (helper)()   6 F[int](x)   7 new()   8 y.M[int](z)
    assert {("helper", 4), ("helper", 5), ("F", 6), ("new", 7), ("M", 8)} <= sites


def test_call_sites_cover_bracketed_generic_calls():
    """`F[T]()` / `pkg.F[T]()` / `F[K, V](a, b)` parse as a call over an index expression (#970): each needs
    its exact call site or require_call_site drops scip-go's edge -- but indexing a func value is no site."""
    src = b"""package app

import sets "example.com/acme/proj/sets"

func gen[T any](i int, fs []func()) {
\tEmpty[T]()
\tsets.New[string]()
\tfetch[T, int](i, i)
\tfs[i]()
}

func Empty[T any]() {}

func fetch[K, V any](k K, v V) {}
"""
    locs = resolution.callable_locations([parse_source(src, "app/gen.go")], _PROJ)
    sites = set(next(loc for loc in locs if loc.name == "gen").called_sites)
    assert sites == {("Empty", 6), ("New", 7), ("fetch", 8)}


def test_callable_locations_pick_up_type_arguments_declared_in_sibling_files():
    src = b"""package app

func Empty[T any]() {}

func run() {
    Empty[Widget]()
    Empty[Foreign]()
}

func index(Empty []func(), Widget int) {
    Empty[Widget]()
}
"""
    locs = resolution.callable_locations([
        parse_source(src, "app/calls.go"),
        parse_source(b"package app\ntype Widget struct{}\n", "app/types.go"),
        parse_source(b"package app\ntype Foreign struct{}\n", "other/types.go"),
        parse_source(b"package app_test\ntype Foreign struct{}\n", "app/types_test.go"),
    ], _PROJ)
    run = next(loc for loc in locs if loc.name == "run")
    assert run.called_sites == frozenset({("Empty", 6)})
    assert not next(loc for loc in locs if loc.name == "index").called_sites

    empty = next(loc for loc in locs if loc.name == "Empty")
    symbol = "scip-go gomod ex 0 `ex/app`/Empty()."
    index = _scip_index("app/calls.go", [_scip_occ(symbol, 2, is_def=True), _scip_occ(symbol, 5)])
    result = resolve_calls(index, locs, require_call_site=True)
    assert [(edge.from_key["id"], edge.to_key["id"]) for edge in result.edges] == [(run.id, empty.id)]


def test_sibling_type_argument_sites_cover_every_callee_form_and_stay_deep_only():
    """A sibling-declared type argument behind `*`, a qualified callee and a method body all get a deferred
    site; a same-directory file of another package (`//go:build ignore` + `package main`) and the external
    test package don't count as this package; a local value shadowing the type name is no site; and the fast pass gets no name-CALLS for any of them."""
    src = b"""package app

import sets "example.com/acme/proj/sets"

type Box struct{}

func (b Box) run() {
    Empty[*Widget]()
    sets.New[Widget]()
    Empty[Tool]()
}

func Empty[T any]() {}

func shadow(Widget []func()) { Empty[Widget]() }
"""
    calls = parse_source(src, "app/calls.go")
    locs = resolution.callable_locations([
        calls,
        parse_source(b"package app\ntype Widget struct{}\n", "app/types.go"),
        parse_source(b"//go:build ignore\n\npackage main\ntype Tool struct{}\n", "app/gen.go"),
        parse_source(b"package app_test\n\nfunc ext() { Empty[Widget]() }\n", "app/ext_test.go"),
    ], _PROJ)
    run = next(loc for loc in locs if loc.name == "run")
    assert run.label == "Method"
    assert run.called_sites == frozenset({("Empty", 8), ("New", 9)})
    assert not next(loc for loc in locs if loc.name == "ext").called_sites
    assert not next(loc for loc in locs if loc.name == "shadow").called_sites  # a value, not the sibling type
    # The ambiguity is settled only by the deep pass: no fast name-call is recorded for these brackets.
    assert not next(fn for fn in calls.functions if fn.name == "run").calls


# -- the resolver: receiver-typed method dispatch + cross-package resolution ----------------------

def test_resolve_calls_resolves_what_the_name_pass_cannot():
    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs, require_call_site=True)  # as the Go overlay runs it (#802)
    by_id = {loc.id: loc for loc in locs}
    for e in deep.edges:
        assert e.properties["resolution"] == "resolved"
    pairs = {(by_id[e.from_key["id"]].name, e.to_key["id"]) for e in deep.edges}

    def to_id(caller, contains):
        return any(name == caller and contains in tid for name, tid in pairs)

    # `svc.Save()` / `svc.Count()` -- receiver-typed method dispatch the fast pass can't type (it emits no
    # such edge at all); deep resolves both to the concrete Service methods.
    assert to_id("Run", ".struct.Service.method.Save(")
    assert to_id("Run", ".struct.Service.method.Count(")
    # chained-selector calls (`svc.store.Put()` / `svc.store.Size()`) -- the fast parser omits these (the
    # receiver is too complex to name), so deep is the ONLY source of these method-dispatch edges.
    assert to_id("Save", ".struct.Store.method.Put(")
    assert to_id("Count", ".struct.Store.method.Size(")
    # `model.New()` -- a cross-PACKAGE call; deep resolves it to the in-source function.
    assert to_id("NewService", ".func.New(")


def test_resolve_calls_tracks_coverage():
    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs, require_call_site=True)
    by_name = {loc.name: loc for loc in locs}
    assert {by_name[n].id for n in ("Run", "NewService", "Save")} <= deep.covered_ids
    assert deep.metrics["resolved"] >= 5 and deep.metrics["external"] >= 1  # genuine stdlib externals kept


def test_resolve_calls_is_empty_without_matching_locations():
    deep = resolve_calls(_SCIP.read_bytes(), [])
    assert deep.edges == [] and deep.metrics["resolved"] == 0 and deep.covered_ids == set()


# -- graceful fallback -----------------------------------------------------------------------------

def _depth(graph, name):
    r = graph.ro_query("MATCH (p:Project {name:$n}) RETURN p.depth", {"n": name}).result_set
    return r[0][0] if r else None


def test_deep_falls_back_to_treesitter_when_unavailable(graph, monkeypatch):
    def _boom(_root, containment_root=None, patterns=(), processors=None):
        raise scip_go.ScipGoUnavailable("forced: no scip-go in this test")

    monkeypatch.setattr(scip_go, "run_scip", _boom)
    report = ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="gofb", deep="inline")

    go = next(r for r in report.languages if r.language == "go")
    assert go.error is None
    assert go.deep_status != "error"  # ScipGoUnavailable is HANDLED (not an escaped error)
    assert _depth(graph, "gofb") == "fast"  # deep couldn't run -> stayed at the fast graph


def test_fast_rerun_does_not_downgrade_a_deep_graph(graph):
    ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="godg", deep="off")
    assert _depth(graph, "godg") == "fast"
    # as the deep pass leaves it: deep, by the installed deep engine (core/parser_version.py)
    graph.query("MATCH (p:Project {name:'godg'}) SET p.depth='deep', p._deep_parse_version=$v",
                {"v": ingest.discover_git_languages()["go"].deep_parser_version()})
    ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="godg", deep="off")
    assert _depth(graph, "godg") == "deep"  # a fast pass must never downgrade a deep graph


# -- end-to-end with a real scip-go (gated on availability) --------------------------------------

def _scip_go_available() -> bool:
    try:
        cmd = scip_go._tool_command()
    except scip_go.ScipGoUnavailable:
        return False
    try:
        return subprocess.run([*cmd, "--version"], capture_output=True, timeout=120, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _scip_go_available(),
                    reason="requires a working scip-go (go install github.com/scip-code/scip-go/cmd/scip-go@latest)")
def test_deep_inline_resolves_calls_end_to_end(graph, tmp_path):
    import shutil

    proj = tmp_path / "goprobe"
    shutil.copytree(_SRC, proj)
    report = ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="goe", deep="inline")

    go = next(r for r in report.languages if r.language == "go")
    assert go.deep_status == "inline"
    assert _depth(graph, "goe") == "deep"  # a working scip-go upgraded the graph in place

    # receiver-typed method dispatch the name pass can't make: Run -> Service.Save, resolved.
    hit = graph.query(
        "MATCH (:Function {name:'Run'})-[c:CALLS {resolution:'resolved'}]->(m:Method {name:'Save'}) "
        "WHERE m.id CONTAINS '.struct.Service.method.Save' RETURN 1"
    ).result_set
    assert hit == [[1]]
    # a chained-selector call (`svc.store.Put()`) the fast parser omits entirely -- deep is its only source.
    chained = graph.query(
        "MATCH (:Method {name:'Save'})-[:CALLS {resolution:'resolved'}]->(m:Method {name:'Put'}) "
        "WHERE m.id CONTAINS '.struct.Store.method.Put' RETURN 1"
    ).result_set
    assert chained == [[1]]
    # cross-package model.New resolved in-source.
    real = graph.query(
        "MATCH (:Function {name:'NewService'})-[:CALLS {resolution:'resolved'}]->(f:Function {name:'New'}) "
        "WHERE f.id CONTAINS '.func.New' RETURN 1"
    ).result_set
    assert real == [[1]]


@pytest.mark.skipif(not _scip_go_available(),
                    reason="requires a working scip-go (go install github.com/scip-code/scip-go/cmd/scip-go@latest)")
def test_deep_inline_resolves_bracketed_generic_calls(graph, tmp_path):
    # #970: calls with explicit type arguments and 0 or 2+ args get a deep (scip-go) CALLS edge.
    proj = tmp_path / "gengo"
    (proj / "sets").mkdir(parents=True)
    (proj / "app").mkdir()
    (proj / "go.mod").write_text("module example.com/gen\n\ngo 1.22\n")
    (proj / "sets" / "sets.go").write_text(
        "package sets\n\nfunc New[T comparable]() map[T]struct{} { return map[T]struct{}{} }\n")
    (proj / "app" / "types.go").write_text("package app\n\ntype Widget struct{}\n")
    (proj / "app" / "app.go").write_text(
        "package app\n\n"
        'import "example.com/gen/sets"\n\n'
        "func Empty[T any]() (t T) { return }\n\n"
        "func fetch[K, V any](k K, v V) {}\n\n"
        "func Sibling() { _ = Empty[Widget]() }\n\n"
        "func Run[T any]() {\n"
        "\t_ = sets.New[string]()\n"
        "\t_ = Empty[T]()\n"
        "\tfetch[T, int](Empty[T](), 1)\n"
        "}\n")
    ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="gengo", deep="inline")
    assert _depth(graph, "gengo") == "deep"
    hit = graph.query(
        "MATCH (:Function {name:'Run'})-[:CALLS {resolution:'resolved'}]->(f:Function) RETURN f.name"
    ).result_set
    assert sorted(r[0] for r in hit) == ["Empty", "New", "fetch"]
    sibling = graph.query(
        "MATCH (:Function {name:'Sibling'})-[:CALLS {resolution:'resolved'}]->(f:Function) RETURN f.name"
    ).result_set
    assert sibling == [["Empty"]]


# -- multi-module deep pass (#895 review: containment, cross-module retention, path_prefix) --------------
import dataclasses

from auryn.core.graph_model import GraphEdge as _GraphEdge
from auryn.core.scip_resolve import DeepCalls as _DeepCalls
from auryn.ingestors.go import git_sync as _gs


class _Mod:
    def __init__(self, d):
        self.dir = d


def _loc(nid, name, rel_path):
    from auryn.core.scip_resolve import CallableLocation
    return CallableLocation(id=nid, label="Function", rel_path=rel_path,
                            line_start=1, line_end=9, name=name, called_names=frozenset())


def _calls_edge(frm, to):
    return _GraphEdge("CALLS", "Function", {"id": frm}, "Function", {"id": to}, {"resolution": "resolved"})


def test_path_prefix_rebases_module_relative_scip_paths():
    # resolve_calls(path_prefix="sub") must match a module-relative SCIP doc path `x.go` to a repo-relative
    # location `sub/x.go` -- yielding the SAME resolved edges as the unprefixed fixture.
    base_locs = _fixture_locations()
    base = resolve_calls(_SCIP.read_bytes(), base_locs, require_call_site=True)
    pref_locs = [dataclasses.replace(loc, rel_path="sub/" + loc.rel_path) for loc in base_locs]
    pref = resolve_calls(_SCIP.read_bytes(), pref_locs, require_call_site=True, path_prefix="sub")
    key = lambda d: sorted((e.from_key["id"], e.to_key["id"]) for e in d.edges)
    assert pref.edges and key(pref) == key(base)


def test_deep_resolve_modules_unions_edges_and_guards_repo_root(monkeypatch):
    mods = [_Mod("svca"), _Mod("svcb")]
    locs = [_loc("svca.fn.A", "A", "svca/a.go"), _loc("svca.fn.hA", "hA", "svca/a.go"),
            _loc("svcb.fn.B", "B", "svcb/b.go"), _loc("svcb.fn.hB", "hB", "svcb/b.go")]
    seen_calls = []
    emit_flags = []

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        seen_calls.append(("run", containment_root))
        return b"idx:" + os.path.basename(root).encode()

    def fake_resolve(scip_bytes, locations, require_call_site=True, path_prefix="", emit_implements=False):
        seen_calls.append(("resolve", path_prefix))
        emit_flags.append(emit_implements)  # guard: the deep pass must keep forwarding emit_implements=True
        if path_prefix == "svca":
            return _DeepCalls([_calls_edge("svca.fn.A", "svca.fn.hA")], {"svca.fn.A": {"hA"}},
                              {"svca.fn.A", "svca.fn.hA"}, {"resolved": 1})
        return _DeepCalls([_calls_edge("svcb.fn.B", "svcb.fn.hB")], {"svcb.fn.B": {"hB"}},
                          {"svcb.fn.B", "svcb.fn.hB"}, {"resolved": 1})

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls", fake_resolve)
    deep = _gs._deep_resolve_modules("/repo/checkout", mods, locs)
    assert sorted((e.from_key["id"], e.to_key["id"]) for e in deep.edges) == \
        [("svca.fn.A", "svca.fn.hA"), ("svcb.fn.B", "svcb.fn.hB")]
    assert sorted(p for t, p in seen_calls if t == "resolve") == ["svca", "svcb"]
    # the tool-trust check must use the WHOLE repo checkout, not the per-module dir (security #895)
    assert all(c == "/repo/checkout" for t, c in seen_calls if t == "run")
    # every module's resolve is asked for IMPLEMENTS (the interface-dispatch bridge, #915)
    assert emit_flags == [True, True]


class _ModReq:
    def __init__(self, d, reqs):
        self.dir = d
        self.requires = reqs


def test_deep_indexes_vendored_deps_when_present(monkeypatch):
    # With --include-deps the parse set includes vendored files (a location with a vendor/ path), so scip-go
    # must be told to index each required module's packages too -- its default ./... skips vendor/, leaving
    # every call INTO a dependency unresolved (the app->dep reachability gap this fix closes).
    from auryn.ingestors.go.gomod import GoRequire
    mods = [_ModReq("", [GoRequire("github.com/acme/dep", "v1.0.0", False),
                         GoRequire("golang.org/x/text", "v0.3.0", True)])]
    locs = [_loc("app.fn.A", "A", "main.go"),
            _loc("dep.fn.X", "X", "vendor/github.com/acme/dep/x.go")]  # a VENDORED callable -> has_vendored
    seen = {}

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        seen["patterns"] = patterns
        return b"idx"

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls",
                        lambda *a, **k: _DeepCalls([], {}, set(), {"resolved": 0}))
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert seen["patterns"] == ("github.com/acme/dep/...", "golang.org/x/text/...")


def test_deep_skips_dep_indexing_without_vendored_code(monkeypatch):
    # No vendored code in the graph (the default -- no --include-deps) -> no dep patterns, so we don't pay
    # to index dependencies whose nodes aren't even present. Byte-identical to the pre-fix behaviour.
    from auryn.ingestors.go.gomod import GoRequire
    mods = [_ModReq("", [GoRequire("github.com/acme/dep", "v1.0.0", False)])]
    locs = [_loc("app.fn.A", "A", "main.go")]  # no vendor/ path
    seen = {}

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        seen["patterns"] = patterns
        return b"idx"

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls",
                        lambda *a, **k: _DeepCalls([], {}, set(), {"resolved": 0}))
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert seen["patterns"] == ()


def test_deep_does_not_treat_a_myvendor_dir_as_vendored(monkeypatch):
    # "vendor/" must match a DIRECTORY component, not a substring: an ordinary `myvendor/helper.go` holds no
    # vendored dep code, so it must NOT trigger dependency indexing (CodeRabbit).
    from auryn.ingestors.go.gomod import GoRequire
    mods = [_ModReq("", [GoRequire("github.com/acme/dep", "v1.0.0", False)])]
    locs = [_loc("app.fn.A", "A", "myvendor/helper.go")]  # "vendor" is a SUBSTRING, not a path segment
    seen = {}

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        seen["patterns"] = patterns
        return b"idx"

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls",
                        lambda *a, **k: _DeepCalls([], {}, set(), {"resolved": 0}))
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert seen["patterns"] == ()


def test_deep_does_not_treat_a_nested_vendor_package_as_vendored(monkeypatch):
    # Go vendors a module's deps ONLY at its root (`<module>/vendor/...`). An ordinary package directory
    # that happens to be named `vendor` deeper in the tree (`store/vendor/helper.go`) is NOT vendored
    # dependency code, so it must not trigger dependency indexing (Copilot). The check is module-relative.
    from auryn.ingestors.go.gomod import GoRequire
    mods = [_ModReq("", [GoRequire("github.com/acme/dep", "v1.0.0", False)])]
    locs = [_loc("app.fn.A", "A", "store/vendor/helper.go")]  # `vendor` is NOT at the module root
    seen = {}

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        seen["patterns"] = patterns
        return b"idx"

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls",
                        lambda *a, **k: _DeepCalls([], {}, set(), {"resolved": 0}))
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert seen["patterns"] == ()


def test_deep_gates_dep_indexing_per_module(monkeypatch):
    # Only the module that OWNS vendored code gets its requires expanded: a vendored `svca` must not force a
    # non-vendored `svcb` to index its dependency packages (Copilot/CodeRabbit).
    from auryn.ingestors.go.gomod import GoRequire
    mods = [_ModReq("svca", [GoRequire("github.com/acme/dep", "v1.0.0", False)]),
            _ModReq("svcb", [GoRequire("golang.org/x/text", "v0.3.0", False)])]
    locs = [_loc("svca.dep.X", "X", "svca/vendor/github.com/acme/dep/x.go"),  # svca HAS vendored code
            _loc("svcb.fn.B", "B", "svcb/b.go")]                               # svcb does NOT
    seen = {}

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        seen[os.path.basename(root)] = patterns
        return b"idx"

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls",
                        lambda *a, **k: _DeepCalls([], {}, set(), {"resolved": 0}))
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert seen["svca"] == ("github.com/acme/dep/...",)  # owns vendored code -> requires expanded
    assert seen["svcb"] == ()                            # no vendored code -> not expanded


def test_deep_resolve_modules_runs_scip_in_parallel(monkeypatch):
    # The per-module scip-go subprocesses run CONCURRENTLY -> wall time ~= the slowest module, not the sum.
    import threading
    import time
    mods = [_Mod(f"svc{i}") for i in range(4)]
    locs = [_loc(f"svc{i}.fn.A", "A", f"svc{i}/a.go") for i in range(4)]
    lock = threading.Lock()
    live = [0]
    peak = [0]

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.25)
        with lock:
            live[0] -= 1
        return b"idx"

    def fake_resolve(scip_bytes, locations, require_call_site=True, path_prefix="", emit_implements=False):
        return _DeepCalls([_calls_edge(f"{path_prefix}.fn.A", f"{path_prefix}.fn.B")], {}, set(), {})

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls", fake_resolve)
    # Force concurrency so the test is deterministic regardless of the runner's CPU count (the
    # real default is min(modules, cpu_count), which is 1 on a single-core CI box) -- CodeRabbit/Copilot.
    monkeypatch.setenv("AURYN_SCIP_GO_CONCURRENCY", "4")
    t0 = time.monotonic()
    deep = _gs._deep_resolve_modules("/repo", mods, locs)
    elapsed = time.monotonic() - t0
    assert peak[0] >= 2                 # several modules indexed at once (concurrency engaged)
    assert elapsed < 0.25 * len(mods) * 0.7   # comfortably under the sequential sum (1.0s)
    assert len(deep.edges) == 4         # every module's result still merged

    # the AURYN_SCIP_GO_CONCURRENCY=1 override forces the old sequential path (peak stays 1)
    peak[0] = 0
    monkeypatch.setenv("AURYN_SCIP_GO_CONCURRENCY", "1")
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert peak[0] == 1


def test_deep_resolve_modules_shares_the_processors_between_the_runs(monkeypatch):
    # scip-go compiles with one compiler per processor. When every run counts on ALL processors, a repo with
    # many modules gets modules x processors compilers at once, which used up the computer's memory.
    import threading
    import time
    monkeypatch.delenv("AURYN_SCIP_GO_CONCURRENCY", raising=False)
    monkeypatch.setattr(_gs, "_processors", lambda: 8)
    mods = [_Mod("")] + [_Mod(f"svc{i}") for i in range(11)]
    locs = [_loc(f"fn.R{i}", f"R{i}", "a.go") for i in range(60)]                 # one big module ...
    locs += [_loc(f"svc{i}.fn.A", "A", f"svc{i}/a.go") for i in range(11)]        # ... and many small ones
    lock = threading.Lock()
    live = [0]
    peak = [0]
    given = {}

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        with lock:
            given[root] = processors
            live[0] += processors
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        with lock:
            live[0] -= processors
        return b"idx"

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls",
                        lambda *a, **k: _DeepCalls([], {}, set(), {}))
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert len(given) == 12 and peak[0] < 2 * 8
    assert given.pop("/repo") == 7 and set(given.values()) == {1}  # the big module is not held up by the split

    # a run that is never beside another one keeps every processor: a single module, or one after the other
    given.clear()
    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip",
                        lambda root, containment_root=None, patterns=(), processors=None: given.update({root: processors}) or b"idx")
    _gs._deep_resolve_modules("/repo", mods[:1], locs)
    assert given == {"/repo": None}
    monkeypatch.setenv("AURYN_SCIP_GO_CONCURRENCY", "1")
    _gs._deep_resolve_modules("/repo", mods, locs)
    assert len(given) == 12 and set(given.values()) == {None}


def test_processor_shares_use_every_processor_and_bound_the_compilers(monkeypatch):
    # callables per module: equal ones, one big module, and the shapes of etcd and Kubernetes
    for sizes in ([50, 50], [97, 1, 1, 1], [35, 24, 9, 9, 8, 5, 4, 3, 2, 1, 0, 0, 0], [42, 18, 9] + [1] * 38, [1] * 7):
        for processors in (2, 4, 12, 24, 64):
            monkeypatch.setattr(_gs, "_processors", lambda n=processors: n)
            workers = min(len(sizes), processors)
            shares = sorted(_gs._processor_shares(dict(enumerate(sizes)), workers).values())
            assert shares[0] >= 1
            assert processors <= sum(shares[-workers:]) < 2 * processors  # the biggest runs, live together


def test_processor_shares_follow_the_users_concurrency(monkeypatch):
    monkeypatch.setattr(_gs, "_processors", lambda: 12)
    sizes = dict.fromkeys(range(40), 1)
    assert set(_gs._processor_shares(sizes, 4).values()) == {3}   # fewer runs at once: each may use more
    assert set(_gs._processor_shares(sizes, 30).values()) == {1}  # more runs than processors: never 0
    assert _gs._processor_shares({"a": 0, "b": 0}, 2) == {"a": 6, "b": 6}  # no callable at all


@pytest.mark.parametrize("own, limits, expected", [
    ("0::/\n", {".": "200000 100000"}, 2),  # a container with a cgroup namespace of its own: it is the top
    ("0::/app.slice/app.service\n", {"app.slice/app.service": "200000 100000"}, 2),  # systemd's CPUQuota
    ("0::/app.slice/app.service\n", {"app.slice": "200000 100000", "app.slice/app.service": "max 100000"}, 2),
    ("0::/app.slice/app.service\n", {"app.slice": "200000 100000", "app.slice/app.service": "400000 100000"}, 2),
    ("0::/app.slice/app.service\n", {"app.slice": "400000 100000", "app.slice/app.service": "200000 100000"}, 2),
    ("0::/docker/abc\n", {".": "200000 100000"}, 2),  # the path from outside: no such folder in the container
    ("0::/app.slice/app.service\n", {"app.slice": "max 100000", "app.slice/app.service": "max 100000"}, 24),
    ("0::/app.slice/app.service\n", {"app.slice/other.service": "200000 100000"}, 24),  # not above this process
    ("0::/\n", {".": "150000 100000"}, 2), ("0::/\n", {".": "50000 100000"}, 1),  # rounded up, never 0
    ("0::/\n", {".": "9900000 100000"}, 24),  # more than the computer has
    ("4:cpu,cpuacct:/docker/abc\n", {}, 24),  # cgroup v1 is not read
    (None, {}, 24),  # not Linux
])
def test_processors_follow_the_limit_of_every_cgroup_above(monkeypatch, tmp_path, own, limits, expected):
    # Go keeps to a limit only while GOMAXPROCS is unset. A share of ALL processors would give a module more
    # compilers than it had without a share. With 3 modules, 24 processors and a limit of 2: 3 x 8, not 3 x 2.
    if own is not None:
        (tmp_path / "own").write_text(own)
    for group, limit in limits.items():
        (tmp_path / "groups" / group).mkdir(parents=True, exist_ok=True)
        (tmp_path / "groups" / group / "cpu.max").write_text(limit + "\n")
    monkeypatch.setattr(_gs, "_OWN_CGROUP", str(tmp_path / "own"))
    monkeypatch.setattr(_gs, "_CGROUPS", str(tmp_path / "groups"))
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: range(24), raising=False)  # macOS has none
    monkeypatch.delenv("AURYN_SCIP_GO_CONCURRENCY", raising=False)
    assert _gs._processors() == _gs._scip_concurrency() == expected
    shares = _gs._processor_shares({"a": 1, "b": 1, "c": 1}, min(3, expected))
    assert all(share is None or share <= expected for share in shares.values())


def test_deep_resolve_modules_skips_a_module_that_fails_to_index(monkeypatch):
    mods = [_Mod("svca"), _Mod("svcb")]
    locs = [_loc("svca.fn.A", "A", "svca/a.go"), _loc("svca.fn.hA", "hA", "svca/a.go")]

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        if root.endswith("svcb"):
            raise scip_go.ScipGoUnavailable("svcb won't load")
        return b"ok"

    def fake_resolve(scip_bytes, locations, require_call_site=True, path_prefix="", emit_implements=False):
        return _DeepCalls([_calls_edge("svca.fn.A", "svca.fn.hA")], {"svca.fn.A": {"hA"}},
                          {"svca.fn.A", "svca.fn.hA"}, {"resolved": 1})

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls", fake_resolve)
    deep = _gs._deep_resolve_modules("/repo", mods, locs)
    assert deep is not None  # one module failing doesn't sink the pass
    assert [(e.from_key["id"], e.to_key["id"]) for e in deep.edges] == [("svca.fn.A", "svca.fn.hA")]
    # the PARTIAL result is flagged so _deep_sync_at keeps depth=fast (not "deep"): the skipped module's
    # deep-only IMPLEMENTS would otherwise be silently dropped while claiming full depth (#915).
    assert deep.metrics["skipped_modules"] == 1

    # but if EVERY module fails, return None (full fast fallback)
    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip",
                        lambda root, containment_root=None, patterns=(), processors=None: (_ for _ in ()).throw(scip_go.ScipGoUnavailable("x")))
    assert _gs._deep_resolve_modules("/repo", mods, locs) is None


def test_cross_module_fast_edge_is_retained(monkeypatch):
    # module A calls `Bar`, defined in module B. A's index marks Bar external (B not in A's index). That
    # external mark must NOT propagate (the fast A->Bar project edge has no deep replacement) -- while a
    # genuine external (`Printf`, no project def) still propagates so its wrong-local guess is dropped.
    mods = [_Mod("svca"), _Mod("svcb")]
    locs = [_loc("svca.fn.A", "A", "svca/a.go"), _loc("svcb.fn.Bar", "Bar", "svcb/b.go")]

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        return b"ok"

    def fake_resolve(scip_bytes, locations, require_call_site=True, path_prefix="", emit_implements=False):
        if path_prefix == "svca":
            return _DeepCalls([], {"svca.fn.A": {"Bar", "Printf"}}, {"svca.fn.A"}, {"external": 2})
        return _DeepCalls([], {}, {"svcb.fn.Bar"}, {})

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls", fake_resolve)
    deep = _gs._deep_resolve_modules("/repo", mods, locs)
    # Bar (cross-module project callable) withheld -> fast edge survives; Printf (true external) kept -> dropped
    assert deep.seen_by_caller.get("svca.fn.A") == {"Printf"}


def test_deep_sync_falls_back_when_core_resolve_calls_lacks_path_prefix(monkeypatch):
    # an older auryn-core whose resolve_calls has no path_prefix would TypeError past the ScipGoUnavailable
    # handler; the inspect guard must detect it and return None so the tree-sitter fallback runs.
    def old_resolve(scip_bytes, locations, require_call_site=True):  # no path_prefix
        return _DeepCalls([], {}, set(), {})

    monkeypatch.setattr("auryn.core.scip_resolve.resolve_calls", old_resolve)
    out = _gs._deep_sync_at(None, None, "sha", [], {}, [], _PROJ, "p", "uri", None, 0.0,
                            is_upgrade=False, entry_sha=None)
    assert out is None


# -- interface-method flag + Go->core term-dispatch bridge (Copilot #896) -------------------------
# A regression that dropped `is_interface_method=True` in callable_locations would leave every Go
# interface / gRPC client `stub.Method()` dispatch unresolved while the other tests still pass. These
# guard the flag AND exercise the term occurrence resolving THROUGH the Go-produced location.

def _vi(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _lf(fn, payload):
    return _vi((fn << 3) | 2) + _vi(len(payload)) + payload


def _scip_occ(symbol, line0, is_def=False):
    body = _lf(1, _vi(line0) + _vi(0) + _vi(0)) + _lf(2, symbol.encode())
    if is_def:
        body += _vi((3 << 3) | 0) + _vi(0x1)
    return body


def _scip_sym_info(symbol, implements=()):
    body = _lf(1, symbol.encode())
    for impl in implements:
        body += _lf(4, _lf(1, impl.encode()) + _vi((3 << 3) | 0) + _vi(0x1))  # Relationship{symbol, is_impl}
    return body


def _scip_index(path, occs, symbols=()):
    doc = _lf(1, path.encode()) + b"".join(_lf(2, o) for o in occs) + b"".join(_lf(3, s) for s in symbols)
    return _lf(2, doc)


_IFACE_SRC = b"""package app

type Greeter interface {
\tHello() string
}

func useGreeter(g Greeter) string {
\treturn g.Hello()
}
"""


def test_interface_method_spec_is_flagged_in_callable_locations():
    locs = resolution.callable_locations([parse_source(_IFACE_SRC, "app/svc.go")], _PROJ)
    hello = next(loc for loc in locs if loc.name == "Hello")
    assert hello.is_interface_method is True
    # the caller is NOT flagged -- only interface specs are
    assert next(loc for loc in locs if loc.name == "useGreeter").is_interface_method is False


def test_term_occurrence_resolves_through_the_go_interface_location():
    from auryn.core.scip_resolve import resolve_calls
    locs = resolution.callable_locations([parse_source(_IFACE_SRC, "app/svc.go")], _PROJ)
    hello = next(loc for loc in locs if loc.name == "Hello")
    useg = next(loc for loc in locs if loc.name == "useGreeter")
    term = "scip-go gomod ex 0 `ex/app`/Greeter#Hello."
    occs = [_scip_occ(term, 3, is_def=True),  # the Hello spec, line 4
            _scip_occ(term, 7)]               # the g.Hello() dispatch, line 8 (inside useGreeter)
    deep = resolve_calls(_scip_index("app/svc.go", occs), locs, require_call_site=True)
    assert (useg.id, hello.id) in {(e.from_key["id"], e.to_key["id"]) for e in deep.edges}


def test_run_scip_forces_vendor_mode_only_when_indexing_deps(monkeypatch):
    # When dep patterns are passed (the graph has vendored code), scip-go must resolve those import paths
    # to the VENDORED tree, not the module cache, or the SCIP paths won't join the vendored nodes (cubic
    # #909). We force that with GOFLAGS=-mod=vendor -- but only for the dep-indexing run, and preserving
    # the caller's other GOFLAGS. Clear the ambient GOFLAGS so the test doesn't depend on the dev's env.
    from auryn.core import scip_runner

    monkeypatch.delenv("GOFLAGS", raising=False)
    captured = {}
    monkeypatch.setattr(scip_go, "_tool_command", lambda: ["scip-go"])
    monkeypatch.setattr(scip_runner, "is_inside", lambda *a, **k: False)

    def fake_run_indexer(argv, *, cwd, out_path, timeout, tool, unavailable, env):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        return b"idx"

    monkeypatch.setattr(scip_runner, "run_indexer", fake_run_indexer)

    scip_go.run_scip("/repo/mod", patterns=("github.com/acme/dep/...",))
    assert "./..." in captured["argv"] and "github.com/acme/dep/..." in captured["argv"]
    assert captured["env"]["GOFLAGS"] == "-mod=vendor"  # forced to the vendored tree

    scip_go.run_scip("/repo/mod")  # no deps -> no forced vendor mode (a non-vendored repo has no vendor/)
    assert "GOFLAGS" not in captured["env"]

    # the caller's other GOFLAGS are preserved; only -mod is overridden (our -mod=vendor wins).
    monkeypatch.setenv("GOFLAGS", "-tags=integration -mod=mod")
    scip_go.run_scip("/repo/mod", patterns=("x/y/...",))
    assert captured["env"]["GOFLAGS"] == "-tags=integration -mod=vendor"


def test_run_scip_hands_its_share_of_the_processors_to_go(monkeypatch):
    from auryn.core import scip_runner

    monkeypatch.delenv("GOMAXPROCS", raising=False)
    monkeypatch.setenv("GOFLAGS", "-p=2")
    env = {}
    monkeypatch.setattr(scip_go, "_tool_command", lambda: ["scip-go"])
    monkeypatch.setattr(scip_runner, "is_inside", lambda *a, **k: False)
    monkeypatch.setattr(scip_runner, "run_indexer", lambda argv, **kw: env.clear() or env.update(kw["env"]) or b"idx")

    scip_go.run_scip("/repo/mod", processors=3)
    assert env["GOMAXPROCS"] == "3"
    scip_go.run_scip("/repo/mod")  # no share (a single module): Go's own default
    assert "GOMAXPROCS" not in env
    monkeypatch.setenv("GOMAXPROCS", "5")
    scip_go.run_scip("/repo/mod", processors=3)
    assert env["GOMAXPROCS"] == "5" and env["GOFLAGS"] == "-p=2"  # the user's own settings stay


_IFACE_IMPL_SRC = b"""package app

type Greeter interface {
\tHello() string
}

type HTMLGreeter struct{}

func (h HTMLGreeter) Hello() string { return sink() }

func sink() string { return "x" }

func useGreeter(g Greeter) string { return g.Hello() }
"""


def test_emit_implements_bridges_interface_dispatch_to_the_concrete_impl():
    # The end-to-end interface-dispatch reachability bridge on a real Go fixture: the `g.Hello()` dispatch
    # resolves only to the bodiless interface spec (Greeter.Hello), which reaches nothing; the concrete
    # HTMLGreeter.Hello carries the body that reaches sink(). The IMPLEMENTS edge SCIP emits from the
    # implementation relationship lets reachability cross the dispatch (useGreeter -> sink).
    from auryn.core.scip_resolve import resolve_calls
    locs = resolution.callable_locations([parse_source(_IFACE_IMPL_SRC, "app/svc.go")], _PROJ)
    spec = next(loc for loc in locs if loc.name == "Hello" and loc.is_interface_method)
    impl = next(loc for loc in locs if loc.name == "Hello" and not loc.is_interface_method)
    sink = next(loc for loc in locs if loc.name == "sink")
    useg = next(loc for loc in locs if loc.name == "useGreeter")
    spec_term = "scip-go gomod ex 0 `ex/app`/Greeter#Hello."
    impl_meth = "scip-go gomod ex 0 `ex/app`/HTMLGreeter#Hello()."
    sink_fn = "scip-go gomod ex 0 `ex/app`/sink()."
    occs = [
        _scip_occ(spec_term, 3, is_def=True),   # interface spec Hello, line 4
        _scip_occ(impl_meth, 8, is_def=True),   # concrete HTMLGreeter.Hello, line 9
        _scip_occ(sink_fn, 8),                  # sink() call inside the concrete body, line 9
        _scip_occ(sink_fn, 10, is_def=True),    # sink def, line 11
        _scip_occ(spec_term, 12),               # g.Hello() dispatch inside useGreeter, line 13
    ]
    symbols = [_scip_sym_info(impl_meth, implements=[spec_term])]
    deep = resolve_calls(_scip_index("app/svc.go", occs, symbols), locs,
                         require_call_site=True, emit_implements=True)
    calls = {(e.from_key["id"], e.to_key["id"]) for e in deep.edges}
    impls = {(e.rel_type, e.from_key["id"], e.to_key["id"]) for e in deep.impl_edges}
    # the dispatch resolves to the spec; the concrete body reaches sink; IMPLEMENTS bridges spec<->impl
    assert (useg.id, spec.id) in calls
    assert (impl.id, sink.id) in calls
    assert ("IMPLEMENTS", impl.id, spec.id) in impls
    # reachability over CALLS u IMPLEMENTS (crossable either way): useGreeter -> sink
    adj = {}
    for a, b in calls:
        adj.setdefault(a, set()).add(b)
    for _, a, b in impls:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    seen, stack = set(), [useg.id]
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        stack.extend(adj.get(n, ()))
    assert sink.id in seen  # bridged
    # and WITHOUT the bridge it does not reach -- the dispatch is a dead-end at the spec
    adj_calls = {}
    for a, b in calls:
        adj_calls.setdefault(a, set()).add(b)
    seen2, stack2 = set(), [useg.id]
    while stack2:
        n = stack2.pop()
        if n in seen2:
            continue
        seen2.add(n)
        stack2.extend(adj_calls.get(n, ()))
    assert sink.id not in seen2


# -- calls between modules of one repo (go.work / Kubernetes staging/ modules) ----------------------------
# scip-go runs once per module, so module A's call into module B is "external" in A's index. Each module keeps
# those calls as `pending`, and `link_indexes` resolves them against the other modules' definitions, matching
# symbols without their version field (A writes its go.mod's view of B's version, B writes its own).

_LIB_SRC = b"""package meta

type ObjectMeta struct{ Annotations map[string]string }

func (m *ObjectMeta) SetAnnotations(a map[string]string) { m.Annotations = a }

type Annotated interface {
\tSetAnnotations(a map[string]string)
}
"""

_APP_SRC = b"""package main

import "example.com/lib/meta"

type Pod struct{ ObjectMeta meta.ObjectMeta }

func run(p *Pod) {
\tp.ObjectMeta.SetAnnotations(nil)
}

type Job struct{}

func (j *Job) SetAnnotations(a map[string]string) {}
"""

_SET_DEF = "scip-go gomod example.com/lib 1a2b3c4d `example.com/lib/meta`/ObjectMeta#SetAnnotations()."
_SET_REF = "scip-go gomod example.com/lib v0.0.0 `example.com/lib/meta`/ObjectMeta#SetAnnotations()."
_SPEC_DEF = "scip-go gomod example.com/lib 1a2b3c4d `example.com/lib/meta`/Annotated#SetAnnotations."
_SPEC_REF = "scip-go gomod example.com/lib v0.0.0 `example.com/lib/meta`/Annotated#SetAnnotations."
_JOB_SET = "scip-go gomod example.com/app . `example.com/app`/Job#SetAnnotations()."


def _occ_at(symbol, src, line0, name, is_def=False):
    col = src.split(b"\n")[line0].index(name.encode())
    body = _lf(1, _vi(line0) + _vi(col) + _vi(col + len(name))) + _lf(2, symbol.encode())
    if is_def:
        body += _vi((3 << 3) | 0) + _vi(0x1)
    return body


def _two_module_locations():
    files = [parse_source(_LIB_SRC, "lib/meta/meta.go"), parse_source(_APP_SRC, "app/main.go")]
    locs = resolution.callable_locations(files, _PROJ)
    return locs, next(loc for loc in locs if loc.name == "run"), \
        next(loc for loc in locs if loc.name == "SetAnnotations" and loc.rel_path.startswith("lib/")
             and not loc.is_interface_method)


def _lib_index():  # module-relative paths, as scip-go writes them with --module-root=lib
    return _scip_index("meta/meta.go", [_occ_at(_SET_DEF, _LIB_SRC, 4, "SetAnnotations", is_def=True),
                                        _occ_at(_SPEC_DEF, _LIB_SRC, 7, "SetAnnotations", is_def=True)])


def _app_index():
    return _scip_index("main.go", [_occ_at(_SET_REF, _APP_SRC, 7, "SetAnnotations"),
                                   _occ_at(_JOB_SET, _APP_SRC, 12, "SetAnnotations", is_def=True)],
                       [_scip_sym_info(_JOB_SET, implements=[_SPEC_REF])])


def _per_module(monkeypatch, by_root):
    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip",
                        lambda root, containment_root=None, patterns=(), processors=None: by_root[os.path.basename(root)])


# scip-go asks the web about every package of a sibling module outside its `--module-root`. So a module that a
# `go.work` lists is indexed from the folder of that file, where every sibling lies inside the root.

def _go_work_of_the_test_only(monkeypatch):
    monkeypatch.setenv("GOENV", "off")  # a `GOWORK=off` saved with `go env -w` would hide the go.work of the test
    monkeypatch.delenv("GOWORK", raising=False)


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_a_module_of_a_workspace_is_indexed_from_the_folder_of_its_go_work(monkeypatch, tmp_path):
    _go_work_of_the_test_only(monkeypatch)
    src = tmp_path / "src"
    for folder in ("a/app", "a lib", "lib", "unlisted", "_tool", "../beside"):
        (src / folder).mkdir(parents=True)
    whole_path = json.dumps(str(src / "lib"))
    (src / "go.work").write_text(f'go 1.24\n\nuse (\n\t. // not ./unlisted\n\t./a/app\n\t"./a lib"\n\t{whole_path}\n)\n'
                                 'use ./_tool\nuse ../beside\n')

    def call(module, checkout=tmp_path):
        return scip_go.workspace_call(str(tmp_path / module), "example.com/m", str(checkout))

    root = [f"--module-root={src}", "--module-path=example.com/m"]
    assert call("src/a/app") == ([*root, "./a/app/..."], "src")
    assert call("src/a lib") == ([*root, "./a lib/..."], "src")
    assert call("src/lib", src) == ([*root, "./lib/..."], ".")
    assert call("src/unlisted") is None
    assert call("src") is None  # in the folder of go.work every sibling lies inside the root already
    assert call("src/_tool") is None  # `go list ./_tool/...` finds nothing, `go list ./...` inside _tool does
    assert call("src/lib", src / "lib") is None  # the go.work lies outside the checkout
    monkeypatch.setenv("GOWORK", str(src / "go.work"))
    assert call("beside") is None
    for wrong in ("off", str(src / "missing.work")):
        monkeypatch.setenv("GOWORK", wrong)
        assert call("src/lib") is None


def test_workspace_call_runs_no_go_from_inside_the_checkout(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(scip_go.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setattr(scip_go.shutil, "which", lambda name: str(tmp_path / "bin" / "go"))
    assert scip_go.workspace_call(str(tmp_path / "lib"), "example.com/lib", str(tmp_path)) is None
    assert ran == []


def test_deep_resolve_modules_joins_the_paths_of_a_module_indexed_from_its_workspace(monkeypatch):
    # `lib` is indexed from the folder of go.work, so its paths start there; `app` is not in the workspace and
    # `dep` is indexed together with its vendored packages, so both keep the call from their own folder.
    from auryn.core import scip_runner
    from auryn.ingestors.go.gomod import GoModule, GoRequire
    locs, run, set_ann = _two_module_locations()
    locs += resolution.callable_locations([parse_source(_GET_SRC % b"x", "dep/vendor/x/x.go")], _PROJ)
    lib = _scip_index("lib/meta/meta.go", [_occ_at(_SET_DEF, _LIB_SRC, 4, "SetAnnotations", is_def=True)])
    from_go_work = ["--module-root=/repo", "--module-path=example.com/lib", "./lib/..."]
    app_dir, dep_dir, lib_dir = (os.path.join("/repo", d) for d in ("app", "dep", "lib"))  # Windows: "/repo\\app"
    asked, runs = [], {}

    def fake_call(module_dir, module_path, checkout):
        asked.append((module_dir, module_path, checkout))
        return (from_go_work, ".") if module_path == "example.com/lib" else None

    def fake_run_indexer(argv, *, cwd, **kw):
        runs[os.path.basename(cwd)] = [a for a in argv if a.startswith(("--module", "./"))]
        return {"lib": lib, "app": _app_index(), "dep": _scip_index("dep.go", [])}[os.path.basename(cwd)]

    monkeypatch.setattr(scip_go, "workspace_call", fake_call)
    monkeypatch.setattr(scip_go, "_tool_command", lambda: ["/elsewhere/scip-go"])
    monkeypatch.setattr(scip_runner, "run_indexer", fake_run_indexer)
    modules = [GoModule(d, f"example.com/{d}", None, [GoRequire("x", "v1", False)]) for d in ("app", "dep", "lib")]
    deep = _gs._deep_resolve_modules("/repo", modules, locs)
    assert runs == {"lib": from_go_work, "app": [f"--module-root={app_dir}"], "dep": [f"--module-root={dep_dir}", "./..."]}
    assert sorted(asked) == [(app_dir, "example.com/app", "/repo"), (lib_dir, "example.com/lib", "/repo")]
    assert (run.id, set_ann.id) in {(e.from_key["id"], e.to_key["id"]) for e in deep.edges}


@pytest.mark.skipif(not _scip_go_available(),
                    reason="requires a working scip-go (go install github.com/scip-code/scip-go/cmd/scip-go@latest)")
def test_the_deep_pass_asks_the_web_nothing_about_the_modules_of_a_workspace(graph, monkeypatch, tmp_path):
    import http.server
    import threading
    asked = []

    class Refuse(http.server.BaseHTTPRequestHandler):  # stands in for the web: writes the question down, says no
        def do_GET(self):
            asked.append(self.path)
            self.send_error(502)
        do_CONNECT = do_GET

        def log_message(self, *args):
            pass

    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Refuse)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{web.server_address[1]}")
    monkeypatch.setenv("GOPROXY", "off")  # `go` itself needs no download here
    _go_work_of_the_test_only(monkeypatch)
    for name in ("NO_PROXY", "no_proxy", "GOFLAGS"):
        monkeypatch.delenv(name, raising=False)
    for rel, src in {
        "src/go.work": 'go 1.24\n\nuse (\n\t"./an app"\n\t./lib\n\t./_tool\n)\n',
        "src/lib/go.mod": "module example.test/lib\n\ngo 1.24\n",
        "src/lib/meta/meta.go": "package meta\n\ntype M struct{}\n\nfunc (M) Save() {}\n",
        "src/an app/go.mod": "module example.test/app\n\ngo 1.24\n\nrequire example.test/lib v0.0.0\n",
        "src/an app/app.go": 'package app\n\nimport "example.test/lib/meta"\n\nfunc Run(m meta.M) { m.Save() }\n',
        "src/_tool/go.mod": "module example.test/tool\n\ngo 1.24\n",
        "src/_tool/tool.go": "package tool\n\ntype T struct{}\n\nfunc (T) Stop() {}\n\nfunc Use(t T) { t.Stop() }\n",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(src)
    try:
        ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="ws", deep="inline")
    finally:
        web.shutdown()
        web.server_close()
    assert asked == []
    assert _depth(graph, "ws") == "deep"
    resolved = graph.query("MATCH (a:Function)-[:CALLS {resolution:'resolved'}]->(b:Method) RETURN a.name, b.name "
                           "ORDER BY a.name").result_set
    assert resolved == [["Run", "Save"], ["Use", "Stop"]]


def test_unversioned_symbol_drops_only_the_version():
    from auryn.core.scip_resolve import unversioned_symbol
    assert unversioned_symbol(_SET_DEF) == unversioned_symbol(_SET_REF) == \
        "scip-go gomod example.com/lib `example.com/lib/meta`/ObjectMeta#SetAnnotations()."
    assert unversioned_symbol("local 3") == "local 3"


def test_link_indexes_resolves_a_call_into_another_index():
    from auryn.core.scip_resolve import link_indexes
    locs, run, set_ann = _two_module_locations()
    names = frozenset(loc.name for loc in locs)
    lib = resolve_calls(_lib_index(), locs, require_call_site=True, path_prefix="lib", pending_names=names)
    app = resolve_calls(_app_index(), locs, require_call_site=True, path_prefix="app", pending_names=names)
    # each index alone: the call is external, and kept as pending
    assert app.edges == [] and app.metrics["external"] == 1 and len(app.pending) == 1
    link_indexes([lib, app], locs)
    assert {(e.from_key["id"], e.to_key["id"]) for e in app.edges} == {(run.id, set_ann.id)}
    assert app.metrics["external"] == 0 and app.metrics["resolved"] == 1
    assert app.seen_by_caller[run.id] == {"SetAnnotations"}
    # without `pending_names` nothing extra is kept: a single index is unchanged
    alone = resolve_calls(_app_index(), locs, require_call_site=True, path_prefix="app")
    assert alone.pending == [] and alone.defs == {} and alone.metrics["external"] == 1


def test_deep_resolve_modules_links_calls_between_modules(monkeypatch):
    from auryn.core import scip
    locs, run, set_ann = _two_module_locations()
    _per_module(monkeypatch, {"app": _app_index(), "lib": _lib_index()})
    parses = []
    real_parse = scip.parse_index
    monkeypatch.setattr(scip, "parse_index", lambda data: parses.append(1) or real_parse(data))
    deep = _gs._deep_resolve_modules("/repo", [_Mod("app"), _Mod("lib")], locs)
    assert (run.id, set_ann.id) in {(e.from_key["id"], e.to_key["id"]) for e in deep.edges}
    assert len(parses) == 2  # each module's index is parsed once


def test_an_implements_pair_across_modules_is_linked(monkeypatch):
    # app's Job.SetAnnotations satisfies lib's Annotated interface: the IMPLEMENTS edge crosses modules too.
    locs, _, _ = _two_module_locations()
    spec = next(loc for loc in locs if loc.name == "SetAnnotations" and loc.is_interface_method)
    job = next(loc for loc in locs if loc.name == "SetAnnotations" and loc.rel_path.startswith("app/"))
    _per_module(monkeypatch, {"app": _app_index(), "lib": _lib_index()})
    deep = _gs._deep_resolve_modules("/repo", [_Mod("app"), _Mod("lib")], locs)
    assert ("IMPLEMENTS", job.id, spec.id) in {(e.rel_type, e.from_key["id"], e.to_key["id"])
                                               for e in deep.impl_edges}


def test_a_symbol_two_modules_define_stays_unresolved(monkeypatch):
    # the same version-free symbol defined by two modules (e.g. a copied package) is ambiguous: no edge
    locs, run, set_ann = _two_module_locations()
    other = parse_source(_LIB_SRC, "lib2/meta/meta.go")
    locs = locs + resolution.callable_locations([other], _PROJ)
    lib2 = _scip_index("meta/meta.go", [_occ_at(_SET_DEF, _LIB_SRC, 4, "SetAnnotations", is_def=True)])
    _per_module(monkeypatch, {"app": _app_index(), "lib": _lib_index(), "lib2": lib2})
    deep = _gs._deep_resolve_modules("/repo", [_Mod("app"), _Mod("lib"), _Mod("lib2")], locs)
    assert not any(e.from_key["id"] == run.id for e in deep.edges)


def test_a_symbol_one_module_could_not_pin_resolves_nowhere():
    # Module X defines the symbol but couldn't pin which callable it is; module Y pins one. A call from a
    # third module must not go to Y's callable -- X's definition may be the real one.
    from auryn.core.scip_resolve import DeepCalls, PendingRef, link_indexes
    locs, run, set_ann = _two_module_locations()
    sym = "scip-go gomod example.com/lib `example.com/lib/meta`/ObjectMeta#SetAnnotations()."
    x = DeepCalls([], {}, set(), {}, ambiguous={sym})
    y = DeepCalls([], {}, set(), {}, defs={sym: set_ann})
    z = DeepCalls([], {}, set(), {"external": 1, "resolved": 0},
                  pending=[PendingRef(run.id, run.label, sym, 8, "SetAnnotations", False)])
    link_indexes([x, y, z], locs)
    assert z.edges == [] and z.metrics["external"] == 1
    link_indexes([y, z], locs)  # without X's unpinned definition it resolves
    assert [(e.from_key["id"], e.to_key["id"]) for e in z.edges] == [(run.id, set_ann.id)]


def test_a_definition_with_no_fast_location_still_vetoes_a_sibling_copy():
    # lib's file is not among the fast pass's locations (e.g. filtered out) but scip-go still indexed it;
    # lib2 holds a located copy of the same version-free symbol. app's call must not resolve to lib2's copy:
    # lib's own (unlocated) definition may be the real callee.
    from auryn.core.scip_resolve import link_indexes
    app_locs = resolution.callable_locations([parse_source(_APP_SRC, "app/main.go")], _PROJ)
    lib2_locs = resolution.callable_locations([parse_source(_LIB_SRC, "lib2/meta/meta.go")], _PROJ)
    locs = app_locs + lib2_locs
    run = next(loc for loc in locs if loc.name == "run")
    names = frozenset(loc.name for loc in locs)
    lib = resolve_calls(_lib_index(), locs, require_call_site=True, path_prefix="lib", pending_names=names)
    lib2 = resolve_calls(_lib_index(), locs, require_call_site=True, path_prefix="lib2", pending_names=names)
    app = resolve_calls(_app_index(), locs, require_call_site=True, path_prefix="app", pending_names=names)
    assert lib.edges == [] and lib.metrics.get("ambiguous", 0) == 0  # no veto inside lib's own index
    link_indexes([lib, lib2, app], locs)
    assert not any(e.from_key["id"] == run.id for e in app.edges)
    assert app.unlinked == {run.id: {"SetAnnotations"}}
    link_indexes([lib2, app], locs)  # without lib's definition, lib2's copy is the only one: it resolves
    assert any(e.from_key["id"] == run.id for e in app.edges)


_CALLER_SRC = b"""package main

import (
\t"example.com/b"
\t"example.com/c"
)

func run() {
\tb.Get()
\tc.Get()
}
"""
_GET_SRC = b"package %s\n\nfunc Get() {}\n"
_B_GET = "scip-go gomod example.com/b 1a2b `example.com/b`/Get()."
_C_GET = "scip-go gomod example.com/c 1a2b `example.com/c`/Get()."


def test_an_unresolved_cross_module_call_keeps_its_fast_edge_beside_a_resolved_one(monkeypatch):
    # run() calls b.Get() and c.Get(); module c fails to index. b.Get resolves across modules, but that must
    # not retire the fast name-edges for `Get`: c.Get has no deep replacement (Naseem77, PR #994).
    files = [parse_source(_CALLER_SRC, "app/main.go"), parse_source(_GET_SRC % b"b", "b/get.go"),
             parse_source(_GET_SRC % b"c", "c/get.go")]
    locs = resolution.callable_locations(files, _PROJ)
    run = next(loc for loc in locs if loc.name == "run")
    b_get = next(loc for loc in locs if loc.name == "Get" and loc.rel_path.startswith("b/"))
    app_idx = _scip_index("main.go", [_occ_at(_B_GET, _CALLER_SRC, 8, "Get"),
                                      _occ_at(_C_GET, _CALLER_SRC, 9, "Get")])
    b_idx = _scip_index("get.go", [_occ_at(_B_GET, _GET_SRC % b"b", 2, "Get", is_def=True)])

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        if os.path.basename(root) == "c":
            raise scip_go.ScipGoUnavailable("c won't load")
        return {"app": app_idx, "b": b_idx}[os.path.basename(root)]

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    deep = _gs._deep_resolve_modules("/repo", [_Mod("app"), _Mod("b"), _Mod("c")], locs)
    assert (run.id, b_get.id) in {(e.from_key["id"], e.to_key["id"]) for e in deep.edges}
    assert "Get" not in deep.seen_by_caller.get(run.id, set())  # both fast `Get` edges survive

    # once c indexes too, both calls resolve deep and the fast edges may go
    c_idx = _scip_index("get.go", [_occ_at(_C_GET, _GET_SRC % b"c", 2, "Get", is_def=True)])
    _per_module(monkeypatch, {"app": app_idx, "b": b_idx, "c": c_idx})
    deep = _gs._deep_resolve_modules("/repo", [_Mod("app"), _Mod("b"), _Mod("c")], locs)
    assert "Get" in deep.seen_by_caller.get(run.id, set())


def test_an_unlinked_foreign_interface_call_keeps_the_fast_edge_beside_a_resolved_one():
    # run() calls SetAnnotations on lib's ObjectMeta (links) and on an interface no index defines (doesn't).
    # The interface call has no deep replacement, so it must be `unlinked` like any unresolved call -- else
    # the resolved one retires the fast `SetAnnotations` edge (Copilot, PR #994).
    from auryn.core.scip_resolve import DeepCalls, PendingRef, link_indexes
    locs, run, set_ann = _two_module_locations()
    sym = "scip-go gomod example.com/lib `example.com/lib/meta`/ObjectMeta#SetAnnotations()."
    foreign = "scip-go gomod example.com/other `example.com/other`/Setter#SetAnnotations."
    lib = DeepCalls([], {}, set(), {}, defs={sym: set_ann})
    app = DeepCalls([], {}, set(), {"external": 1, "resolved": 0},
                    pending=[PendingRef(run.id, run.label, sym, 8, "SetAnnotations", False),
                             PendingRef(run.id, run.label, foreign, 9, "SetAnnotations", True)])
    link_indexes([lib, app], locs)
    assert [(e.from_key["id"], e.to_key["id"]) for e in app.edges] == [(run.id, set_ann.id)]
    assert app.unlinked == {run.id: {"SetAnnotations"}}
    assert app.metrics["external"] == 0  # the interface term was never counted external


def test_a_kept_fast_edge_that_deep_also_wrote_is_emitted_once(graph, monkeypatch, tmp_path):
    # run() calls b.Get() and c.Get(); c fails to index, so the fast `Get` edges are kept -- including
    # run -> b.Get, which the cross-module link also writes as a deep edge. One edge per pair is emitted,
    # and the deep one wins, so a re-sync at the same state writes nothing (CodeRabbit, PR #994).
    from auryn.core.graph_sync import stream_apply as real_stream_apply
    for rel, src in {"app/main.go": _CALLER_SRC, "b/get.go": _GET_SRC % b"b", "c/get.go": _GET_SRC % b"c"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(src)
    for mod, path in {"app": "example.com/app", "b": "example.com/b", "c": "example.com/c"}.items():
        (tmp_path / mod / "go.mod").write_text(f"module {path}\n\ngo 1.21\n")
    files = [parse_source(_CALLER_SRC, "app/main.go"), parse_source(_GET_SRC % b"b", "b/get.go"),
             parse_source(_GET_SRC % b"c", "c/get.go")]
    locs = resolution.callable_locations(files, project_id("dup"))
    run = next(loc for loc in locs if loc.name == "run")
    b_get = next(loc for loc in locs if loc.name == "Get" and loc.rel_path.startswith("b/"))
    app_idx = _scip_index("main.go", [_occ_at(_B_GET, _CALLER_SRC, 8, "Get"),
                                      _occ_at(_C_GET, _CALLER_SRC, 9, "Get")])
    b_idx = _scip_index("get.go", [_occ_at(_B_GET, _GET_SRC % b"b", 2, "Get", is_def=True)])

    def fake_run(root, containment_root=None, patterns=(), processors=None):
        if os.path.basename(root) == "c":
            raise scip_go.ScipGoUnavailable("c won't load")
        return {"app": app_idx, "b": b_idx}[os.path.basename(root)]

    monkeypatch.setattr("auryn.ingestors.go.scip_go.run_scip", fake_run)
    monkeypatch.setattr("auryn.ingestors.go.scip_go.ensure_tool", lambda: None)
    emitted = []

    def spy(writer, proj_id, labels, make_target, *a, **kw):
        emitted[:] = [(i.rel_type, i.from_key["id"], i.to_key["id"]) for i in make_target()
                      if getattr(i, "rel_type", None) == "CALLS"]
        return real_stream_apply(writer, proj_id, labels, make_target, *a, **kw)

    monkeypatch.setattr(_gs, "stream_apply", spy)
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="dup", deep="inline")
    assert emitted.count(("CALLS", run.id, b_get.id)) == 1
    resolutions = graph.query("MATCH (a {id: $a})-[c:CALLS]->(b {id: $b}) RETURN c.resolution",
                              {"a": run.id, "b": b_get.id}).result_set
    assert resolutions == [["resolved"]]


_SAMELINE_SRC = b"""package main

import "example.com/b"

type A struct{}
type B struct{}

func (A) Get() {}; func (B) Get() {}

func run(a A) {
\ta.Get()
\tb.Get()
}
"""
_A_GET = "scip-go gomod example.com/app . `example.com/app`/A#Get()."
_BB_GET = "scip-go gomod example.com/app . `example.com/app`/B#Get()."


def test_a_call_to_a_same_line_ambiguous_def_keeps_its_fast_edge_beside_a_linked_one(monkeypatch):
    # A.Get and B.Get share a line, so scip-go's defs can't be pinned and run's `a.Get()` stays with its fast
    # edge. run's `b.Get()` (module b) links across modules -- that must not retire the `Get` fast edges
    # (CodeRabbit, PR #994).
    files = [parse_source(_SAMELINE_SRC, "app/main.go"), parse_source(_GET_SRC % b"b", "b/get.go")]
    locs = resolution.callable_locations(files, _PROJ)
    run = next(loc for loc in locs if loc.name == "run")
    b_get = next(loc for loc in locs if loc.name == "Get" and loc.rel_path.startswith("b/"))
    line = _SAMELINE_SRC.split(b"\n")[7]
    defs = [_lf(1, _vi(7) + _vi(col) + _vi(col + 3)) + _lf(2, sym.encode()) + _vi(3 << 3) + _vi(1)
            for sym, col in ((_A_GET, line.index(b"Get")), (_BB_GET, line.rindex(b"Get")))]
    app_idx = _scip_index("main.go", defs + [_occ_at(_A_GET, _SAMELINE_SRC, 10, "Get"),
                                             _occ_at(_B_GET, _SAMELINE_SRC, 11, "Get")])
    b_idx = _scip_index("get.go", [_occ_at(_B_GET, _GET_SRC % b"b", 2, "Get", is_def=True)])
    _per_module(monkeypatch, {"app": app_idx, "b": b_idx})
    deep = _gs._deep_resolve_modules("/repo", [_Mod("app"), _Mod("b")], locs)
    assert (run.id, b_get.id) in {(e.from_key["id"], e.to_key["id"]) for e in deep.edges}
    assert deep.metrics["ambiguous"] == 1
    assert "Get" not in deep.seen_by_caller.get(run.id, set())  # the fast `Get` edges survive
