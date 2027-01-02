"""Rust deep pass (rust-analyzer / SCIP) -- the `deep_sync` engine mirroring Python/C#.

Most tests are pure and need no toolchain: they drive the SCIP reader and the call resolver with a
committed `index.scip` captured from a real `rust-analyzer scip` run (fixtures/raprobe.scip + its
source), so CI exercises the resolution without rust-analyzer installed. The end-to-end ingest test is
gated on the tool actually being available."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from auryn.core import ingest, scip
from auryn.core.graph_client import GraphWriter
from auryn.core.scip_resolve import _is_callable_symbol, _simple_name, resolve_calls
from auryn.ingestors.rust import resolution, rust_analyzer
from auryn.ingestors.rust.file_parser import parse_source
from auryn.ingestors.rust.ids import project_id

_FIX = Path(__file__).parent / "fixtures"
_SCIP = _FIX / "raprobe.scip"
_SRC = _FIX / "raprobe_src"


def _fixture_locations():
    raws = [parse_source((_SRC / "src" / f).read_bytes(), f"src/{f}") for f in ("lib.rs", "other.rs")]
    return resolution.callable_locations(raws, project_id("raprobe"))


# -- SCIP reader --------------------------------------------------------------------------------

def test_scip_reader_decodes_documents_and_occurrences():
    docs = scip.parse_index(_SCIP.read_bytes())
    by_path = {d.relative_path: d for d in docs}
    assert set(by_path) == {"src/lib.rs", "src/other.rs"}
    lib = by_path["src/lib.rs"]
    # the cross-module callee `other::deep()` is referenced (not defined) in lib.rs
    refs = {(o.symbol.split(" ", 4)[-1], o.start_line) for o in lib.occurrences if not o.is_definition}
    assert ("other/deep().", 19) in refs
    # and `helper` is defined in lib.rs
    assert any(o.is_definition and o.symbol.endswith("helper().") for o in lib.occurrences)


def test_symbol_helpers():
    assert _is_callable_symbol("rust-analyzer cargo c 1.0 Fast#Run#run().")
    assert not _is_callable_symbol("rust-analyzer cargo c 1.0 via_dyn().(x)")  # a param
    assert not _is_callable_symbol("local 7")
    assert _simple_name("rust-analyzer cargo c 1.0 Fast#Run#run().") == "run"
    assert _simple_name("rust-analyzer cargo c 1.0 other/deep().") == "deep"
    assert _simple_name("rust-analyzer cargo c 1.0 helper().") == "helper"


# -- callable_locations parity (deep edges must land on the fast pass's node ids) ----------------

def test_callable_locations_match_resolution_node_ids():
    raws = [parse_source((_SRC / "src" / f).read_bytes(), f"src/{f}") for f in ("lib.rs", "other.rs")]
    proj = project_id("raprobe")
    locs = resolution.callable_locations(raws, proj)
    node_ids = {
        item.key["id"]
        for item in resolution.resolve(raws, proj)
        if type(item).__name__ == "GraphNode" and item.label in ("Function", "Method")
    }
    assert {loc.id for loc in locs} <= node_ids  # every location is a real callable node
    assert {loc.name for loc in locs} >= {"caller", "helper", "deep", "via_dyn", "via_generic", "run"}


# -- the resolver: dynamic / generic / concrete-impl / cross-module calls ------------------------

def test_resolve_calls_resolves_what_the_name_pass_cannot():
    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs)
    assert deep.metrics["resolved"] == 5 and deep.metrics["external"] == 0
    by_id = {loc.id: loc for loc in locs}
    pairs = {(by_id[e.from_key["id"]].name, e.to_key["id"]) for e in deep.edges}
    for e in deep.edges:
        assert e.properties["resolution"] == "resolved"

    def to_id(caller_name, contains):
        return any(name == caller_name and contains in tid for name, tid in pairs)

    # `let f = Fast; f.run()` -- untyped local, resolved to the CONCRETE impl method (the name pass drops it)
    assert to_id("caller", ".struct.fast.method.run")
    # dynamic (`&dyn Run`) and generic (`T: Run`) dispatch -> the trait method (best static target)
    assert to_id("via_dyn", ".trait.run.method.run")
    assert to_id("via_generic", ".trait.run.method.run")
    # a free call and a cross-module `other::deep()` call
    assert to_id("caller", ".fn.helper(")
    assert to_id("caller", ".fn.deep(")


def test_resolve_calls_tracks_coverage_and_what_scip_resolved():
    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs)
    by_name = {loc.name: loc for loc in locs}
    # every fixture callable is in the active crate, so all are covered (overlay scope)
    assert deep.covered_ids == {loc.id for loc in locs}
    # SCIP tied `caller`'s three calls to concrete callables, so none remain unresolved after deep
    assert deep.seen_by_caller[by_name["caller"].id] == {"run", "helper", "deep"}
    unresolved = len(by_name["caller"].called_names - deep.seen_by_caller[by_name["caller"].id])
    assert unresolved == 0


def test_fn_pointer_calls_stay_unresolved_after_deep():
    # Neither a plain fn-pointer call `f()` nor one inside a macro `assert!(g())` can be tied to a
    # concrete callee -- the recomputed unresolved_calls must stay >= 1 for both (not blindly zeroed),
    # while a fully-resolved caller goes to 0.
    from auryn.ingestors.rust.git_sync import _recompute_unresolved

    locs = _fixture_locations()
    deep = resolve_calls(_SCIP.read_bytes(), locs)
    by_name = {loc.name: loc for loc in locs}
    for name in ("calls_param", "macro_fnptr"):
        loc = by_name[name]
        assert loc.id in deep.covered_ids
        assert _recompute_unresolved(loc, deep.seen_by_caller.get(loc.id, set())) >= 1
    assert _recompute_unresolved(by_name["caller"], deep.seen_by_caller.get(by_name["caller"].id, set())) == 0


def test_resolve_calls_is_empty_without_matching_locations():
    # SCIP for a different project (no overlapping files) resolves nothing -- never crashes.
    deep = resolve_calls(_SCIP.read_bytes(), [])
    assert deep.edges == [] and deep.metrics["resolved"] == 0 and deep.covered_ids == set()


def test_deep_does_not_attribute_nested_rust_calls_to_indexed_functions(monkeypatch):
    source = ("""mod other;
