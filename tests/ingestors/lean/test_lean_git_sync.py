"""Lean ingestion end to end, against the real `graph` fixture: the plugin owns `.lean` files, the fast pass
writes the declarations and name-bound uses, and -- where a Lean toolchain is installed -- the deep pass builds
the Lake project in place and replaces them with Lean's own uses."""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from auryn.ingestors.lean import deep as lean_deep

_LIB = (
    "namespace Demo\n"
    "def double (n : Nat) : Nat := n + n\n"
    "theorem double_zero : double 0 = 0 := rfl\n"
    "structure Box where\n  val : Nat\n  deriving Repr\n"
    "class Sized (α : Type) where\n  size : α → Nat\n"
    "def Box.twice (b : Box) : Box := ⟨double b.val⟩\n"
    "end Demo\n"
)
_USE = (
    "import Demo.Lib\n"
    "open Demo\n"
    "theorem twice_zero : (Box.twice ⟨0⟩).val = 0 := by\n"
    "  simp [Box.twice, double_zero]\n"
    "instance : Inhabited Box := ⟨⟨0⟩⟩\n"
)


def _project(root, toolchain: str | None = None):
    (root / "Demo").mkdir(parents=True)
    (root / "Demo" / "Lib.lean").write_text(_LIB)
    (root / "Demo" / "Use.lean").write_text(_USE)
    (root / "Demo.lean").write_text("import Demo.Lib\nimport Demo.Use\n")
    (root / "lakefile.toml").write_text('name = "demo"\ndefaultTargets = ["Demo"]\n\n[[lean_lib]]\nname = "Demo"\n')
    if toolchain:
        (root / "lean-toolchain").write_text(toolchain + "\n")


def _q(graph, cypher):
    return graph.query(cypher).result_set


def test_fast_pass_owns_lean_files(graph, tmp_path):
    _project(tmp_path)
    report = ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="demo", deep="off")
    ingested = {r.language: r for r in report.languages if r.result is not None}
    assert ingested["lean"].files_detected == 3
    decls = dict(_q(graph, "MATCH (d) WHERE d:Theorem OR d:Function OR d:Struct RETURN d.qualified_name, labels(d)[0]"))
    assert decls == {"Demo.double": "Function", "Demo.double_zero": "Theorem", "Demo.Box": "Struct",
                     "Demo.Box.twice": "Function", "twice_zero": "Theorem"}
    assert _q(graph, "MATCH (c:Class) RETURN c.qualified_name") == [["Demo.Sized"]]
    calls = set(map(tuple, _q(graph, "MATCH (a)-[r:CALLS]->(b) RETURN a.qualified_name, b.qualified_name, r.resolution")))
    assert ("twice_zero", "Demo.double_zero", "name") in calls and ("twice_zero", "Demo.Box.twice", "name") in calls
    assert _q(graph, "MATCH (p:Project {id: 'lean://demo'}) RETURN p.depth") == [["fast"]]
    assert _q(graph, "MATCH (:Module {name: 'Demo.Use'})-[:IMPORTS]->(m:Module) RETURN m.name") == [["Demo.Lib"]]
    # every name prefix is a Namespace, chained from the Project, holding the declarations directly in it
    assert _q(graph, "MATCH (:Project)-[:HAS_NAMESPACE]->(n:Namespace)-[:HAS_SUBNAMESPACE]->(m:Namespace) "
                     "RETURN n.qualified_name, m.qualified_name, m.name") == [["Demo", "Demo.Box", "Box"]]
    assert sorted(r[0] for r in _q(graph, "MATCH (:Namespace {qualified_name: 'Demo'})-[:HAS_FUNCTION|HAS_THEOREM|"
                                          "HAS_TYPE]->(d) RETURN d.name")) == ["Box", "Sized", "double", "double_zero"]
    assert _q(graph, "MATCH (:Namespace {qualified_name: 'Demo.Box'})-[:HAS_FUNCTION]->(d) RETURN d.name") == [["twice"]]
    assert _q(graph, "MATCH (f:File)-[:DEFINES]->(:Namespace {qualified_name: 'Demo.Box'}) RETURN f.path") == [
        ["Demo/Lib.lean"]]


def _lake() -> str | None:
    """A `lake` to opt the deep tests in with: AURYN_LEAN_LAKE, else one installed by elan (the tests opt
    in explicitly; the ingestor itself never auto-discovers it)."""
    for cand in (os.environ.get("AURYN_LEAN_LAKE"), shutil.which("lake"),
                 str(lean_deep.Path.home() / ".elan" / "bin" / "lake")):
        if cand and lean_deep.Path(cand).is_file():
            return cand
    return None


def _toolchain() -> str | None:
    lake = _lake()
    if lake is None:
        return None
    try:
        lean = str(lean_deep.Path(lake).with_name("lean"))  # the sibling binary, not a substring
        out = subprocess.run([lean, "--version"], capture_output=True,
                             text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"version (\d+\.\d+\.\d+\S*?)[,\s]", out)
    return f"leanprover/lean4:v{m.group(1)}" if m else None


