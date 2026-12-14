"""Diff/PR-aware impact: the unified-diff parser (pure) + impact_of_diff over a seeded
two-service graph, plus a real git round-trip. Embedded-FalkorDB tests skip without the extra."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auryn.cli import cli
from auryn.core import graph_client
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
                        lambda graph, changed, max_depth, **kw: analysed.append(sorted(changed)) or {"impact": {}})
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


def _fan(graph, n):
    # one changed function `p/c` with n callers, each exposing an endpoint, one of them in another service
    graph.query("CREATE (:Function:Entity {id: 'p/c', name: 'c'})")
    graph.query("UNWIND range(1, $n) AS i MATCH (c:Entity {id: 'p/c'}) "
                "CREATE (:Function:Entity {id: 'p/f' + toString(i), name: 'f' + toString(i)})-[:CALLS]->(c)", {"n": n})
    graph.query("MATCH (f:Entity {id: 'p/f1'}) CREATE (f)-[:EXPOSES_ENDPOINT]->(:APIEndpoint {name: 'GET /a'})")
    graph.query("MATCH (f:Entity {id: 'p/f9'}) CREATE (:Function:Entity {id: 'other://svc/g', name: 'g'})-[:CALLS]->(f)")


def test_a_paged_report_still_summarises_the_whole_blast_radius(graph, monkeypatch):
    # The summaries -- total, endpoints, cross-service consumers, tests -- feed `--fail-on`, a merge
    # gate: they must cover every affected node, not just the listed page.
    _fan(graph, 12)
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    report = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=3)
    imp = report["impact"]
    assert len(imp["affected"]) == 3 and report["next_offset"] == 3 and report["truncated"] is True
    assert imp["total_affected"] == 13                                   # 12 callers + g, two hops out
    assert imp["api_endpoints_reached"] == ["GET /a"]
    assert imp["cross_service_consumers"] == ["other://svc"]


def test_pages_are_stable_and_together_are_the_whole_list(graph, monkeypatch):
    _fan(graph, 12)
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    pages, offset = [], 0
    while offset is not None:
        r = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=5, offset=offset)
        pages.append([a["id"] for a in r["impact"]["affected"]])
        offset = r["next_offset"]
    everything = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=0)
    assert everything["next_offset"] is None and everything["truncated"] is False
    whole = [a["id"] for a in everything["impact"]["affected"]]
    assert [len(p) for p in pages] == [5, 5, 3] and sum(pages, []) == whole and len(set(whole)) == 13
    assert whole[-1] == "other://svc/g"                                  # ordered by hop: two hops out comes last


def test_the_closure_is_complete_however_the_changed_ids_are_sliced(graph, monkeypatch):
    _fan(graph, 12)
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    whole = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=0)
    monkeypatch.setattr(graph_client, "_LIST_CHUNK", 2)                   # every hop's frontier in slices of 2
    sliced = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=0)
    assert sliced["impact"] == whole["impact"]


def test_a_node_sharing_a_dependents_id_is_not_a_step_on_the_path(graph, monkeypatch):
    # a -> c; an unrelated Module shares a's id, and g depends only on that Module. The walk follows
    # nodes, not ids: g is not in the blast radius (a false cross-service consumer would trip --fail-on).
    graph.query(
        "CREATE (c:Function:Entity {id: 'p/c', name: 'c'}), "
        "(:Function:Entity {id: 'p/a', name: 'a'})-[:CALLS]->(c), "
        "(:Function:Entity {id: 'other://svc/g', name: 'g'})-[:CALLS]->(:Module:Entity {id: 'p/a', name: 'm'})")
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    imp = impact_of_diff(graph, {"p/x.py": [(1, 2)]})["impact"]
    assert [(a["id"], a["name"], a["kind"]) for a in imp["affected"]] == [("p/a", "a", "Function")]
    assert imp["cross_service_consumers"] == []


def test_a_later_page_is_truncated_and_bad_bounds_are_refused(graph, monkeypatch):
    _fan(graph, 12)
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges",
                        lambda g, changed: ([{"id": "p/c", "name": "c", "kind": "Function"}], set(changed)))
    last = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=5, offset=10)
    assert (last["offset"], last["next_offset"], last["truncated"]) == (10, None, True)  # not the whole list
    for bad in ({"limit": -1}, {"offset": -1}):
        with pytest.raises(ValueError):
            impact_of_diff(graph, {"p/x.py": [(1, 2)]}, **bad)
    monkeypatch.setattr("auryn.core.impact.symbols_in_ranges", lambda g, changed: ([], set()))
    empty = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, offset=4)
    assert (empty["offset"], empty["next_offset"], empty["truncated"]) == (4, None, False)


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