fn hidden() {}
fn hidden_macro() -> bool { true }
fn direct() {}
fn outer_macro() -> bool { true }
fn inline_hidden() {}
fn inline_visible() {}
fn inline_macro() -> bool { true }
fn outer() {
    fn nested() {
        hidden();
        assert!(hidden_macro());
    }
    nested();
    direct();
    assert!(outer_macro());
}
"""
        'fn sibling() {} fn compact() { let _ = "日本語の文字列でバイト列の桁を調べる"; '
        'fn local() { inline_hidden(); } local(); inline_visible(); assert!(inline_macro()); }\n'
    ).encode()
    rows = source.splitlines()
    inline_col = rows[-1].index(b"inline_hidden()")
    # The same coordinates are a real call in another document and must remain visible.
    other = b"\n" * (len(rows) - 1)
    other += b"fn unblocked() {".ljust(inline_col - len(b"crate::")) + b"crate::inline_hidden(); }\n"

    def occurrence(source, text, name, *, is_definition=False):
        needle, identifier = text.encode(), name.encode()
        line, row = next((i, row) for i, row in enumerate(source.splitlines()) if needle in row)
        col = row.index(needle) + needle.index(identifier)
        return scip.Occurrence(f"rust-analyzer cargo raprobe 0.1.0 {name}().", line, is_definition, col)

    names = ("hidden", "hidden_macro", "direct", "outer_macro", "inline_hidden", "inline_visible", "inline_macro")
    defs = tuple(occurrence(source, f"fn {name}(", name, is_definition=True)
                 for name in (*names, "outer", "sibling", "compact"))
    calls = ("hidden();", "assert!(hidden_macro()", "direct();", "assert!(outer_macro()",
             "inline_hidden();", "inline_visible();", "assert!(inline_macro()")
    refs = tuple(occurrence(source, call, name) for call, name in zip(calls, names, strict=True))
    other_occurrences = (
        occurrence(other, "fn unblocked(", "unblocked", is_definition=True),
        occurrence(other, "crate::inline_hidden()", "inline_hidden"),
    )
    monkeypatch.setattr(scip, "parse_index", lambda _: [
        scip.Document("src/lib.rs", (*defs, *refs)), scip.Document("src/other.rs", other_occurrences),
    ])
    raws = [parse_source(source, "src/lib.rs"), parse_source(other, "src/other.rs")]
    locs = resolution.callable_locations(raws, project_id("raprobe"))
    deep = resolve_calls(b"", locs)
    by_id = {loc.id: loc.name for loc in locs}
    assert {(by_id[e.from_key["id"]], by_id[e.to_key["id"]]) for e in deep.edges} == {
        ("outer", "direct"), ("outer", "outer_macro"), ("compact", "inline_visible"),
        ("compact", "inline_macro"), ("unblocked", "inline_hidden"),
    }
    assert {by_id[caller]: seen for caller, seen in deep.seen_by_caller.items()} == {
        "outer": {"direct", "outer_macro"}, "compact": {"inline_visible", "inline_macro"},
        "unblocked": {"inline_hidden"},
    }


def test_a_call_inside_a_macro_function_is_that_functions(monkeypatch):
    """Also when only the enclosing function's own calls name the callee."""
    lines = ["fn helper() {}", "fn register() {", "    reg!(fn inner() { assert!(helper()); });", "    helper();", "}"]
    locs = resolution.callable_locations([parse_source("\n".join(lines).encode(), "src/a.rs")], project_id("p"))
    monkeypatch.setattr(scip, "parse_index", lambda _: [scip.Document("src/a.rs", tuple(
        scip.Occurrence("rust-analyzer cargo p 0.1.0 a/helper().", i, i == 0, lines[i].index("helper"))
        for i in (0, 2, 3)))])
    deep = resolve_calls(b"", locs)
    name = {loc.id: loc.name for loc in locs}
    assert {(name[e.from_key["id"]], name[e.to_key["id"]], tuple(e.properties["lines"])) for e in deep.edges} == {
        ("inner", "helper", (3,)), ("register", "helper", (4,))}


