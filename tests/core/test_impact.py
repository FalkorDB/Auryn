"""Diff/PR-aware impact: the unified-diff parser (pure) + impact_of_diff over a seeded
two-service graph, plus a real git round-trip. Embedded-FalkorDB tests skip without the extra."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auryn.cli import cli
from auryn.core import graph_client
from auryn.core import impact as impact_mod
from auryn.core.impact import git_diff, git_toplevel, impact_of_diff, parse_unified_diff, symbols_in_ranges


# -- parse_unified_diff (pure) ---------------------------------------------------------------


def test_parse_modified_file_hunk():
    diff = "diff --git a/orders/db.py b/orders/db.py\n--- a/orders/db.py\n+++ b/orders/db.py\n@@ -10,3 +10,2 @@\n-old\n+new\n"
    changed, deleted = parse_unified_diff(diff)
    assert changed == {"orders/db.py": [(10, 11)]}  # +10,2 -> lines 10..11
    assert deleted == []


def test_parse_count_omitted_is_single_line():
    changed, _ = parse_unified_diff("--- a/x.py\n+++ b/x.py\n@@ -5 +7 @@\n-a\n+b\n")
    assert changed == {"x.py": [(7, 7)]}


def test_parse_new_file():
    diff = "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,4 @@\n+a\n+b\n"
    changed, deleted = parse_unified_diff(diff)
    assert changed == {"new.py": [(1, 4)]} and deleted == []


def test_parse_deleted_file_is_full_span():
    diff = "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n@@ -1,5 +0,0 @@\n-x\n"
    changed, deleted = parse_unified_diff(diff)
    assert deleted == ["gone.py"]
    assert changed["gone.py"] == [(0, 10**9)]  # whole file -> every symbol counts as changed


def test_parse_multiple_hunks_and_files():
    diff = (
        "--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n-x\n+y\n@@ -20,0 +21,3 @@\n+n\n"
        "--- a/b.py\n+++ b/b.py\n@@ -5,2 +5,0 @@\n-z\n"
    )
    changed, _ = parse_unified_diff(diff)
    assert changed["a.py"] == [(1, 1), (21, 23)]
    assert changed["b.py"] == [(5, 5)]  # +5,0 deletion -> anchored at 5


def test_git_diff_never_runs_a_ref_as_an_option(tmp_path, monkeypatch):
    """`base` / `head` arrive from the caller; one that starts with `-` must fail as a bad
    revision, not run as a git option (`--output=<file>` would write that file). It is refused
    before git is started, and without `--end-of-options`, which git only has from 2.24 -- on an
    older git that flag failed every diff. A real ref still diffs."""
    r = tmp_path / "repo"
    r.mkdir()
    def git(*a): subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (r / "m.py").write_text("def f():\n    return 1\n")
    git("add", "."); git("commit", "-m", "init")
    diffs, real_run = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (diffs.append(cmd) if "diff" in cmd else None) or real_run(cmd, **kw))
    victim = tmp_path / "victim.txt"
    for kwargs in ({"base": f"--output={victim}"}, {"base": "HEAD", "head": f"--output={victim}"}):
        with pytest.raises(subprocess.CalledProcessError):
            git_diff(str(r), **kwargs)
    assert not victim.exists() and diffs == []

    (r / "m.py").write_text("def f():\n    return 2\n")
    assert "+    return 2" in git_diff(str(r), base="HEAD")
    assert git_diff(str(r), base="HEAD", head="HEAD") == ""
    assert len(diffs) == 2 and not any("--end-of-options" in cmd for cmd in diffs)


def test_git_diff_roundtrip(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    def git(*a): subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (r / "m.py").write_text("def f():\n    return 1\n")
    git("add", "."); git("commit", "-m", "init")
    (r / "m.py").write_text("def f():\n    return 2\n")  # change line 2
    changed, _ = parse_unified_diff(git_diff(str(r)))  # working tree vs HEAD
    assert "m.py" in changed and any(lo <= 2 <= hi for lo, hi in changed["m.py"])


def test_impact_cli_on_a_clean_tree(tmp_path):
    """`auryn impact` resolves --path and diffs it before it needs a graph, so a tree with no
    changes exits 0 with a plain message (the command used to die on an unimported `Path`)."""
    r = tmp_path / "repo"
    r.mkdir()
    def git(*a): subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (r / "m.py").write_text("def f():\n    return 1\n")
    git("add", "."); git("commit", "-m", "init")
    res = CliRunner().invoke(cli, ["impact", "--path", str(r)])
    assert res.exit_code == 0, res.output
    assert "No changes in the given range." in res.output


def _repo_with_a_change(root):
    """A git repo at `root`: one committed file, then an uncommitted edit to it."""
    root.mkdir(parents=True)
    def git(*a): subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (root / "m.py").write_text("def f():\n    return 1\n")
    git("add", "."); git("commit", "-m", "init")
    (root / "m.py").write_text("def f():\n    return 2\n")
    return root


def _stub_the_graph(monkeypatch, indexed):
    """No FalkorDB: the server "holds" the graphs named in `indexed`. Returns what gets selected
    and the changed paths handed to the analysis."""
    selected, analysed = [], []

    class _Client:
        def list_graphs(self):
            return list(indexed)

        def select_graph(self, name):
            selected.append(name)
            return object()

    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *conn: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: _Client())
    monkeypatch.setattr("auryn.core.impact.impact_of_diff",
                        lambda graph, changed, max_depth: analysed.append(sorted(changed)) or {"impact": {}})
    return selected, analysed


@pytest.mark.parametrize("given_by, registered_as", [
    ("--path", None), ("--path", "shared"), ("CLAUDE_PROJECT_DIR", None),
    ("a subfolder of it", "shared"), ("a subfolder of it", None),
])
def test_impact_cli_resolves_the_graph_of_the_repo_it_diffs(tmp_path, monkeypatch, given_by, registered_as):
    """The graph is the one `sync` writes for the repo being diffed -- its registered name, else
    the default for that directory -- wherever the command runs, a subfolder of the repo
    included. It used to be the current folder's, so with `--path` the CI gate crashed on a
    missing graph or, worse, silently checked a different one."""
    from auryn.core.app_config import RepoRegistration, register_repo
    from auryn.core.project import default_graph_name

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    r = _repo_with_a_change(tmp_path / "repo")
    if registered_as:
        register_repo(RepoRegistration(local_dir=str(r.resolve()), graph_name=registered_as))
    expected = registered_as or default_graph_name(r.resolve())
    selected, _ = _stub_the_graph(monkeypatch, indexed=[expected])

    for folder in (tmp_path / "elsewhere", r / "sub"):
        folder.mkdir()
    monkeypatch.chdir(r / "sub" if given_by == "a subfolder of it" else tmp_path / "elsewhere")
    if given_by == "CLAUDE_PROJECT_DIR":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(r))
    res = CliRunner().invoke(cli, ["impact", "--json"] + (["--path", str(r)] if given_by == "--path" else []))

    assert res.exit_code == 0, res.output
    assert selected == [expected]


@pytest.mark.parametrize("registered_above", ["a plain folder", "an outer repository"])
def test_impact_cli_never_leaves_the_git_repo_of_its_target(tmp_path, monkeypatch, registered_above):
    """The search for the indexed folder stops at the top of the target's own repository: a plain
    folder registered above it, or an outer repository around a nested one, is never the one
    diffed and checked -- the target's own repo is."""
    from auryn.core.app_config import RepoRegistration, register_repo
    from auryn.core.project import default_graph_name

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    outer = tmp_path / "outer"
    if registered_above == "an outer repository":
        _repo_with_a_change(outer)
        subprocess.run(["git", "-C", str(outer), "checkout", "--", "m.py"], check=True)  # outer: clean
    inner = _repo_with_a_change(outer / "inner")
    register_repo(RepoRegistration(local_dir=str(outer.resolve()), graph_name="outer-graph"))
    expected = default_graph_name(inner.resolve())
    selected, analysed = _stub_the_graph(monkeypatch, indexed=["outer-graph", expected])

    res = CliRunner().invoke(cli, ["impact", "--json", "--path", str(inner)])

    assert res.exit_code == 0, res.output
    assert (selected, analysed) == ([expected], [["m.py"]])