@pytest.fixture
def lean_opt_in(monkeypatch):
    monkeypatch.setenv("AURYN_LEAN_LAKE", _lake())


@pytest.mark.skipif(_toolchain() is None, reason="no Lean toolchain (elan/lake) installed")
def test_deep_pass_builds_in_place_and_takes_leans_uses(graph, tmp_path, lean_opt_in):
    _project(tmp_path, _toolchain())
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="demo", deep="inline")
    assert (tmp_path / ".lake" / "build" / "lib" / "lean" / "Demo" / "Use.olean").is_file()  # built in place
    assert _q(graph, "MATCH (p:Project {id: 'lean://demo'}) RETURN p.depth") == [["deep"]]
    calls = {(a, b): (res, lines) for a, b, res, lines in _q(
        graph, "MATCH (a)-[r:CALLS]->(b) RETURN a.qualified_name, b.qualified_name, r.resolution, r.lines")}
    assert calls[("twice_zero", "Demo.Box.twice")] == ("resolved", [3, 4])
    assert calls[("Demo.Box.twice", "Demo.double")] == ("resolved", [9])
    # `simp [.., double_zero]` names the lemma but never needed it: the fast pass's edge, Lean's proof term
    # has none -- the deep pass drops it
    assert ("twice_zero", "Demo.double_zero") not in calls
    # the anonymous instance only Lean names
    inst = dict(_q(graph, "MATCH (f:Function {kind: 'instance'}) RETURN f.qualified_name, f.line_start"))
    assert inst == {"instInhabitedBox": 5, "Demo.instReprBox": 6}  # anonymous; derived (its `deriving` line)
    # the derived instance's method is the instance's, not a node of its own; the class is a Class
    assert not _q(graph, "MATCH (f:Function) WHERE f.qualified_name STARTS WITH 'Demo.instReprBox.' RETURN f")
    assert _q(graph, "MATCH (c:Class) RETURN c.qualified_name") == [["Demo.Sized"]]


def test_reingest_is_a_no_op_and_an_edit_is_a_precise_delta(graph, tmp_path):
    _project(tmp_path)
    w = GraphWriter(graph)
    ingest.ingest_directory(w, str(tmp_path), project_name="demo", deep="off")
    again = ingest.ingest_directory(w, str(tmp_path), project_name="demo", deep="off")
    lean = next(r for r in again.languages if r.language == "lean").result
    assert (lean.nodes_added, lean.nodes_removed, lean.edges_added, lean.edges_removed) == (0, 0, 0, 0)

    # drop the lemma: its node, and the theorem's edge to it, go; nothing else changes
    (tmp_path / "Demo" / "Lib.lean").write_text(_LIB.replace("theorem double_zero : double 0 = 0 := rfl\n", ""))
    delta = next(r for r in ingest.ingest_directory(w, str(tmp_path), project_name="demo", deep="off").languages
                 if r.language == "lean").result
    assert delta.nodes_removed == 1 and delta.nodes_added == 0
    assert not _q(graph, "MATCH (t:Theorem {qualified_name: 'Demo.double_zero'}) RETURN t")
    assert not _q(graph, "MATCH (:Theorem {qualified_name: 'twice_zero'})-[:CALLS]->(b {name: 'double_zero'}) RETURN b")


def _git(root, *args) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(_toolchain() is None, reason="no Lean toolchain (elan/lake) installed")
def test_deep_pass_of_a_git_source_keeps_its_build_between_commits(graph, tmp_path, lean_opt_in):
    """A git source (a URL) builds in a checkout kept under the cache root, so the next commit's deep pass
    rebuilds only what changed -- not the whole project from a cold temp copy -- and the repo stays unbuilt."""
    repo, cache = tmp_path / "repo", tmp_path / "cache"
    _project(repo, _toolchain())
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c1")
    writer = GraphWriter(graph)
    ingest.ingest_repository(writer, str(repo), ref="HEAD", project_name="demo", cache_root=cache, deep="inline",
                             auto_install=False)
    builds = list((cache / "lean-builds").iterdir())
    tree = next(b for b in builds if b.is_dir())
    lib, use = (tree / ".lake" / "build" / "lib" / "lean" / "Demo" / f"{m}.olean" for m in ("Lib", "Use"))
    assert lib.is_file() and use.is_file() and not (repo / ".lake").exists()
    lib_built, use_built = lib.stat().st_mtime_ns, use.stat().st_mtime_ns

    (repo / "Demo" / "Use.lean").write_text(_USE + "theorem extra : True := trivial\n")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "c2")
    ingest.ingest_repository(writer, str(repo), ref="HEAD", project_name="demo", cache_root=cache, deep="inline",
                             auto_install=False)
    assert lib.stat().st_mtime_ns == lib_built  # untouched module: not rebuilt
    assert use.stat().st_mtime_ns > use_built  # the edited one: rebuilt in the same tree
    assert _q(graph, "MATCH (p:Project {id: 'lean://demo'}) RETURN p.depth") == [["deep"]]
    assert _q(graph, "MATCH (t:Theorem {qualified_name: 'extra'}) RETURN t.module") == [["Demo.Use"]]