# -- rustup chooses the toolchain from the indexed workspace ------------------------------------

def test_scip_uses_each_workspace_toolchain(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AURYN_RUST_ANALYZER", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: name)  # relative PATH entry
    rustup_commands = []

    def run(argv, *, cwd=None, **kwargs):
        if argv[1:] == ["which", "rust-analyzer"]:
            rustup_commands.append(argv[0])
            pin = Path(cwd or ".") / "rust-toolchain"
            channel = pin.read_text() if pin.exists() else "default"
            return subprocess.CompletedProcess(argv, 0, str(tmp_path / channel))
        # Make the fake index identify the binary that actually received the SCIP command.
        Path(argv[-1]).write_bytes(Path(argv[0]).name.encode())
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    (tmp_path / "default").touch()
    for channel in ("stable", "nightly"):
        (tmp_path / channel).touch(mode=0o755)
        root = tmp_path / f"project-{channel}"
        root.mkdir()
        (root / "rust-toolchain").write_text(channel)
        assert rust_analyzer.run_scip(str(root)) == channel.encode()
        assert Path.cwd() == tmp_path
    assert rustup_commands == [str(tmp_path / "rustup")] * 2


@pytest.mark.parametrize("has_rustup", [False, True])
def test_scip_discovery_preserves_override_and_path_fallback(tmp_path, monkeypatch, has_rustup):
    root = str(tmp_path / "project")
    tools = {"rust-analyzer": str(tmp_path / "rust-analyzer")}
    if has_rustup:
        tools["rustup"] = str(tmp_path / "rustup")
    monkeypatch.setattr(shutil, "which", tools.get)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, ""))
    monkeypatch.setenv("AURYN_RUST_ANALYZER", str(tmp_path / "override"))
    assert rust_analyzer._tool_command(root) == [str(tmp_path / "override")]
    monkeypatch.delenv("AURYN_RUST_ANALYZER")
    assert rust_analyzer._tool_command(root) == [str(tmp_path / "rust-analyzer")]


@pytest.mark.parametrize("answer", ["", "relative", "missing", "directory", "non-executable"])
def test_scip_unusable_rustup_answer_falls_back_to_path(tmp_path, monkeypatch, answer):
    monkeypatch.chdir(tmp_path)
    Path("relative").touch(mode=0o755)
    Path("non-executable").touch(mode=0o644)
    # Windows has no execute bit, so the permission is faked: this covers the fallback decision on every OS.
    real_access = os.access
    monkeypatch.setattr(os, "access", lambda p, mode: Path(p).name != "non-executable" and real_access(p, mode))
    path = {"": "", "relative": "relative", "directory": str(tmp_path)}.get(answer, str(tmp_path / answer))
    monkeypatch.delenv("AURYN_RUST_ANALYZER", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / name))
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, path))
    assert rust_analyzer._tool_command(str(tmp_path / "project")) == [str(tmp_path / "rust-analyzer")]


@pytest.mark.parametrize("source", ["override", "rustup", "path"])
def test_scip_refuses_an_analyzer_inside_the_indexed_tree(tmp_path, monkeypatch, source):
    root = tmp_path / "project"
    analyzer = root / "bin" / "rust-analyzer"
    analyzer.parent.mkdir(parents=True)
    analyzer.touch(mode=0o755)
    monkeypatch.delenv("AURYN_RUST_ANALYZER", raising=False)
    if source == "override":
        monkeypatch.setenv("AURYN_RUST_ANALYZER", str(analyzer))
    tools = {"rustup": str(tmp_path / "rustup")} if source == "rustup" else {"rust-analyzer": str(analyzer)}
    monkeypatch.setattr(shutil, "which", tools.get)
    ran = []
    monkeypatch.setattr(subprocess, "run",
                        lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, str(analyzer)))
    with pytest.raises(rust_analyzer.RustAnalyzerUnavailable, match="inside the indexed tree"):
        rust_analyzer.run_scip(str(root))
    assert all(argv[1:2] != ["scip"] for argv in ran)