def test_impact_cli_passes_over_a_folder_registered_only_for_its_hooks(tmp_path, monkeypatch):
    """`auryn hooks enable/disable --repo` registers a folder without indexing it. The search
    wants a folder with a graph, so such a subfolder doesn't narrow the diff: a change elsewhere
    in the repo is still checked, not a "No changes" pass for `--fail-on`."""
    from auryn.core.app_config import set_hook_disabled
    from auryn.core.project import default_graph_name

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    r = _repo_with_a_change(tmp_path / "repo")
    (r / "sub").mkdir()
    set_hook_disabled("some-hook", True, local_dir=str((r / "sub").resolve()))
    expected = default_graph_name(r.resolve())
    selected, analysed = _stub_the_graph(monkeypatch, indexed=[expected])

    res = CliRunner().invoke(cli, ["impact", "--json", "--path", str(r / "sub")])

    assert res.exit_code == 0, res.output
    assert (selected, analysed) == ([expected], [["m.py"]])


def test_impact_cli_says_when_the_repo_is_not_indexed(tmp_path, monkeypatch):
    """A repo with changes but no graph: one line saying so, not the server's "empty key" error
    in a traceback."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    r = _repo_with_a_change(tmp_path / "repo")
    _stub_the_graph(monkeypatch, indexed=[])

    res = CliRunner().invoke(cli, ["impact", "--path", str(r)])

    assert res.exit_code == 1
    assert "isn't indexed" in res.output and "Traceback" not in res.output


def test_impact_cli_git_errors_are_one_clean_line(tmp_path, monkeypatch):
    """Not a traceback, and not git's whole usage text: git's own first line and a non-zero exit --
    outside a git repo, and for a revision git doesn't know."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    plain = tmp_path / "plain"
    plain.mkdir()
    r = _repo_with_a_change(tmp_path / "repo")

    for args, said in ((["--path", str(plain)], "not a git repository"), (["--path", str(r), "--base", "no-such-ref"], "no-such-ref")):
        res = CliRunner().invoke(cli, ["impact", *args])
        assert res.exit_code == 1
        message = res.output.strip()
        assert message.startswith("Error: couldn't compute git diff") and said in message
        assert len(message.splitlines()) == 1 and "Traceback" not in message