@pytest.mark.skipif(os.name != "posix", reason="a fake `lake` shell script on PATH needs POSIX")
def test_deep_pass_is_opt_in(graph, tmp_path, monkeypatch):
    """`lake build` runs the project's code, so without AURYN_LEAN_LAKE the deep pass never runs a `lake`
    found on PATH -- the fast pass stands and the reason is recorded."""
    fake = tmp_path / "bin" / "lake"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\ntouch \"$PWD/LAKE_RAN\"\n")
    fake.chmod(0o755)
    monkeypatch.delenv("AURYN_LEAN_LAKE", raising=False)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    proj = tmp_path / "proj"
    _project(proj)
    ingest.ingest_directory(GraphWriter(graph), str(proj), project_name="demo", deep="inline")
    assert not (proj / "LAKE_RAN").exists()
    assert _q(graph, "MATCH (p:Project {id: 'lean://demo'}) RETURN p.depth") == [["fast"]]
    (why,), = _q(graph, "MATCH (p:Project {id: 'lean://demo'}) RETURN p.deep_unavailable")
    assert "AURYN_LEAN_LAKE" in why


@pytest.mark.skipif(os.name != "posix", reason="elan's symlinked launcher and the executable bit are POSIX")
def test_opt_in_runs_the_given_path_not_its_realpath(tmp_path, monkeypatch):
    """elan's `~/.elan/bin/lake` is a symlink to a proxy that dispatches on argv[0]: the deep pass must run the
    path as given. A non-executable opt-in is unavailable, never an exception out of the ingest."""
    proxy = tmp_path / "elan"
    proxy.write_text("#!/bin/sh\n")
    proxy.chmod(0o755)
    link = tmp_path / "lake"
    link.symlink_to(proxy)
    monkeypatch.setenv("AURYN_LEAN_LAKE", str(link))
    assert lean_deep.find_lake() == str(link)
    plain = tmp_path / "not-exec"
    plain.write_text("x")
    monkeypatch.setenv("AURYN_LEAN_LAKE", str(plain))
    with pytest.raises(lean_deep.LeanUnavailable):
        lean_deep.find_lake()


def test_resync_base_keeps_each_lake_roots_own_imports(graph, tmp_path):
    """Two Lake projects each have a module `Main` (one shared Module node); only Core/Main imports Dep.
    The resync base must read each FILE's own imports, keyed by (root, module) -- not the shared node's."""
    from auryn.ingestors.lean.incremental import read_lean_index

    (tmp_path / "Core").mkdir()
    (tmp_path / "Core" / "lakefile.lean").write_text("import Lake\nopen Lake DSL\n\npackage core\n\nlean_lib Main\n")
    (tmp_path / "Core" / "Main.lean").write_text("import Dep\n\ndef goCore : Nat := Dep.later\n")
    (tmp_path / "Core" / "Dep.lean").write_text("def Dep.later : Nat := 1\n")
    (tmp_path / "Main.lean").write_text("def goTop : Nat := 0\n")
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="two", deep="off")
    idx = read_lean_index(GraphWriter(graph), "lean://two", set(), set(), roots=["Core"])
    assert idx.imports[("Core", "Main")] == {"Dep"}
    assert idx.imports[("", "Main")] == set()


def test_a_file_importing_nothing_never_inherits_another_roots_imports(graph, tmp_path):
    """The root `Main` imports nothing; `Zed/Main` (written after it, so it last wrote the shared Module node)
    imports Dep. The root file's entry must stay empty -- `[]` is stored, not "missing"."""
    from auryn.ingestors.lean.incremental import read_lean_index

    (tmp_path / "Zed").mkdir()
    (tmp_path / "Zed" / "lakefile.lean").write_text("import Lake\nopen Lake DSL\n\npackage zed\n\nlean_lib Main\n")
    (tmp_path / "Zed" / "Main.lean").write_text("import Dep\n\ndef goZed : Nat := Dep.later\n")
    (tmp_path / "Zed" / "Dep.lean").write_text("def Dep.later : Nat := 1\n")
    (tmp_path / "Main.lean").write_text("def goTop : Nat := 0\n")
    ingest.ingest_directory(GraphWriter(graph), str(tmp_path), project_name="nz", deep="off")
    idx = read_lean_index(GraphWriter(graph), "lean://nz", set(), set(), roots=["Zed"])
    assert idx.imports[("Zed", "Main")] == {"Dep"}
    assert idx.imports[("", "Main")] == set()