def test_scip_runs_the_relative_override_it_checked(tmp_path, monkeypatch):
    # `./rust-analyzer` names the launcher's (outside) binary; run unanchored with cwd=root it would
    # pick up the indexed tree's copy instead, after the containment check had passed.
    root = tmp_path / "project"
    root.mkdir()
    for binary in (tmp_path / "rust-analyzer", root / "rust-analyzer"):
        binary.touch(mode=0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AURYN_RUST_ANALYZER", "./rust-analyzer")
    ran = []

    def run(argv, **kwargs):
        ran.append(argv[0])
        Path(argv[-1]).write_bytes(b"index")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert rust_analyzer.run_scip(str(root)) == b"index"
    assert Path(ran[0]).is_absolute() and Path(ran[0]).samefile(tmp_path / "rust-analyzer")


def test_scip_override_bare_name_is_a_path_lookup(tmp_path, monkeypatch):
    # `AURYN_RUST_ANALYZER=custom-analyzer` names an executable on PATH, not a file in the cwd. On
    # Windows a PATH lookup appends a PATHEXT extension, so the binary there is `custom-analyzer.exe`.
    tools = tmp_path / "bin"
    tools.mkdir()
    binary = tools / ("custom-analyzer.exe" if os.name == "nt" else "custom-analyzer")
    binary.touch(mode=0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("AURYN_RUST_ANALYZER", "custom-analyzer")
    [selected] = rust_analyzer._tool_command(str(tmp_path / "project"))
    assert Path(selected).samefile(binary)


def test_scip_override_bare_name_missing_from_path_is_unavailable(tmp_path, monkeypatch):
    # A shell never runs a bare name from the cwd; neither do we, even when a file of that name is there.
    (tmp_path / "custom-analyzer").touch(mode=0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("AURYN_RUST_ANALYZER", "custom-analyzer")
    with pytest.raises(rust_analyzer.RustAnalyzerUnavailable):
        rust_analyzer._tool_command(str(tmp_path / "project"))


def test_scip_allows_relative_path_leaving_checkout(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / ".git").mkdir(parents=True)
    analyzer = tmp_path / "tools" / "rust-analyzer"
    analyzer.parent.mkdir()
    analyzer.touch(mode=0o755)
    monkeypatch.chdir(root)
    monkeypatch.delenv("AURYN_RUST_ANALYZER", raising=False)
    monkeypatch.setattr(shutil, "which", {"rust-analyzer": "../tools/rust-analyzer"}.get)
    [selected] = rust_analyzer._tool_command(str(root))
    assert Path(selected).is_absolute() and Path(selected).samefile(analyzer)


def test_scip_anchors_a_relative_path_hit_verbatim(tmp_path, monkeypatch):
    # The hit is anchored to the launcher's cwd and otherwise left alone: on POSIX `link/..` after a
    # directory symlink is the symlink target's parent, so normalizing would change the file; resolving
    # symlinks would turn a `rust-analyzer -> rustup` proxy into rustup. Either would alter the string.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AURYN_RUST_ANALYZER", raising=False)
    monkeypatch.setattr(shutil, "which", {"rust-analyzer": "link/../rust-analyzer"}.get)
    assert rust_analyzer._tool_command(str(tmp_path / "project")) == [
        os.path.join(os.getcwd(), "link/../rust-analyzer")
    ]


# -- graceful fallback: deep mode with the tool unavailable yields the fast graph ----------------

def _depth(graph, name):
    r = graph.ro_query("MATCH (p:Project {name:$n}) RETURN p.depth", {"n": name}).result_set
    return r[0][0] if r else None


def test_deep_falls_back_to_treesitter_when_unavailable(graph, monkeypatch):
    def _boom(_root):
        raise rust_analyzer.RustAnalyzerUnavailable("forced: no rust-analyzer in this test")

    monkeypatch.setattr(rust_analyzer, "run_scip", _boom)
    report = ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="rafb", deep="inline")

    rust = next(r for r in report.languages if r.language == "rust")
    assert rust.error is None
    assert _depth(graph, "rafb") == "fast"  # deep couldn't run -> stayed at the fast graph
    # the fast pass's honesty signal is intact (unresolved_calls present on a generic-dispatch fn)
    r = graph.ro_query("MATCH (f:Function {name:'via_generic'}) RETURN f.unresolved_calls").result_set
    assert r and r[0][0] >= 1


def test_fast_rerun_does_not_downgrade_a_deep_graph(graph):
    # Simulate a completed deep pass by stamping the marker, then prove a fast re-run no-ops (the
    # depth short-circuit) rather than overwriting depth back to "fast" -- no rust-analyzer needed.
    ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="rank", deep="off")
    assert _depth(graph, "rank") == "fast"
    # as the deep pass leaves it: deep, by the installed deep engine (core/parser_version.py)
    graph.query("MATCH (p:Project {name:'rank'}) SET p.depth='deep', p._deep_parse_version=$v",
                {"v": ingest.discover_git_languages()["rust"].deep_parser_version()})
    ingest.ingest_directory(GraphWriter(graph), str(_SRC), project_name="rank", deep="off")
    assert _depth(graph, "rank") == "deep"  # a fast pass must never downgrade a deep graph


# -- end-to-end with a real rust-analyzer (gated on availability) --------------------------------

def _rust_analyzer_available() -> bool:
    # Must actually RUN: a `rustup` proxy (`~/.cargo/bin/rust-analyzer`) resolves on PATH even when the
    # component isn't installed, and only fails when invoked (CI hits exactly this). Probe `--version`.
    try:
        cmd = rust_analyzer._tool_command(str(_SRC))
    except rust_analyzer.RustAnalyzerUnavailable:
        return False
    try:
        return subprocess.run([*cmd, "--version"], capture_output=True, timeout=60, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _rust_analyzer_available(), reason="requires a working rust-analyzer (rustup component add rust-analyzer)")
def test_deep_inline_resolves_calls_end_to_end(graph, tmp_path):
    # Copy the cargo fixture out of the repo (rust-analyzer writes a target/ dir) and ingest it deep.
    proj = tmp_path / "raprobe"
    shutil.copytree(_SRC, proj)
    lib = proj / "src" / "lib.rs"
    with lib.open("a", encoding="utf-8") as source:
        source.write(
            '\nfn macro_target() -> bool { true }\n'
            'pub fn blank() {} pub fn from_assert() { let _ = "日本語"; assert!(macro_target()); }\n'
        )
    report = ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="rae", deep="inline")

    rust = next(r for r in report.languages if r.language == "rust")
    assert rust.deep_status == "inline"
    assert _depth(graph, "rae") == "deep"  # a working rust-analyzer upgraded the graph in place

    # the concrete-impl call the name pass can't make: caller -> Fast::run, resolved
    hit = graph.query(
        "MATCH (:Function {name:'caller'})-[c:CALLS {resolution:'resolved'}]->(m:Method {name:'run'}) "
        "WHERE m.id CONTAINS '.struct.fast.method.run' RETURN 1"
    ).result_set
    assert hit == [[1]]
    macro_callers = graph.ro_query(
        "MATCH (f:Function)-[c:CALLS {resolution:'resolved'}]->(:Function {name:'macro_target'}) "
        "RETURN f.name, f.unresolved_calls"
    ).result_set
    assert macro_callers == [["from_assert", 0]]
    # fn-pointer calls deep CANNOT resolve stay counted (not blindly zeroed) -- plain and macro-internal
    for name in ("calls_param", "macro_fnptr"):
        rp = graph.ro_query(f"MATCH (f:Function {{name:'{name}'}}) RETURN f.unresolved_calls").result_set
        assert rp and rp[0][0] >= 1
    # deep resolution zeroes the fast pass's incompleteness count
    r = graph.ro_query("MATCH (f:Function {name:'via_generic'}) RETURN f.unresolved_calls").result_set
    assert r and r[0][0] == 0