def test_git_toplevel_keeps_a_folder_name_that_ends_in_a_space(tmp_path):
    r = _repo_with_a_change(tmp_path / "repo ")
    assert Path(git_toplevel(str(r))) == r.resolve()


def test_impact_speaks_the_paths_of_a_graph_indexed_from_a_subfolder(tmp_path, monkeypatch):
    """A graph indexed from a subfolder of a repository stores `a.py`, not `service/a.py`. The
    command diffs relative to the indexed folder, or no changed symbol is ever found and the gate
    passes. `git_diff` itself keeps repository paths unless asked: its other callers (the MCP
    tool, the edit hook) may sit in a subfolder of a repo that was indexed from its top."""
    from auryn.core.app_config import RepoRegistration, register_repo

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    r = _repo_with_a_change(tmp_path / "repo")
    (r / "service").mkdir()
    (r / "service" / "a.py").write_text("def g():\n    return 1\n")
    subprocess.run(["git", "-C", str(r), "add", "."], check=True)

    assert sorted(parse_unified_diff(git_diff(str(r / "service"), relative=True))[0]) == ["a.py"]
    assert sorted(parse_unified_diff(git_diff(str(r / "service")))[0]) == ["m.py", "service/a.py"]

    register_repo(RepoRegistration(local_dir=str((r / "service").resolve()), graph_name="svc"))
    selected, analysed = _stub_the_graph(monkeypatch, indexed=["svc"])
    res = CliRunner().invoke(cli, ["impact", "--json", "--path", str(r / "service")])

    assert res.exit_code == 0, res.output
    assert (selected, analysed) == (["svc"], [["a.py"]])


# -- impact_of_diff (integration) ------------------------------------------------------------

pytest.importorskip("redislite.falkordb_client", reason="falkordblite (embedded extra) not installed")

from auryn.core.graph_client import FalkorDBConfig, connect_client


@pytest.fixture
def graph(tmp_path):
    cfg = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "imp.db"), graph_name="svc")
    g = connect_client(cfg).select_graph(cfg.graph_name)
    g.query(
        "CREATE "
        "(gc:Function:Entity {id:'orders://orders/db.get_connection', name:'get_connection', file_path:'orders/db.py', line_start:10, line_end:14}),"
        "(place:Function:Entity {id:'orders://orders/svc.place_order', name:'place_order', file_path:'orders/svc.py', line_start:20, line_end:40}),"
        "(cancel:Function:Entity {id:'orders://orders/svc.cancel_order', name:'cancel_order', file_path:'orders/svc.py', line_start:42, line_end:55}),"
        "(report:Function:Entity {id:'orders://orders/report.nightly_totals', name:'nightly_totals', file_path:'orders/report.py', line_start:5, line_end:30}),"
        "(ep:APIEndpoint:Entity {id:'orders://orders/ep.post_orders', name:'POST /orders'}),"
        "(test:Function:Entity {id:'orders://orders/tests.test_place_order', name:'test_place_order', file_path:'orders/tests/test_svc.py', line_start:8, line_end:20}),"
        "(charge:Function:Entity {id:'billing://billing/svc.charge', name:'charge', file_path:'billing/svc.py', line_start:12, line_end:30}) "
        "CREATE (place)-[:CALLS]->(gc), (cancel)-[:CALLS]->(gc), (report)-[:CALLS]->(gc),"
        "(place)-[:EXPOSES_ENDPOINT]->(ep), (test)-[:CALLS]->(place), (charge)-[:CALLS]->(place)"
    )
    return g


def test_impact_of_diff_full_report(graph):
    report = impact_of_diff(graph, {"orders/db.py": [(10, 12)]})
    assert [s["name"] for s in report["changed_symbols"]] == ["get_connection"]
    imp = report["impact"]
    assert set(imp["direct_callers"]) == {"place_order", "cancel_order", "nightly_totals"}
    assert set(imp["transitive"]) == {"charge", "test_place_order"}
    assert imp["api_endpoints_reached"] == ["POST /orders"]
    assert imp["tests_covering"] == ["test_place_order"]
    assert imp["cross_service_consumers"] == ["billing://billing"]
    assert imp["total_affected"] == 5
    assert any("cross-service" in f for f in report["flags"])
    # every affected item carries an id to pivot on
    assert all("id" in a for a in imp["affected"])


def test_impact_of_diff_maps_via_line_overlap_only(graph):
    # a change to lines 42-45 hits cancel_order (42-55), not get_connection (10-14)
    report = impact_of_diff(graph, {"orders/svc.py": [(42, 45)]})
    assert [s["name"] for s in report["changed_symbols"]] == ["cancel_order"]


def test_impact_of_diff_unmapped_file(graph):
    report = impact_of_diff(graph, {"README.md": [(1, 3)]})
    assert report["changed_symbols"] == []
    assert report["unmapped_files"] == ["README.md"]
    assert report["impact"]["total_affected"] == 0


def test_symbols_in_ranges_reports_mapped_paths(graph):
    syms, mapped = symbols_in_ranges(graph, {"orders/db.py": [(10, 12)], "config.yaml": [(1, 2)]})
    assert {s["name"] for s in syms} == {"get_connection"}
    assert mapped == {"orders/db.py"}  # config.yaml mapped nothing


def test_impact_of_diff_maps_a_php_method_through_its_class(tmp_path):
    """PHP methods carry no file link of their own: only their class is DEFINED_IN the File. A change
    inside a method maps to that method (not just its class), so its callers are reported."""
    cfg = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "php.db"), graph_name="php")
    g = connect_client(cfg).select_graph(cfg.graph_name)
    g.query(
        "CREATE "
        "(f:File:Entity {id:'php://app/file/src/Connection.php', path:'src/Connection.php'}),"
        "(c:Class:Entity {id:'php://app/class/App\\\\Connection', name:'Connection', line_start:5, line_end:60}),"
        "(run:Method:Entity {id:'php://app/method/App\\\\Connection::run', name:'run', line_start:10, line_end:20}),"
        "(log:Method:Entity {id:'php://app/method/App\\\\Connection::logQuery', name:'logQuery', line_start:30, line_end:40}),"
        "(g2:File:Entity {id:'php://app/file/src/Builder.php', path:'src/Builder.php'}),"
        "(b:Class:Entity {id:'php://app/class/App\\\\Builder', name:'Builder', line_start:3, line_end:50}),"
        "(get:Method:Entity {id:'php://app/method/App\\\\Builder::get', name:'get', line_start:8, line_end:15}) "
        "CREATE (c)-[:DEFINED_IN]->(f), (c)-[:HAS_METHOD]->(run), (c)-[:HAS_METHOD]->(log),"
        "(b)-[:DEFINED_IN]->(g2), (b)-[:HAS_METHOD]->(get), (get)-[:CALLS]->(run)"
    )
    syms, mapped = symbols_in_ranges(g, {"src/Connection.php": [(12, 14)]})
    assert {s["name"] for s in syms} == {"Connection", "run"}  # the class (c) and now the method (e)
    assert mapped == {"src/Connection.php"}
    report = impact_of_diff(g, {"src/Connection.php": [(12, 14)]})
    assert "get" in report["impact"]["direct_callers"]