@pytest.mark.parametrize("imports,owner", [
    ("use super::*;", "Repair"),
    ("use super::Repair;", "Repair"),
    ("", "super::Repair"),
])
def test_path_loaded_impl_uses_same_owner_for_locations_and_calls(imports, owner):
    # The logical path delivery::pattern and the physical file wire.rs name the same
    # type. The impl in check.rs also reads its parent through a path attribute.
    files = {
        "src/lib.rs": "mod a { pub struct Repair; } mod delivery;",
        "src/delivery.rs": """
            #[path = "wire.rs"] mod pattern;
            impl pattern::Repair { fn read(&self) { self.interpret(); } }
            fn report(r: &pattern::Repair) { r.read(); }
        """,
        "src/wire.rs": """
            pub(super) struct Repair;
            impl Repair { pub(super) fn interpret(&self) {} }
            #[path = "check.rs"] mod check;
        """,
        "src/check.rs": f"{imports} impl {owner} {{ fn audit(&self) {{ self.read(); }} }}",
    }
    raws = [parse_source(source.encode(), path) for path, source in files.items()]
    proj = project_id("paths")
    items = list(resolution.resolve(raws, proj))
    methods = {item.properties["name"]: item.key["id"] for item in items
               if getattr(item, "label", None) == "Method"}
    locs = {loc.name: loc for loc in resolution.callable_locations(raws, proj)}
    for name, path in (("read", "src/delivery.rs"), ("interpret", "src/wire.rs"), ("audit", "src/check.rs")):
        assert methods[name].endswith(f"/module/wire.struct.repair.method.{name}()")
        assert locs[name].id == methods[name]
        assert locs[name].rel_path == path
    assert {(e.from_key["id"], e.to_key["id"]) for e in items if getattr(e, "rel_type", None) == "CALLS"} == {
        (locs[src].id, locs[dst].id) for src, dst in (("report", "read"), ("read", "interpret"), ("audit", "read"))
    }