@pytest.mark.parametrize("own_link", ["DEFINES", "DEFINED_IN", "file_path"])
def test_a_method_in_another_file_than_its_type_is_not_mapped_by_line_numbers(tmp_path, own_link):
    """A Go/Rust/C++ method can live in another file than its type, and carries its own file link (Go
    and Rust: `File-[:DEFINES]->Method`). A change in the type's file must not map it just because its
    line numbers overlap -- only a method with NO file link of its own inherits its type's file."""
    cfg = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "go.db"), graph_name="go")
    g = connect_client(cfg).select_graph(cfg.graph_name)
    link = {"DEFINES": ", (b)-[:DEFINES]->(m)", "DEFINED_IN": ", (m)-[:DEFINED_IN]->(b)",
            "file_path": ""}[own_link]  # file_path: the property below, no edge
    fp = ", file_path:'pkg/ops.go'" if own_link == "file_path" else ""
    g.query(
        "CREATE "
        "(a:File {id:'go://m/file/pkg/types.go', path:'pkg/types.go'}),"
        "(b:File {id:'go://m/file/pkg/ops.go', path:'pkg/ops.go'}),"
        "(t:Struct {id:'go://m/package/pkg.struct.Store', name:'Store', line_start:5, line_end:9}),"
        f"(m:Method {{id:'go://m/package/pkg.struct.Store.method.Put()', name:'Put', line_start:6, line_end:8{fp}}}) "
        f"CREATE (t)-[:DEFINED_IN]->(a), (a)-[:DEFINES]->(t), (t)-[:HAS_METHOD]->(m){link}"
    )
    syms, _ = symbols_in_ranges(g, {"pkg/types.go": [(6, 7)]})
    assert {s["name"] for s in syms} == {"Store"}
    syms, _ = symbols_in_ranges(g, {"pkg/ops.go": [(6, 7)]})
    assert {s["name"] for s in syms} == {"Put"}
def test_impact_of_diff_is_unchanged_when_the_changed_ids_are_chunked(graph, monkeypatch):
    # #975: the reverse-dependency reads run in id slices; per-slice DISTINCT/LIMIT and the
    # changed-id exclusion are applied in Python, so slicing must not change the report.
    diff = {"orders/db.py": [(10, 12)], "orders/svc.py": [(20, 55)]}
    whole = impact_of_diff(graph, diff)
    monkeypatch.setattr(graph_client, "_LIST_CHUNK", 1)
    sliced = impact_of_diff(graph, diff)
    assert sorted(a["id"] for a in sliced["impact"]["affected"]) == sorted(a["id"] for a in whole["impact"]["affected"])
    assert sliced["impact"]["direct_callers"] == whole["impact"]["direct_callers"]
    assert sliced["impact"]["api_endpoints_reached"] == whole["impact"]["api_endpoints_reached"]
    # the changed symbols never appear as their own dependents
    changed = {s["id"] for s in sliced["changed_symbols"]}
    assert len(changed) == 3 and not changed & {a["id"] for a in sliced["impact"]["affected"]}
    # truncation still trips when the cap is below the true blast radius
    assert impact_of_diff(graph, diff, limit=1)["truncated"] is True


def test_each_slice_cap_is_bounded_by_one_slice_not_the_whole_diff(graph, monkeypatch):
    # room for the changed symbols the exclusion drops is at most one slice's worth: a cap that grew
    # with the whole changed set would let every slice of a huge diff return a repo-sized result
    changed = [{"id": f"p/c{i}", "name": f"c{i}", "kind": "Function"} for i in range(10)]
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges", lambda g, ch: (changed, set(ch)))
    monkeypatch.setattr(graph_client, "_LIST_CHUNK", 2)
    caps = []
    real = graph_client.ro_rows_each
    monkeypatch.setattr("auryn.core.impact.ro_rows_each",
                        lambda r, q, ps: (caps.extend(p["lim"] for p in ps), real(r, q, ps))[1])
    impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=5)
    assert caps and set(caps) == {5 + 1 + 2}