def test_path_loaded_impl_respects_shadowing_and_ambiguous_loaders():
    files = {
        "src/lib.rs": "mod a; mod z;",
        "src/a.rs": 'pub struct T; #[path = "wire.rs"] mod child;',
        "src/z.rs": 'pub struct T; #[path = "wire.rs"] mod child;',
        "src/wire.rs": "use super::*; impl T { fn ambiguous(&self) {} }",
    }
    proj = project_id("paths")
    for local in ("", "struct T;"):
        raw = [parse_source((source + (local if path == "src/wire.rs" else "")).encode(), path)
               for path, source in files.items()]
        ids = [loc.id for loc in resolution.callable_locations(raw, proj)]
        assert ids == [n.key["id"] for n in resolution.resolve(raw, proj) if getattr(n, "label", None) == "Method"]
        if local:
            assert len(ids) == 1 and ids[0].endswith("wire.struct.t.method.ambiguous()")
        else:
            assert not ids


def test_path_loaded_impl_keeps_enclosing_owner_through_reimport():
    # middle imports Session from its parent instead of defining another type.
    # Searching the entire project by name here used to let a::Session win.
    files = {
        "src/lib.rs": "mod a { pub struct Session; } mod z;",
        "src/z.rs": "pub struct Session; mod middle;",
        "src/z/middle.rs": 'use super::Session; #[path = "extra.rs"] mod child;',
        "src/z/extra.rs": "use super::Session; impl Session { fn observe(&self) {} }",
    }
    raws = [parse_source(source.encode(), path) for path, source in files.items()]
    proj = project_id("paths")
    (loc,) = resolution.callable_locations(raws, proj)
    assert loc.id.endswith("/module/z.struct.session.method.observe()")
    assert [n.key["id"] for n in resolution.resolve(raws, proj) if getattr(n, "label", None) == "Method"] == [loc.id]


@pytest.mark.parametrize("loader", ["use T;", "use ::T;", "use T as Alias;"])
def test_path_loaded_impl_prefers_explicit_root_import_to_parent_glob(loader):
    name = "Alias" if " as " in loader else "T"
    files = {
        "src/lib.rs": "struct T; mod z;",
        "src/z.rs": 'struct T; #[path = "wire.rs"] mod child;',
        "src/wire.rs": f"{loader} use super::*; impl {name} {{ fn read(&self) {{}} }}",
    }
    raws = [parse_source(src.encode(), path) for path, src in files.items()]
    proj = project_id("paths")
    (loc,) = resolution.callable_locations(raws, proj)
    assert loc.id.endswith("/crate/lib.crate.struct.t.method.read()")
    assert [n.key["id"] for n in resolution.resolve(raws, proj) if getattr(n, "label", None) == "Method"] == [loc.id]


def test_path_loaded_impl_does_not_pick_an_inactive_parent_import_over_a_local_type():
    files = {
        "src/lib.rs": "mod z;",
        "src/z.rs": 'struct T; #[path = "wire.rs"] mod child;',
        "src/wire.rs": """
            #[cfg(unix)] struct T;
            #[cfg(not(unix))] use super::T;
            impl T { fn read(&self) {} }
            #[cfg(unix)] fn check(t: &self::T) { t.read(); }
        """,
    }
    raws = [parse_source(src.encode(), path) for path, src in files.items()]
    proj = project_id("paths")
    locs = {l.name: l.id for l in resolution.callable_locations(raws, proj)}
    assert locs["read"].endswith("/module/wire.struct.t.method.read()")
    assert any(e.from_key["id"] == locs["check"] and e.to_key["id"] == locs["read"]
               for e in resolution.resolve(raws, proj) if getattr(e, "rel_type", None) == "CALLS")