def test_truncation_counts_distinct_dependent_ids(graph, monkeypatch):
    # Two nodes may share an id under different labels. The cap must count distinct ids, or same-id
    # rows (and the changed symbol calling itself) use it up and a real extra caller goes unreported.
    graph.query(
        "CREATE (c:Function:Entity {id: 'p/c', name: 'c'}), (c)-[:CALLS]->(c), "
        "(:Function:Entity {id: 'p/d', name: 'd'})-[:CALLS]->(c), "
        "(:Method:Entity {id: 'p/d', name: 'd2'})-[:CALLS]->(c), "
        "(:Module:Entity {id: 'p/d', name: 'd3'})-[:CALLS]->(c), "
        "(:Class:Entity {id: 'p/d', name: 'd4'})-[:CALLS]->(c), "
        "(:Function:Entity {id: 'p/e', name: 'e'})-[:CALLS]->(c)")
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    report = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=1)
    assert report["truncated"] is True                         # d and e both depend on c; the cap is 1
    assert len(report["impact"]["affected"]) == 1


def test_a_dependent_is_reported_with_its_own_name_and_kind(graph, monkeypatch):
    # A node that shares a dependent's id but doesn't depend on the change must not lend it its name/kind.
    graph.query(
        "CREATE (c:Function:Entity {id: 'p/c', name: 'c'}), "
        "(:Module:Entity {id: 'p/x', name: 'unrelated_module'}), "
        "(:Method:Entity {id: 'p/x', name: 'caller'})-[:CALLS]->(c)")
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    (dep,) = impact_of_diff(graph, {"p/x.py": [(1, 2)]})["impact"]["affected"]
    assert (dep["id"], dep["name"], dep["kind"]) == ("p/x", "caller", "Method")


def test_impact_of_diff_includes_measured_covers_edges(graph):
    """#1029: COVERS edges recorded by `auryn coverage ingest` are reported as measured test
    coverage per changed symbol, distinct from name-matched tests in the CALLS blast radius."""
    graph.query(
        "MATCH (gc:Entity {id: 'orders://orders/db.get_connection'}) "
        "CREATE (cov:Function:Entity {id: 'orders://orders/checks.verify_db_pool', "
        "name: 'verify_db_pool', is_test: true, test_ids: ['orders/tests/test_db.py::verify_db_pool']}), "
        "(cov)-[:COVERS]->(gc)"
    )
    report = impact_of_diff(graph, {"orders/db.py": [(10, 12)]})
    imp = report["impact"]
    assert imp["tests_covering_measured"] == ["orders/tests/test_db.py::verify_db_pool"]
    assert imp["tests_covering_by_symbol"] == {
        "orders://orders/db.get_connection": ["orders/tests/test_db.py::verify_db_pool"],
    }
    assert imp["tests_covering"] == ["test_place_order"]


def test_impact_of_diff_measured_covers_clears_no_coverage_flag(graph):
    """A changed symbol with measured COVERS edges is covered even when no caller looks like a test."""
    graph.query(
        "MATCH (c:Entity {id: 'orders://orders/svc.cancel_order'}) "
        "CREATE (caller:Function:Entity {id: 'orders://orders/api.handle_cancel', name: 'handle_cancel'}), "
        "(caller)-[:CALLS]->(c), "
        "(cov:Function:Entity {id: 'orders://orders/specs.cancel_spec', name: 'cancel_spec'}), "
        "(cov)-[:COVERS]->(c)"
    )
    report = impact_of_diff(graph, {"orders/svc.py": [(42, 45)]})
    imp = report["impact"]
    assert imp["tests_covering"] == []
    assert imp["tests_covering_measured"] == ["cancel_spec"]
    assert imp["tests_covering_by_symbol"] == {"orders://orders/svc.cancel_order": ["cancel_spec"]}
    assert not any("no test coverage" in f for f in report["flags"])