@pytest.mark.parametrize("owner", ["use super::T; impl T", "impl super::T", "use super::*; impl T"])
@pytest.mark.parametrize("other", ["crate::t::T", "crate::u::T", "absent::T"])
def test_path_loaded_impl_requires_shared_loaders_to_agree(owner, other):
    # Both cfg alternatives are parsed. A global name fallback could pick the wrong T.
    files = {
        "src/lib.rs": "mod t { pub struct T; } mod u { pub struct T; } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/a.rs": 'use crate::t::T; #[path = "wire.rs"] mod child;',
        "src/z.rs": f'use {other}; #[path = "wire.rs"] mod child;',
        "src/wire.rs": owner + " { fn read(&self) {} }",
    }
    raws = [parse_source(src.encode(), path) for path, src in files.items()]
    proj = project_id("paths")
    locs = [l.id for l in resolution.callable_locations(raws, proj)]
    assert locs == [n.key["id"] for n in resolution.resolve(raws, proj) if getattr(n, "label", None) == "Method"]
    if other == "crate::t::T":
        assert len(locs) == 1 and locs[0].endswith("/module/t.struct.t.method.read()")
    else:
        assert not locs


@pytest.mark.parametrize("imports", ["use super::*;", ""])
def test_path_loaded_impl_missing_parent_type_keeps_foreign_stub_on_resync(imports):
    # A surviving file can supply the loader. An unusable declaration without
    # a parent must not manufacture a second loading scope.
    proj = project_id("paths")
    parent = parse_source(b'#[path = "wire.rs"] mod child;', "src/z.rs")
    child = parse_source(imports.encode() + b" impl LocalTrait for External { fn visit(&self) {} }", "src/wire.rs")
    (loc,) = resolution.callable_locations([parent, child], proj)
    assert ".externtype." in loc.id
    seed = resolution.RustGraphIndex()
    seed.path_modules = resolution.path_module_aliases(parent, proj)
    seed.path_modules.append((proj, seed.path_modules[0][1]))
    methods = [n.key["id"] for n in resolution.resolve_incremental([child], proj, seed)
               if getattr(n, "label", None) == "Method"]
    assert methods == [loc.id]


@pytest.mark.parametrize(("left", "right", "expected"), [
    ("pub struct T;", "use crate::a::T;", "a"),
    ('#[path = "shared.rs"] mod m; use m::T;', '#[path = "shared.rs"] mod m; use m::T;', "shared"),
    ("use crate::t as m; use m::T;", "use crate::t as m; use m::T;", "t"),
    ("use crate::t as m; use m::T;", "use crate::u as m; use m::T;", None),
    ("use crate::t as m; use crate::u as m; use m::T;", "use m::T;", None),
    ("use n::m; use m::n; use m::T;", "use m::T;", None),
    ("pub struct T; use crate::t::T;", "use crate::a::T;", None),
    ("use m::T;", "use ::m::T;", "m"),
])
def test_shared_impl_compares_actual_types_in_each_loader(left, right, expected):
    load = '#[path = "wire.rs"] mod child;'
    files = {
        "src/lib.rs": """
            mod m { pub struct T; } mod t { pub struct T; } mod u { pub struct T; }
            #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;
        """,
        "src/a.rs": left + load,
        "src/z.rs": right + load,
        "src/shared.rs": "pub struct T;",
        "src/wire.rs": "impl super::T { fn read(&self) {} }",
    }
    raws = [parse_source(src.encode(), path) for path, src in files.items()]
    proj = project_id("paths")
    locs = [l.id for l in resolution.callable_locations(raws, proj)]
    assert locs == [n.key["id"] for n in resolution.resolve(raws, proj) if getattr(n, "label", None) == "Method"]
    if expected:
        assert len(locs) == 1 and locs[0].endswith(f"/module/{expected}.struct.t.method.read()")
    else:
        assert not locs


@pytest.mark.parametrize("ordinary", ["mod wire;", '#[path = "wire.rs"] mod wire;'])
def test_shared_impl_also_checks_the_ordinary_parent(ordinary):
    files = {
        "src/lib.rs": "struct T; #[cfg(unix)] " + ordinary + " #[cfg(not(unix))] mod z;",
        "src/z.rs": 'struct T; #[path = "wire.rs"] mod child;',
        "src/wire.rs": "use super::T; impl T { fn read(&self) {} }",
    }
    raws = [parse_source(src.encode(), path) for path, src in files.items()]
    proj = project_id("paths")
    assert not resolution.path_module_aliases(raws[0], proj)  # never alias a module back to itself
    assert not list(resolution.callable_locations(raws, proj))
    assert not [n for n in resolution.resolve(raws, proj) if getattr(n, "label", None) == "Method"]


def _shared_methods(files):
    raws = [parse_source(src.encode(), path) for path, src in files.items()]
    proj = project_id("paths")
    items = list(resolution.resolve(raws, proj))
    locs = {l.name: l.id for l in resolution.callable_locations(raws, proj)}
    assert set(locs.values()) == {n.key["id"] for n in items if getattr(n, "label", None) in ("Method", "Function")
                                  and n.key["id"].startswith(proj + "/")}
    edges = {(e.from_key["id"], e.rel_type, e.to_key["id"]) for e in items
             if getattr(e, "rel_type", None) in ("CALLS", "DEPENDS_ON")}
    return locs, edges