def test_render_impact_distinguishes_measured_coverage_from_name_matches(capsys):
    """`_render_impact` labels measured COVERS tests separately from name-matched tests."""
    from auryn.cli import _render_impact

    _render_impact({
        "changed_symbols": [{"id": "p/a", "name": "alpha", "kind": "Function"}],
        "unmapped_files": [],
        "impact": {
            "total_affected": 1,
            "direct_callers": ["caller_a"],
            "transitive": [],
            "api_endpoints_reached": [],
            "tests_covering": ["test_alpha_name"],
            "tests_covering_measured": ["tests/test_a.py::test_alpha_cov"],
            "tests_covering_by_symbol": {"p/a": ["tests/test_a.py::test_alpha_cov"]},
            "cross_service_consumers": [],
            "affected": [],
        },
        "flags": [],
        "truncated": False,
    })
    out = capsys.readouterr().out
    assert "tests (measured):" in out
    assert "tests/test_a.py::test_alpha_cov" in out
    assert "tests (name):" in out
    assert "test_alpha_name" in out


def test_measured_coverage_is_one_row_per_changed_symbol_not_per_test(graph, monkeypatch):
    """A function every test runs has as many COVERS edges as the suite has tests; the server caps a
    result at RESULTSET_SIZE records, so the read must aggregate per changed symbol (#1029 review)."""
    graph.query(
        "MATCH (gc:Entity {id: 'orders://orders/db.get_connection'}) "
        "UNWIND range(1, 30) AS i "
        "CREATE (t:Function:Entity {id: 'orders://t' + toString(i), name: 'test_' + toString(i), "
        "is_test: true, test_ids: ['tests/test_x.py::test_' + toString(i)]})-[:COVERS]->(gc)"
    )
    seen: list[int] = []
    real = impact_mod.ro_rows_chunked

    def spy(reader, cypher, params, chunk):
        rows = real(reader, cypher, params, chunk)
        if "COVERS" in cypher:
            seen.append(len(rows))
        return rows

    monkeypatch.setattr(impact_mod, "ro_rows_chunked", spy)
    imp = impact_of_diff(graph, {"orders/db.py": [(10, 12)]})["impact"]
    assert seen == [1]
    assert len(imp["tests_covering_measured"]) == 30


def test_same_named_changed_symbols_keep_their_own_coverage(graph):
    """Two changed functions both named `run` (different modules) are keyed by id, not merged by name."""
    graph.query(
        "CREATE (a:Function:Entity {id: 'p://p/a.run', name: 'run', file_path: 'p/a.py', line_start: 1, line_end: 5}), "
        "(b:Function:Entity {id: 'p://p/b.run', name: 'run', file_path: 'p/b.py', line_start: 1, line_end: 5}), "
        "(:Function:Entity {id: 'p://t.ta', name: 'ta', test_ids: ['t.py::ta']})-[:COVERS]->(a), "
        "(:Function:Entity {id: 'p://t.tb', name: 'tb', test_ids: ['t.py::tb']})-[:COVERS]->(b)"
    )
    imp = impact_of_diff(graph, {"p/a.py": [(2, 3)], "p/b.py": [(2, 3)]})["impact"]
    assert imp["tests_covering_by_symbol"] == {"p://p/a.run": ["t.py::ta"], "p://p/b.run": ["t.py::tb"]}


def test_render_impact_names_the_symbol_even_when_only_one_of_several_is_covered(capsys):
    from auryn.cli import _render_impact

    def render(by_symbol):
        _render_impact({
            "changed_symbols": [{"id": "p/a", "name": "alpha", "kind": "Function"},
                                {"id": "p/b", "name": "beta", "kind": "Function"},
                                {"id": "q/a", "name": "alpha", "kind": "Function"}],
            "unmapped_files": [],
            "impact": {"total_affected": 0, "tests_covering": [],
                       "tests_covering_measured": sorted({t for ts in by_symbol.values() for t in ts}),
                       "tests_covering_by_symbol": by_symbol},
            "flags": [],
        })
        return capsys.readouterr().out

    assert "    beta: t::x" in render({"p/b": ["t::x"]})  # three changed, one covered: still attributed
    out = render({"p/a": ["t::x"], "q/a": ["t::y"]})
    assert "    p/a: t::x" in out and "    q/a: t::y" in out  # same-named symbols told apart by id