@pytest.mark.parametrize("other", ["t", "u"])
@pytest.mark.parametrize("binding", ["use super::T;", "use super::*;"])
def test_shared_child_agreement_for_calls_and_dependencies(other, binding):
    locs, edges = _shared_methods({
        "src/lib.rs": """
            mod unrelated { pub struct T; } mod t { pub struct T; } mod u { pub struct T; }
            use crate::t::T; #[cfg(unix)] mod wire; #[cfg(not(unix))] mod z;
        """,
        "src/z.rs": f'use crate::{other}::T; #[path = "wire.rs"] mod child;',
        "src/wire.rs": binding + " impl T { pub fn read(&self) {} } pub fn check(t: &T) { t.read(); }",
    })
    if other == "u":
        assert "read" not in locs and not any(frm == locs["check"] for frm, _, _ in edges)
    else:
        assert (locs["check"], "CALLS", locs["read"]) in edges
        assert (locs["check"], "DEPENDS_ON", locs["read"].split(".method.")[0]) in edges


@pytest.mark.parametrize("other", ["u8", "u16"])
def test_shared_type_aliases_compare_specializations(other):
    locs, edges = _shared_methods({
        "src/lib.rs": "mod common { pub struct Real<P>(P); } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/a.rs": 'type T = crate::common::Real<u8>; #[path = "wire.rs"] mod child;',
        "src/z.rs": f'type T = crate::common::Real<{other}>; #[path = "wire.rs"] mod child;',
        "src/wire.rs": "use super::T; impl T { pub fn read(&self) {} } pub fn check(t: &T) { t.read(); }",
    })
    if other == "u16":
        assert "read" not in locs and not any(frm == locs["check"] for frm, _, _ in edges)
    else:
        assert "/module/common.struct.real" in locs["read"] and "#impl=" in locs["read"]
        assert (locs["check"], "CALLS", locs["read"]) in edges
        for name in ("read", "check"):
            assert {to.split("/module/")[-1] for frm, rel, to in edges
                    if frm == locs[name] and rel == "DEPENDS_ON" and ".type." in to} == {"a.type.t", "z.type.t"}


@pytest.mark.parametrize("export", ["pub use crate::source::Real as T;", "pub use crate::missing::T;", ""])
def test_loader_local_reexport_shadows_root(export):
    load = '#[path = "shared.rs"] mod m; use m::T; #[path = "wire.rs"] mod child;'
    locs, edges = _shared_methods({
        "src/lib.rs": """
            mod m { pub struct T; } mod source { pub struct Real; }
            #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;
            fn check(t: &source::Real) { t.read(); }
        """,
        "src/a.rs": load, "src/z.rs": load, "src/shared.rs": export,
        "src/wire.rs": "impl super::T { pub fn read(&self) {} }",
    })
    if "Real" in export:
        assert "/module/source.struct.real.method." in locs["read"]
        assert (locs["check"], "CALLS", locs["read"]) in edges
    else:
        assert "read" not in locs


def test_local_alias_of_shared_specialization_tracks_both_loaders():
    load = 'type T = crate::common::Real<u8>; #[path = "wire.rs"] mod child;'
    locs, edges = _shared_methods({
        "src/lib.rs": "mod common { pub struct Real<P>(P); } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/a.rs": load, "src/z.rs": load,
        "src/wire.rs": "type Alias = super::T; impl Alias { pub fn read(&self) {} }",
    })
    assert "/module/common.struct.real" in locs["read"] and "#impl=" in locs["read"]
    assert {to.split("/module/")[-1] for frm, rel, to in edges if frm == locs["read"] and rel == "DEPENDS_ON"} == {
        "wire.type.alias", "a.type.t", "z.type.t",
    }


@pytest.mark.parametrize("binding", [
    'type T = (crate::m::T,);',
    'type T<X> = X;',
    '#[path = "one.rs"] mod m; #[path = "two.rs"] mod m; use m::T;',
    'pub use crate::a::T;',
])
def test_shared_loaders_abstain_on_uncertain_types(binding):
    load = binding + '#[path = "wire.rs"] mod child;'
    locs, _ = _shared_methods({
        "src/lib.rs": "mod m { pub struct T; } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/a.rs": load, "src/z.rs": load, "src/one.rs": "pub struct T;", "src/two.rs": "pub struct T;",
        "src/wire.rs": "impl super::T { pub fn read(&self) {} }",
    })
    assert not locs
