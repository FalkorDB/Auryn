"""Diff/PR-aware impact: the unified-diff parser (pure) + impact_of_diff over a seeded
two-service graph, plus a real git round-trip. Embedded-FalkorDB tests skip without the extra."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auryn.cli import cli
from auryn.core import graph_client
from auryn.core import impact as impact_mod
from auryn.core.graph_queries import ASYNC_VIA
from auryn.core.impact import (
    DiffSides,
    git_diff,
    git_toplevel,
    impact_of_diff,
    parse_unified_diff,
    symbols_in_ranges,
)


# -- parse_unified_diff (pure) ---------------------------------------------------------------


def test_parse_modified_file_hunk():
    diff = ("diff --git a/orders/db.py b/orders/db.py\n--- a/orders/db.py\n+++ b/orders/db.py\n"
            "@@ -10,3 +10,2 @@\n-a\n-b\n-c\n+x\n+y\n")
    changed, deleted = parse_unified_diff(diff)
    assert changed == {"orders/db.py": [(10, 11)]}  # +10,2 -> lines 10..11
    assert deleted == []


def test_parse_count_omitted_is_single_line():
    changed, _ = parse_unified_diff("--- a/x.py\n+++ b/x.py\n@@ -5 +7 @@\n-a\n+b\n")
    assert changed == {"x.py": [(7, 7)]}


def test_parse_new_file():
    diff = "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,4 @@\n+a\n+b\n+c\n+d\n"
    changed, deleted = parse_unified_diff(diff)
    assert changed == {"new.py": [(1, 4)]} and deleted == []


def test_parse_deleted_file_is_full_span():
    diff = "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n@@ -1,5 +0,0 @@\n-x\n"
    changed, deleted = parse_unified_diff(diff)
    assert deleted == ["gone.py"]
    assert changed["gone.py"] == [(0, 10**9)]  # whole file -> every symbol counts as changed


def test_parse_multiple_hunks_and_files():
    diff = (
        "--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n-x\n+y\n@@ -20,0 +21,3 @@\n+n\n+o\n+p\n"
        "--- a/b.py\n+++ b/b.py\n@@ -5,2 +5,0 @@\n-z\n"
    )
    changed, _ = parse_unified_diff(diff)
    assert changed["a.py"] == [(1, 1), (21, 23)]
    assert changed["b.py"] == [(5, 5)]  # +5,0 deletion -> anchored at 5


def test_parse_counts_the_changed_lines_not_the_context():
    """Regression: the ranges came from the hunk header, which spans the context lines too, so a
    plain `git diff` (three lines of context) of a one-line change to `refund` also reported the
    function above it."""
    diff = (
        "--- a/charges.py\n+++ b/charges.py\n@@ -16,6 +16,6 @@ def charge(customer_id):\n"
        "     return record(customer_id)\n \n \n-def refund(payment_id):\n+def refund(payment_id, reason=None):\n"
        "     payment = submit_refund(payment_id)\n     return record_refund(payment)\n"
    )
    assert parse_unified_diff(diff)[0] == {"charges.py": [(19, 19)]}


def test_parse_a_removal_is_the_line_above_it():
    """Removed lines alone are anchored at the new line above them -- git's own anchor for a
    `-U0` deletion -- with or without context around them."""
    with_context = "--- a/m.py\n+++ b/m.py\n@@ -4,7 +4,5 @@\n a\n b\n c\n-x\n-y\n d\n e\n"
    without = "--- a/m.py\n+++ b/m.py\n@@ -7,2 +6,0 @@\n-x\n-y\n"
    assert parse_unified_diff(with_context)[0] == parse_unified_diff(without)[0] == {"m.py": [(6, 6)]}


def test_parse_a_removed_sql_comment_is_a_body_line():
    """A removed `-- note` shows as `--- note`: the hunk's line counts, not the prefix, say it is
    a removed line and not the next file's header."""
    diff = "--- a/q.sql\n+++ b/q.sql\n@@ -3,2 +3,1 @@\n--- note\n select 1;\n--- a/r.sql\n+++ b/r.sql\n@@ -1 +1 @@\n-a\n+b\n"
    changed, deleted = parse_unified_diff(diff)
    assert changed == {"q.sql": [(2, 2)], "r.sql": [(1, 1)]} and deleted == []


@pytest.mark.parametrize("sep", ["\f", "\u2028", "\x1c", "\r"])
def test_parse_splits_a_diff_on_newlines_only(sep):
    """Review (#816): git counts a hunk's lines by LF alone. `splitlines()` also broke an added
    line at a form feed or a U+2028 in it, and the extra piece ended the hunk before its last line,
    so line 3 below was lost. A CRLF-saved diff still parses, its CRs dropped."""
    diff = f"--- a/m.py\n+++ b/m.py\n@@ -2,2 +2,2 @@\n-a\n-b\n+x = '{sep}'\n+y = 1\n"
    assert parse_unified_diff(diff)[0] == {"m.py": [(2, 3)]}
    assert parse_unified_diff(diff.replace("\n", "\r\n"))[0] == {"m.py": [(2, 3)]}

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


def test_impact_of_diff_counts_tests_by_their_role_before_their_name(graph):
    # A language that marks its tests (Rust's #[test]) says so in `test_role`; the name is only a guess.
    # `support` runs for tests but is none itself, whatever it is called.
    graph.query("MATCH (n {name: 'test_place_order'}) SET n.test_role = 'support'")
    graph.query("MATCH (n {name: 'nightly_totals'}) SET n.test_role = 'test'")
    report = impact_of_diff(graph, {"orders/db.py": [(10, 12)]})
    assert report["impact"]["tests_covering"] == ["nightly_totals"]

    graph.query("MATCH (n {name: 'nightly_totals'}) SET n.test_role = 'support'")
    report = impact_of_diff(graph, {"orders/db.py": [(10, 12)]})
    assert report["impact"]["tests_covering"] == []
    assert "no test coverage found on the blast radius" in report["flags"]


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_impact_of_diff_passes_over_a_file_whose_name_is_not_utf8(graph, tmp_path, commit_raw_names, quote_path):
    """A file named in bytes that aren't UTF-8 (`caf\\xe9.py`) reaches Python as lone surrogates
    (surrogateescape), however git writes the name: octal-quoted (core.quotePath, the default) or
    raw. The diff and the list of changed files name it alike, so a runner-declared test with such
    a name is recognised; and no graph can hold it, so it is never sent to one (the client would
    refuse to encode it): it is unmapped, and the rest of the change still maps."""
    r = tmp_path / "repo"
    r.mkdir()
    def git(*a): subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("config", "core.quotePath", quote_path)
    (r / "m.py").write_text("x = 1\n")
    git("add", "."); git("commit", "-m", "init")
    base = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    head = commit_raw_names(r, {b"orders/caf\xe9.py": b"def f():\n    return 1\n"}, "a non-UTF-8 name")

    changed, _ = parse_unified_diff(git_diff(str(r), base, head))
    assert list(changed) == impact_mod.git_new_paths(str(r), base, head) == ["orders/caf\udce9.py"]

    report = impact_of_diff(graph, {**changed, "orders/db.py": [(10, 12)]}, repo=str(r))
    assert [s["name"] for s in report["changed_symbols"]] == ["get_connection"]
    assert report["unmapped_files"] == ["orders/caf\\xe9.py"]  # its stray byte escaped: printable


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_git_diff_reads_a_quoted_name_holding_a_byte_that_is_not_utf8(tmp_path, commit_raw_names, quote_path):
    """A tab makes git quote a name even with core.quotePath off, which leaves a byte that isn't
    UTF-8 raw inside the quotes: it is read as the same lone surrogate the file list gives."""
    r = tmp_path / "repo"
    r.mkdir()
    def git(*a): subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)
    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("config", "core.quotePath", quote_path)
    (r / "m.py").write_text("x = 1\n")
    git("add", "."); git("commit", "-m", "init")
    base = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    head = commit_raw_names(r, {b"caf\xe9\tx.py": b"x = 1\n"}, "a tab and a non-UTF-8 byte")

    changed, _ = parse_unified_diff(git_diff(str(r), base, head))
    assert list(changed) == impact_mod.git_new_paths(str(r), base, head) == ["caf\udce9\tx.py"]


def test_impact_of_diff_maps_via_line_overlap_only(graph):
    # a change to lines 42-45 hits cancel_order (42-55), not get_connection (10-14)
    report = impact_of_diff(graph, {"orders/svc.py": [(42, 45)]})
    assert [s["name"] for s in report["changed_symbols"]] == ["cancel_order"]


def test_impact_of_diff_unmapped_file(graph):
    report = impact_of_diff(graph, {"README.md": [(1, 3)]})
    assert report["changed_symbols"] == []
    assert report["unmapped_files"] == ["README.md"]
    assert report["impact"]["total_affected"] == 0


@pytest.mark.parametrize("via", ASYNC_VIA)
def test_impact_of_diff_does_not_walk_back_over_an_async_hop(graph, via):
    """A publisher does not depend on its subscribers: changing a listener must not report the
    publisher (or the callers above it) as broken, though impact_of follows the same message-bus hop
    (INVOKES via "message-bus", or "celery" from a task's sender to the task)."""
    graph.query(
        "MATCH (place:Function {name:'place_order'}) "
        "CREATE (on:Method:Entity {id:'inventory://inventory/Listener.on_order', name:'on_order', "
        "file_path:'inventory/listener.py', line_start:3, line_end:9}), "
        "(place)-[:INVOKES {provenance:$via, via:$via, topics:['order.placed']}]->(on)", {"via": via}
    )
    report = impact_of_diff(graph, {"inventory/listener.py": [(4, 5)]})
    assert [s["name"] for s in report["changed_symbols"]] == ["on_order"]
    assert report["impact"]["total_affected"] == 0
    assert report["impact"]["cross_service_consumers"] == []


def test_impact_of_diff_still_walks_back_over_an_http_hop(graph):
    # only the message-bus hop is left out: a caller does wait on the handler an HTTP INVOKES reaches
    graph.query(
        "MATCH (place:Function {name:'place_order'}) "
        "CREATE (h:Method:Entity {id:'inventory://inventory/Api.reserve', name:'reserve', "
        "file_path:'inventory/api.py', line_start:3, line_end:9}), "
        "(place)-[:INVOKES {provenance:'http-stitch', via:'http'}]->(h)"
    )
    report = impact_of_diff(graph, {"inventory/api.py": [(4, 5)]})
    assert [s["name"] for s in report["changed_symbols"]] == ["reserve"]
    assert "place_order" in {a["name"] for a in report["impact"]["affected"]}


def test_symbols_in_ranges_reports_mapped_paths(graph):
    syms, mapped = symbols_in_ranges(graph, {"orders/db.py": [(10, 12)], "config.yaml": [(1, 2)]})
    assert {s["name"] for s in syms} == {"get_connection"}
    assert mapped == {"orders/db.py"}  # config.yaml mapped nothing


def _seeded(tmp_path, cypher):
    cfg = FalkorDBConfig(embedded=True, db_path=str(tmp_path / "seed.db"), graph_name="seed")
    g = connect_client(cfg).select_graph(cfg.graph_name)
    g.query(cypher)
    g.query("MATCH (n) WHERE n.id IS NOT NULL SET n:Entity")  # what GraphWriter adds to every node
    return g


# Svc.java: class Svc (lines 3-20) with a field on line 4, `work` (6-9) and `other` (11-13). `run`
# calls `work`; `App`, a constructor, takes a Svc. Each shape ties them to the file the way one
# family of ingestors does.
_CLASS_WITH_METHODS = (
    "CREATE (f:File {id:'java://shop/file/Svc.java', path:'Svc.java'}),"
    "(cls:Class {id:'java://shop/svc.Svc', name:'Svc', line_start:3, line_end:20}),"
    "(work:Method {id:'java://shop/svc.Svc.work()', name:'work', line_start:6, line_end:9}),"
    "(other:Method {id:'java://shop/svc.Svc.other()', name:'other', line_start:11, line_end:13}),"
    "(run:Method {id:'java://shop/app.App.run()', name:'run', line_start:5, line_end:8}),"
    "(app:Method {id:'java://shop/app.App.App(svc)', name:'App', line_start:2, line_end:3}) "
    "CREATE (cls)-[:HAS_METHOD]->(work), (cls)-[:HAS_METHOD]->(other),"
    "(run)-[:CALLS]->(work), (app)-[:DEPENDS_ON]->(cls), "
)
_FILE_HOLDS = {
    "File -DEFINES-> every symbol (Java/Go/Rust/C++)":
        "(f)-[:DEFINES]->(cls), (cls)-[:DEFINED_IN]->(f), (f)-[:DEFINES]->(work), (f)-[:DEFINES]->(other)",
    "the class -DEFINED_IN-> File (Kotlin/PHP/Ruby/Swift/C#)": "(cls)-[:DEFINED_IN]->(f)",
    "a Module -HAS_TYPE-> the class (Python)": "(f)-[:HAS_TYPE]->(cls)",
}


@pytest.mark.parametrize("shape", sorted(_FILE_HOLDS))
def test_impact_of_diff_maps_a_method_change_to_the_method(tmp_path, shape):
    """Regression: a change inside a Java method mapped to its class alone (only `DEFINED_IN` was
    followed, and only types have it), so the report listed whoever takes the class -- not the
    method's callers. The method is found whether the file holds it or only its class does, and
    the class is left out: the change is inside the method's body. A change outside every method
    (a field) is still the class's."""
    g = _seeded(tmp_path, _CLASS_WITH_METHODS + _FILE_HOLDS[shape])

    in_method = impact_of_diff(g, {"Svc.java": [(7, 7)]})
    assert [s["name"] for s in in_method["changed_symbols"]] == ["work"]
    assert in_method["impact"]["direct_callers"] == ["run"]

    on_field = impact_of_diff(g, {"Svc.java": [(4, 4)]})
    assert [s["name"] for s in on_field["changed_symbols"]] == ["Svc"]
    assert on_field["impact"]["direct_callers"] == ["App"]


def test_impact_of_diff_leaves_a_member_to_its_own_file(tmp_path):
    """A member is taken from its type only when it has no file of its own: a C++ method defined
    out of line has lines in the .cpp, which may fall inside the class's span in the header."""
    g = _seeded(tmp_path, (
        "CREATE (:Project {id:'cpp://shop', name:'shop'}),"
        "(h:File {id:'cpp://shop/file/svc.h', path:'svc.h'}), (cc:File {id:'cpp://shop/file/svc.cpp', path:'svc.cpp'}),"
        "(cls:Class {id:'cpp://shop.class.svc', name:'Svc', line_start:1, line_end:10}),"
        "(work:Method {id:'cpp://shop.class.svc.method.work()', name:'work', line_start:5, line_end:8}) "
        "CREATE (h)-[:DEFINES]->(cls), (cls)-[:DEFINED_IN]->(h), (cls)-[:HAS_METHOD]->(work), (cc)-[:DEFINES]->(work)"
    ))
    assert [s["name"] for s in symbols_in_ranges(g, {"svc.h": [(6, 6)]})[0]] == ["Svc"]
    assert [s["name"] for s in symbols_in_ranges(g, {"svc.cpp": [(6, 6)]})[0]] == ["work"]


def _two_repos_with_one_path(tmp_path):
    """Projects `alpha` and `beta`, indexed from /w/repos/alpha and /w/repos/beta, both with a
    `src/app.py`."""
    return _seeded(tmp_path, (
        "CREATE (:Project {id:'python://alpha', name:'alpha', repo_uri:'/w/repos/alpha'}),"
        "(:Project {id:'python://beta', name:'beta', repo_uri:'/w/repos/beta'}),"
        "(ma:Module {id:'python://alpha/module/src.app', file_path:'src/app.py'}),"
        "(mb:Module {id:'python://beta/module/src.app', file_path:'src/app.py'}),"
        "(fa:Function {id:'python://alpha/module/src.app.func.run()', name:'run_alpha', line_start:1, line_end:5}),"
        "(fb:Function {id:'python://beta/module/src.app.func.run()', name:'run_beta', line_start:1, line_end:5}) "
        "CREATE (ma)-[:HAS_FUNCTION]->(fa), (mb)-[:HAS_FUNCTION]->(fb)"
    ))


@pytest.mark.parametrize("path, repo, expected", [
    ("src/app.py", None, ["run_alpha", "run_beta"]),  # nothing says which repo: both, and a flag
    ("alpha/src/app.py", None, ["run_alpha"]),  # a diff taken in the folder above the repos
    ("w/repos/beta/src/app.py", None, ["run_beta"]),
    ("src/app.py", "/w/repos/beta", ["run_beta"]),  # the folder the caller ran git in
    ("gamma/src/app.py", None, []),  # no project was indexed from a `gamma` folder
])
def test_impact_of_diff_scopes_a_path_to_its_project(tmp_path, path, repo, expected):
    """Regression: a diff path was matched exactly and against every project, so a path from a
    diff taken above the repo (`alpha/src/app.py`) mapped nothing, and a path two repos share
    mapped both. A prefix is stripped only toward a project indexed from a folder that ends with
    it, and the match is scoped to that project."""
    report = impact_of_diff(_two_repos_with_one_path(tmp_path), {path: [(2, 2)]}, repo=repo)
    assert sorted(s["name"] for s in report["changed_symbols"]) == expected
    assert any("more than one project" in f for f in report["flags"]) == (len(expected) > 1)


def test_impact_of_diff_reports_a_route_once(tmp_path):
    """Regression: a handler exposes its declared route and, once the HTTP stitch matched a call
    to it, the call site's endpoint as well -- named with `{param}` -- so a route with a path
    parameter was reported twice."""
    g = _seeded(tmp_path, (
        "CREATE (h:Function {id:'python://orders/module/api.func.cancel(order_id)', name:'cancel', file_path:'api.py', line_start:1, line_end:5}),"
        "(own:APIEndpoint {id:'pyapi://python://orders/module/api.func.cancel(order_id)#POST:/orders/{order_id}/cancel', name:'POST /orders/{order_id}/cancel'}),"
        "(call:APIEndpoint {id:'extern://http/POST:/orders/{param}/cancel', name:'POST /orders/{param}/cancel'}) "
        "CREATE (h)-[:EXPOSES_ENDPOINT]->(own), (h)-[:EXPOSES_ENDPOINT]->(call)"
    ))
    report = impact_of_diff(g, {"api.py": [(2, 2)]})
    assert report["impact"]["api_endpoints_reached"] == ["POST /orders/{order_id}/cancel"]


def test_impact_of_diff_keeps_dot_separated_ids_in_their_project(tmp_path):
    """C++ and PHP ids go on from the project's id with a `.` (`cpp://shop.class.svc`), so cutting
    an id at its first `/` made each class its own "service" and flagged every caller in the same
    repo as cross-service."""
    g = _seeded(tmp_path, (
        "CREATE (:Project {id:'cpp://shop', name:'shop'}), (:Project {id:'cpp://billing', name:'billing'}),"
        "(work:Method {id:'cpp://shop.class.svc.method.work()', name:'work', file_path:'svc.cpp', line_start:5, line_end:8}),"
        "(run:Method {id:'cpp://shop.class.app.method.run()', name:'run', file_path:'app.cpp', line_start:1, line_end:4}),"
        "(pay:Function {id:'cpp://billing.func.pay()', name:'pay', file_path:'pay.cpp', line_start:1, line_end:4}) "
        "CREATE (run)-[:CALLS]->(work), (pay)-[:CALLS]->(work)"
    ))
    report = impact_of_diff(g, {"svc.cpp": [(6, 6)]})
    assert report["impact"]["cross_service_consumers"] == ["cpp://billing"]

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


def _mapped(*symbols):
    return impact_mod._Mapped(list(symbols), set(), {}, set(), set())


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
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
    report = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=3)
    imp = report["impact"]
    assert len(imp["affected"]) == 3 and report["next_offset"] == 3 and report["truncated"] is True
    assert imp["total_affected"] == 13                                   # 12 callers + g, two hops out
    assert imp["api_endpoints_reached"] == ["GET /a"]
    assert imp["cross_service_consumers"] == ["other://svc"]


def test_pages_are_stable_and_together_are_the_whole_list(graph, monkeypatch):
    _fan(graph, 12)
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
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
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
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
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
    imp = impact_of_diff(graph, {"p/x.py": [(1, 2)]})["impact"]
    assert [(a["id"], a["name"], a["kind"]) for a in imp["affected"]] == [("p/a", "a", "Function")]
    assert imp["cross_service_consumers"] == []


def test_a_later_page_is_truncated_and_bad_bounds_are_refused(graph, monkeypatch):
    _fan(graph, 12)
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
    last = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=5, offset=10)
    assert (last["offset"], last["next_offset"], last["truncated"]) == (10, None, True)  # not the whole list
    for bad in ({"limit": -1}, {"offset": -1}):
        with pytest.raises(ValueError):
            impact_of_diff(graph, {"p/x.py": [(1, 2)]}, **bad)
    monkeypatch.setattr("auryn.core.impact._map_diff", lambda *_: _mapped())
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
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
    report = impact_of_diff(graph, {"p/x.py": [(1, 2)]}, limit=1)
    assert report["truncated"] is True                         # d and e both depend on c; the cap is 1
    assert len(report["impact"]["affected"]) == 1


def test_a_dependent_is_reported_with_its_own_name_and_kind(graph, monkeypatch):
    # A node that shares a dependent's id but doesn't depend on the change must not lend it its name/kind.
    graph.query(
        "CREATE (c:Function:Entity {id: 'p/c', name: 'c'}), "
        "(:Module:Entity {id: 'p/x', name: 'unrelated_module'}), "
        "(:Method:Entity {id: 'p/x', name: 'caller'})-[:CALLS]->(c)")
    monkeypatch.setattr("auryn.core.impact._map_diff",
                        lambda *_: _mapped({"id": "p/c", "name": "c", "kind": "Function"}))
    (dep,) = impact_of_diff(graph, {"p/x.py": [(1, 2)]})["impact"]["affected"]
    assert (dep["id"], dep["name"], dep["kind"]) == ("p/x", "caller", "Method")


def test_impact_of_diff_prefers_the_repo_folder_over_a_longer_path_of_another_project(tmp_path):
    """Review (#816): with `repo=` known, a longer path that only another project holds must not
    win over the repo's own shorter path. alpha is indexed from /w/alpha/src and stores `app.py`;
    beta from /w/beta stores `src/app.py`; a diff of `src/app.py` taken in /w/alpha is alpha's."""
    g = _seeded(tmp_path, (
        "CREATE (:Project {id:'python://alpha', name:'alpha', repo_uri:'/w/alpha/src'}),"
        "(:Project {id:'python://beta', name:'beta', repo_uri:'/w/beta'}),"
        "(ma:Module {id:'python://alpha/module/app', file_path:'app.py'}),"
        "(mb:Module {id:'python://beta/module/src.app', file_path:'src/app.py'}),"
        "(fa:Function {id:'python://alpha/module/app.func.run()', name:'run_alpha', line_start:1, line_end:5}),"
        "(fb:Function {id:'python://beta/module/src.app.func.run()', name:'run_beta', line_start:1, line_end:5}) "
        "CREATE (ma)-[:HAS_FUNCTION]->(fa), (mb)-[:HAS_FUNCTION]->(fb)"
    ))
    names = lambda r: sorted(s["name"] for s in r["changed_symbols"])  # noqa: E731
    assert names(impact_of_diff(g, {"src/app.py": [(2, 2)]}, repo="/w/alpha")) == ["run_alpha"]
    # no repo: the as-is path still wins, as before
    assert names(impact_of_diff(g, {"src/app.py": [(2, 2)]})) == ["run_beta"]
    # a repo no project was indexed from: the unscoped match still applies
    assert names(impact_of_diff(g, {"src/app.py": [(2, 2)]}, repo="/w/gamma")) == ["run_beta"]


def test_impact_of_diff_reports_a_handlers_declared_route_not_its_stitched_aliases(tmp_path):
    """Review (#816): the HTTP stitch links a handler to call-site endpoints that name a concrete
    value (`GET /orders/42`) or any verb (`ANY /orders/{param}`); they are the same route as the
    handler's declaration, which is the one reported. A stitched endpoint of a handler that
    declares none is still reported."""
    g = _seeded(tmp_path, (
        "CREATE (h:Function {id:'python://orders/module/api.func.get(id)', name:'get', file_path:'api.py', line_start:1, line_end:5}),"
        "(h2:Function {id:'python://orders/module/api.func.legacy()', name:'legacy', file_path:'api.py', line_start:7, line_end:9}),"
        "(own:APIEndpoint {id:'pyapi://orders#GET:/orders/{id}', name:'GET /orders/{id}'}),"
        "(c1:APIEndpoint {id:'extern://http/GET:/orders/42', name:'GET /orders/42'}),"
        "(c2:APIEndpoint {id:'extern://http/ANY:/orders/{param}', name:'ANY /orders/{param}'}),"
        "(c3:APIEndpoint {id:'extern://http/GET:/legacy', name:'GET /legacy'}) "
        "CREATE (h)-[:EXPOSES_ENDPOINT]->(own),"
        "(h)-[:EXPOSES_ENDPOINT {provenance:'http-stitch'}]->(c1), (h)-[:EXPOSES_ENDPOINT {provenance:'http-stitch'}]->(c2),"
        "(h2)-[:EXPOSES_ENDPOINT {provenance:'http-stitch'}]->(c3)"
    ))
    report = impact_of_diff(g, {"api.py": [(2, 2), (8, 8)]})
    assert report["impact"]["api_endpoints_reached"] == ["GET /legacy", "GET /orders/{id}"]


def test_impact_of_diff_maps_a_nested_type_method(tmp_path):
    """Review (#816): a method of a nested class (Python `Module -HAS_TYPE-> Outer
    -HAS_NESTED_TYPE-> Inner -HAS_METHOD-> work`) is the change, not `Outer`."""
    g = _seeded(tmp_path, (
        "CREATE (m:Module {id:'python://app/module/m', file_path:'m.py'}),"
        "(o:Class {id:'python://app/module/m.class.Outer', name:'Outer', line_start:1, line_end:20}),"
        "(i:Class {id:'python://app/module/m.class.Outer.class.Inner', name:'Inner', line_start:3, line_end:12}),"
        "(w:Method {id:'python://app/module/m.class.Outer.class.Inner.method.work', name:'work', line_start:5, line_end:9}),"
        "(r:Function {id:'python://app/module/m.func.run', name:'run', line_start:22, line_end:24}) "
        "CREATE (m)-[:HAS_TYPE]->(o), (o)-[:HAS_NESTED_TYPE]->(i), (i)-[:HAS_METHOD]->(w), (r)-[:CALLS]->(w)"
    ))
    report = impact_of_diff(g, {"m.py": [(6, 6)]})
    assert [s["name"] for s in report["changed_symbols"]] == ["work"]
    assert report["impact"]["direct_callers"] == ["run"]


def test_impact_of_diff_keeps_a_known_repos_path_out_of_other_repos(tmp_path):
    """Review (#816): with `repo` a folder a project was indexed from, a path that project lacks (a
    new file, or one not indexed yet) fell back to another repo that has that path, and its symbols
    were reported as the change. It is unmapped; a repo no project comes from still falls back."""
    g = _seeded(tmp_path, (
        "CREATE (:Project {id:'python://alpha', name:'alpha', repo_uri:'/w/alpha'}),"
        "(:Project {id:'python://beta', name:'beta', repo_uri:'/w/beta'}),"
        "(ma:Module {id:'python://alpha/module/src.old', file_path:'src/old.py'}),"
        "(mb:Module {id:'python://beta/module/src.app', file_path:'src/app.py'}),"
        "(fb:Function {id:'python://beta/module/src.app.func.run()', name:'run_beta', line_start:1, line_end:5}) "
        "CREATE (mb)-[:HAS_FUNCTION]->(fb)"
    ))
    mine = impact_of_diff(g, {"src/app.py": [(2, 2)]}, repo="/w/alpha")
    assert mine["changed_symbols"] == [] and mine["unmapped_files"] == ["src/app.py"]
    # a diff taken in a folder above alpha is alpha's too
    assert impact_of_diff(g, {"alpha/src/app.py": [(2, 2)]}, repo="/w")["changed_symbols"] == []
    unknown = impact_of_diff(g, {"src/app.py": [(2, 2)]}, repo="/w/gamma")
    assert [s["name"] for s in unknown["changed_symbols"]] == ["run_beta"]


def test_impact_of_diff_keeps_case_distinct_non_http_endpoints(tmp_path):
    """Review (#816): a GraphQL endpoint is named by its bare field (`user`), not `VERB /route`;
    read as a route its whole name became the verb and was uppercased, so `user` and `User` were
    one endpoint and one of them went unreported."""
    g = _seeded(tmp_path, (
        "CREATE (h:Function {id:'ts://api/resolvers.user()', name:'user', file_path:'resolvers.ts', line_start:1, line_end:5}),"
        "(h2:Function {id:'ts://api/resolvers.User()', name:'User', file_path:'resolvers.ts', line_start:7, line_end:9}),"
        "(e1:APIEndpoint {id:'graphql://api#Query.user', name:'user'}),"
        "(e2:APIEndpoint {id:'graphql://api#Query.User', name:'User'}) "
        "CREATE (h)-[:EXPOSES_ENDPOINT]->(e1), (h2)-[:EXPOSES_ENDPOINT]->(e2)"
    ))
    report = impact_of_diff(g, {"resolvers.ts": [(2, 2), (8, 8)]})
    assert report["impact"]["api_endpoints_reached"] == ["User", "user"]


def _ingested(tmp_path, files: dict[str, str]):
    """An embedded graph with `files` (name -> source) ingested the way `auryn index` does."""
    from auryn.core import ingest
    from auryn.core.graph_client import GraphWriter

    src = tmp_path / "src"
    src.mkdir()
    for name, text in files.items():
        (src / name).write_text(text)
    g = _seeded(tmp_path, "RETURN 1")
    ingest.ingest_directory(GraphWriter(g), str(src), project_name="demo", deep="off")
    return g


_SYNCED = """import os


def one():
    return 1


def two():
    return one()


class Box:
    def get(self):
        return two()

    def put(self):
        return 3


def last():
    return Box()
"""


def _behind(tmp_path, dirty=None, synced=None, file="m.py"):
    """(repo, commit, impact): a git repository with `file` committed and ingested -- `dirty`: its
    uncommitted text at the time -- and the changed symbols and report of a diff there."""
    from auryn.core import ingest
    from auryn.core.graph_client import GraphWriter

    r = tmp_path / "repo"
    r.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(r), *args], check=True)
    (r / file).write_text(synced or _SYNCED)
    commit = lambda: [subprocess.run(["git", "-C", str(r), *a], check=True)  # noqa: E731
                      for a in (["add", "-A"], ["commit", "-qm", "x"])]
    commit()
    if dirty is not None:
        (r / "m.py").write_text(dirty)
    g = _seeded(tmp_path, "RETURN 1")
    ingest.ingest_directory(GraphWriter(g), str(r), project_name="demo", deep="off")

    def sync_commit():
        ingest.ingest_repository(GraphWriter(g), str(r), ref="HEAD", project_name="demo", deep="off",
                                 cache_root=tmp_path / "cache")

    commit.sync = sync_commit

    def report(base=None, head=None, staged=False):
        diff = git_diff(str(r), base, head, staged=staged)
        changed, _ = parse_unified_diff(diff)
        return impact_of_diff(g, changed, repo=str(r), sides=DiffSides(diff, base, head, staged))

    return r, commit, report


def _names(report):
    return sorted(s["name"] for s in report["changed_symbols"])


@pytest.mark.parametrize("edits, expected", [
    ([("import os\n", "import os\n" + "# note\n" * 12), ("return 1\n", "return 10\n")], ["one"]),
    ([("import os\n", ""), ("return Box()", "return Box")], ["last"]),
    ([("def two():\n    return one()\n\n\n", "")], ["two"]),  # removed: its callers are the impact
    ([("    return one()\n", "    x = one()\n    return x\n")], ["two"]),
    ([("    return 1\n", "    return 1\n    print(2)\n")], ["one"]),  # added under its last line
    ([("def one():\n", "def one():\n    print(2)\n")], ["one"]),
    ([("def two():", "@cache\ndef two():")], ["two"]),
    ([("        return 3\n", "        return 3\n\n    def drop(self):\n        return 4\n")], ["Box"]),
    ([("    def put", "    def drop(self):\n        return 4\n\n    def put")], ["Box"]),
    ([("def two():", "def new():\n    return 5\n\n\ndef two():")], []),
    ([("    return Box()\n", "    return Box()\n\n\ndef new():\n    return 5\n")], []),
], ids=["shifted-down", "shifted-up", "function-removed", "body-grows", "line-after-the-last", "line-after-the-first",
        "decorator-added", "method-added-last", "method-added-between", "function-added", "function-added-at-the-end"])
def test_impact_of_diff_names_what_an_unsynced_edit_changed(tmp_path, monkeypatch, edits, expected):
    """The graph holds the last commit (the default sync), the diff the working tree: its lines were
    read against the graph's, so an edit below 12 added lines named the functions 12 lines up."""
    r, commit, report = _behind(tmp_path)
    text = _SYNCED
    for old, new in edits:
        assert text.count(old) == 1
        text = text.replace(old, new)
    (r / "m.py").write_text(text)

    assert _names(report()) == expected
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    assert _names(report(staged=True)) == expected
    commit()
    assert _names(report("HEAD~1", "HEAD")) == expected  # a branch, against a graph of its base
    assert report()["changed_symbols"] == []


def test_impact_of_diff_with_a_graph_of_neither_side(tmp_path, monkeypatch):
    """A graph synced two commits before the diff: the lines go through that commit's version."""
    r, commit, report = _behind(tmp_path)
    (r / "m.py").write_text("# note\n" * 9 + _SYNCED)
    commit()
    (r / "m.py").write_text("# note\n" * 9 + _SYNCED.replace("return 1", "return 10"))
    assert _names(report()) == ["one"]


def _edited(text, *edits):
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


_TWO = "def two():\n    return one()\n\n\n"


@pytest.mark.parametrize("since, edit, expected", [
    ([("return 1\n", "return 10\n"), (_TWO, "")], ("return 10\n", "return 1\n"), ["one"]),
    ([(_TWO, "")], ("return 1\n", "return 10\n"), ["one"]),
    ([("def one():\n    return 1\n\n\n", ""), ("return one()", "return 2")], ("return 2", "return 7"), ["two"]),
    ([("    return 1\n", "    print(1)\n    return 1\n\n\ndef new():\n    return 5\n")], ("return 5", "return 6"), []),
    ([("    return 1\n", "    return 1\n    print(1)\n\n\ndef new():\n    return 5\n")], ("return 5", "return 6"), []),
    ([("    return 1\n", "    return 1\n    print(1)\n\n\ndef new():\n    return 5\n")], ("print(1)", "print(2)"), ["one"]),
    ([("def two():", "def new():\n    return 5\n\n\ndef two():")], ("return 5\n", "return 5\n    print(5)\n"), []),
    ([("def two():", "def new():\n    return 5\n\n\ndef two():")], ("def new():\n    return 5\n\n\n", ""), []),
    ([("return 1\n", "return 10\n"), ("return one()", "return 20")], ("return 20", "return 21"), ["two"]),
    ([("import os\n", "# note\n" * 9)], (_TWO, ""), ["two"]),
    ([(_TWO, "")], ("    return 1\n", "    return 1\n\n@cache\n"), ["Box"]),
], ids=["revert-beside-a-removal", "edit-beside-a-removal", "edit-below-a-removal", "edit-a-later-function",
        "edit-a-later-function-under-a-grown-one", "edit-a-later-line", "grow-a-later-function",
        "remove-a-later-function", "edit-one-of-two-changed", "remove-below-a-shift",
        "decorator-where-a-function-was-removed"])
def test_impact_of_diff_leaves_out_what_changed_between_the_sync_and_the_diff(tmp_path, monkeypatch, since, edit, expected):
    """Reviews (#1258): a graph older than the diff's base. The lines of the commits between were
    taken for the diff's: an edit beside a function removed earlier named that function."""
    r, commit, report = _behind(tmp_path)
    base = _edited(_SYNCED, *since)
    (r / "m.py").write_text(base)
    commit()
    (r / "m.py").write_text(_edited(base, edit))
    assert _names(report()) == expected
    commit()
    assert _names(report("HEAD~1", "HEAD")) == expected


@pytest.mark.parametrize("since, edit, expected", [
    (("def two():", "def two(x):"), ("    return one()\n", "    return one()\n    print(3)\n"), ["two"]),
    (("def two():\n    return one()\n", "def two(x):\n    y = 1\n"), ("    y = 1\n", "    y = 2\n"), ["two"]),
], ids=["grows", "rewritten"])
def test_impact_of_diff_knows_a_function_by_its_name_when_its_signature_changed(tmp_path, monkeypatch, since, edit, expected):
    r, commit, report = _behind(tmp_path)
    base = _edited(_SYNCED, since)
    (r / "m.py").write_text(base)
    commit()
    (r / "m.py").write_text(_edited(base, edit))
    assert _names(report()) == expected


def test_impact_of_diff_tells_a_new_function_from_one_with_the_same_lines(tmp_path, monkeypatch):
    """git pairs equal lines: the last line of the function added here is the one that was in `one`."""
    r, commit, report = _behind(tmp_path, synced="def one():\n    a = 1\n    b = 2\n")
    base = "def one():\n    a = 1\n    b = 5\n"
    (r / "m.py").write_text(base)
    commit()
    (r / "m.py").write_text(base + "\n\ndef new():\n    c = 3\n    b = 2\n")
    assert _names(report()) == []


def test_impact_of_diff_does_not_take_an_edited_line_for_a_removals_place(tmp_path, monkeypatch):
    """A removal is placed at the line above it, which here is the one line the diff edits."""
    r, commit, report = _behind(tmp_path, synced="def one():\n    return 1\ndef gone():\n    return 2\ndef last():\n    return 3\n")
    (r / "m.py").write_text("def one():\n    return 10\ndef last():\n    return 3\n")
    commit()
    (r / "m.py").write_text("def one():\n    return 1\ndef last():\n    return 3\n")
    assert _names(report()) == ["one"]


def test_impact_of_diff_reads_a_function_split_since_the_sync(tmp_path, monkeypatch):
    """The end of `one` became a function of its own: a change there isn't in `one`."""
    r, commit, report = _behind(tmp_path, synced="def one():\n    a = 1\n\n    b = 2\n    return b\n")
    split = "def one():\n    a = 1\n\n\ndef new():\n    c = 3\n\n    b = 2\n    return b\n"
    (r / "m.py").write_text(split)
    commit()
    (r / "m.py").write_text(split.replace("c = 3", "c = 4"))
    assert _names(report()) == []


_DECORATED = _SYNCED.replace("def two():", "@cache\ndef two():")


@pytest.mark.parametrize("synced, edit, expected", [
    (_SYNCED, ("def two():", "@retry(\n    times=3,\n)\ndef two():"), ["two"]),
    (_SYNCED, ("def two():", "@retry(times=3,\n       wait=1)\ndef two():"), ["two"]),
    (_SYNCED, ("    def put", "    @retry(\n        times=3,\n    )\n    def put"), ["put"]),
    (_DECORATED, ("@cache\n", "@log\n@cache\n"), ["two"]),
    (_DECORATED, ("@cache\n", "@retry(\n    times=3,\n)\n@cache\n"), ["two"]),
    (_SYNCED, ("def two():", "@cache\n# why\n\ndef two():"), ["two"]),
    (_SYNCED, ("def two():", "@retry(\n\n    times=3,\n)\ndef two():"), ["two"]),
    (_SYNCED, ("\n\n\ndef two():", "\n\n@cache\ndef two():"), ["two"]),  # in the place of a blank line
    (_SYNCED, ("    return one()\n\n", "    return one()\n    print(3)\n"), ["two"]),
    (_DECORATED, ("@cache\n", "@log\n"), ["two"]),
    (_SYNCED, ("def two():", "@registry[\"cached\"]\ndef two():"), ["two"]),
    (_SYNCED, ("def two():", "@factory().decorate\ndef two():"), ["two"]),
    (_SYNCED, ("def two():", "@retry(\")\",\n       times=3)\ndef two():"), ["two"]),
    (_SYNCED, ("def two():", "[1, 2]\ndef two():"), []),
    (_SYNCED, ("def two():", "SIZES = [\n    3,\n]\ndef two():"), []),
    (_SYNCED, ("def two():", "@cache\ndef new():\n    return 5\n\n\ndef two():"), []),
], ids=["multi-line", "multi-line-closed-on-its-last-line", "multi-line-on-a-method", "above-a-decorator",
        "multi-line-above-a-decorator", "above-a-comment", "multi-line-with-a-blank-line", "for-a-blank-line",
        "body-for-a-blank-line", "changed", "subscript", "attribute-of-a-call", "bracket-in-a-string", "a-list-expression-above", "a-list-above", "a-decorated-function-above"])
def test_impact_of_diff_reads_a_decorator_added_above_a_function(tmp_path, monkeypatch, synced, edit, expected):
    r, commit, report = _behind(tmp_path, synced=synced)
    (r / "m.py").write_text(_edited(synced, edit))
    assert _names(report()) == expected
    commit()
    assert _names(report("HEAD~1", "HEAD")) == expected
    commit.sync()  # the graph is at the diff's new side, and holds `new` too
    assert [n for n in _names(report("HEAD~1", "HEAD")) if n != "new"] == expected


_RUST = "fn one(\n    x: i32,\n) -> i32 {\n    x\n}\n\nfn two() -> i32 {\n    one(1)\n}\n"
_CPP = "class Box\n{\n    int One()\n    {\n        return 1;\n    }\n\n    int Two()\n    {\n        return One();\n    }\n};\n"


@pytest.mark.parametrize("file, synced, edit, expected", [
    ("m.rs", _RUST, ("fn two", "#[inline]\n#[allow(\n    dead_code,\n)]\nfn two"), ["two"]),
    ("m.rs", _RUST, ("    x\n}\n", "    x\n}\n\nfn new() -> i32 {\n    5\n}\n"), []),
    ("m.rs", _RUST, ("-> i32 {\n    x\n", "-> i32 {\n    let y = 1;\n    x\n"), ["one"]),
    ("m.rs", _RUST, ("    one(1)\n", "    one(1)\n#[cfg(x)]\n    ;\n"), ["two"]),
    ("m.cpp", _CPP, ("        return 1;\n", "#if DEBUG\n        Log();\n#endif\n        return 1;\n"), ["One"]),
    ("m.cpp", _CPP, ("    int Two", "    int New()\n    {\n        return 5;\n    }\n\n    int Two"), ["Box"]),
], ids=["rust-attribute", "rust-new-function", "rust-body", "rust-unindented", "cpp-directive", "cpp-new-method"])
def test_impact_of_diff_reads_added_lines_of_a_language_with_braces(tmp_path, monkeypatch, file, synced, edit, expected):
    r, _commit, report = _behind(tmp_path, synced=synced, file=file)
    (r / file).write_text(_edited(synced, edit))
    assert _names(report()) == expected


_GO = "package m\n\ntype S struct{}\n\nfunc (s S) One() int {\n\treturn 1\n}\n\nfunc (s S) Last() int {\n\treturn 3\n}\n"
_JS = "class Box {\n  one() {\n    return 1;\n  }\n\n  last() {\n    return 3;\n  }\n}\n"
_RUST_ONE_LINE = "#[inline] fn one() -> i32 {\n    1\n}\n\nfn two() -> i32 {\n    2\n}\n"
_JAVA = "class Box {\n  @Deprecated int one() {\n    return 1;\n  }\n\n  int two() {\n    return 2;\n  }\n}\n"


@pytest.mark.parametrize("file, synced, since, edit, expected", [
    # every Go method starts with `func (`: one that replaced another was taken for it
    ("m.go", _GO, ("One() int {\n\treturn 1", "Two() int {\n\tx := 2\n\treturn x"), ("x := 2", "x := 5"), []),
    ("m.go", _GO, ("One() int {\n\treturn 1", "One(a int) int {\n\tx := 2\n\treturn x"), ("x := 2", "x := 5"), ["One"]),
    ("m.js", _JS, None, ("  }\n\n  last", "  }\n  #two() {\n    return 2;\n  }\n\n  last"), ["Box"]),
    ("m.ts", _JS, None, ("  }\n\n  last", "  }\n  *two() {\n    yield 2;\n  }\n\n  last"), ["Box"]),
    ("m.rs", _RUST_ONE_LINE, None, ("    1\n", "    5\n"), ["one"]),
    ("m.rs", _RUST_ONE_LINE, None, ("#[inline]", "#[inline(always)]"), ["one"]),
    ("m.rs", _RUST_ONE_LINE, None, ("fn two", "#[inline] #[must_use] // hot\nfn two"), ["two"]),
    ("m.java", _JAVA, None, ("return 1", "return 5"), ["one"]),
    ("m.py", _SYNCED, ("class Box:", "class Crate:"), ("return 3", "return 4"), ["put"]),
], ids=["go-another-method", "go-signature", "js-private-method", "ts-generator-method", "rust-attribute-on-the-line",
        "rust-attribute-on-the-line-changed", "rust-two-attributes", "java-annotation-on-the-line", "class-renamed"])
def test_impact_of_diff_reads_the_declarations_of_a_language(tmp_path, monkeypatch, file, synced, since, edit, expected):
    """Reviews (#1258). `since`: committed between the sync and the diff."""
    r, commit, report = _behind(tmp_path, synced=synced, file=file)
    base = _edited(synced, since) if since else synced
    (r / file).write_text(base)
    if since:
        commit()
    (r / file).write_text(_edited(base, edit))
    assert _names(report()) == expected


@pytest.mark.parametrize("path, line", [("m.cs", 2), ("m.py", 1)])
def test_a_bracket_is_an_attribute_only_where_the_language_has_them(path, line):
    """The line `[Obsolete]` adds above line 2 of the synced version."""
    side = impact_mod._Side(["int x;", "[Obsolete]", "int Two()"], impact_mod._hunks("+++ b/m\n@@ -1,0 +2 @@\n+[Obsolete]")["m"], path, set())
    assert side.change(2) == ((2, 2) if line == 2 else impact_mod._Between(1, 2))


@pytest.mark.parametrize("path, text, alone", [
    ("m.cs", "[Fact]", True), ("m.cs", "[Fact] void One()", False), ("m.cs", "[A][B(1)]", True), ("m.cs", "[A(", True),
    ("m.php", "#[A]", True), ("m.java", "@A @B(1) // why", True), ("m.java", "@ x", False), ("m.ts", "@Component({", True),
    ("m.kt", "@A fun one() {", False), ("m.rb", "@x = 1", False),
])
def test_a_decorator_with_its_declaration_on_the_line_is_the_declaration(path, text, alone):
    assert impact_mod._Side([text], [], path, set())._decorates(1) is alone


def test_impact_of_diff_leaves_a_decorator_to_a_function_the_graph_does_not_have(tmp_path, monkeypatch):
    r, commit, report = _behind(tmp_path)
    base = _edited(_SYNCED, ("def two():", "@cache\ndef new():\n    return 5\n\n\ndef two():"))
    (r / "m.py").write_text(base)
    commit()
    (r / "m.py").write_text(base.replace("@cache", "@log"))
    assert _names(report()) == []


@pytest.mark.parametrize("dirty", [False, True], ids=["committed", "uncommitted"])
def test_impact_of_diff_with_a_graph_of_the_new_side(tmp_path, monkeypatch, dirty):
    """Review (#1258): a removed function was read as a change of the one above it."""
    before = "def one():\n    return 1\ndef gone():\n    return 2\ndef last():\n    return 3\n"
    r, commit, report = _behind(tmp_path, synced=before,
                                dirty=_edited(before, ("def gone():\n    return 2\n", ""), ("return 3", "return 4")))
    if not dirty:
        commit()
        commit.sync()
    got = report() if dirty else report("HEAD~1", "HEAD")
    assert _names(got) == ["last"]
    assert not any("auryn sync" in f for f in got["flags"])


@pytest.mark.parametrize("added", ["    print(1)\n", "# note\n    print(1)\n"], ids=["statement", "below-a-comment"])
def test_impact_of_diff_says_when_the_last_function_grew_since_an_uncommitted_sync(tmp_path, monkeypatch, added):
    """Review (#1258): what the graph has is still in its place, but the function goes on below it."""
    r, _commit, report = _behind(tmp_path, dirty="# note\n" + _SYNCED)
    (r / "m.py").write_text("# note\n" + _SYNCED + added)
    assert report()["stale_files"] == ["m.py"]


def test_impact_of_diff_reads_a_diff_with_joined_hunks(tmp_path, monkeypatch):
    """Review (#1258): `diff.interHunkContext` joins hunks, with the lines between them."""
    r, _commit, report = _behind(tmp_path)
    subprocess.run(["git", "-C", str(r), "config", "diff.interHunkContext", "50"], check=True)
    (r / "m.py").write_text(_edited(_SYNCED, ("return 1\n", "return 10\n"), ("return Box()", "return Box")))
    assert _names(report()) == ["last", "one"]


@pytest.mark.parametrize("synced, edit, expected", [
    (_SYNCED, ("    return 1\n\n\ndef two():", "    return 1\n@cache\n\ndef two():"), ["two"]),
    (_DECORATED, ("    return 1\n\n\n@cache\n", "    return 1\n\n\n\n"), ["two"]),
    (_DECORATED, ("@cache\n", ""), ["two"]),
], ids=["decorator-and-blank-in-place-of-blanks", "decorator-replaced-by-a-blank-line", "decorator-removed"])
def test_impact_of_diff_reads_a_decorator_taken_away_or_put_over_blank_lines(tmp_path, monkeypatch, synced, edit, expected):
    """Review (#1258): a decorator written, or taken away, in the place of blank lines, whichever
    side of the diff the graph holds."""
    r, commit, report = _behind(tmp_path, synced=synced)
    (r / "m.py").write_text(_edited(synced, edit))
    assert _names(report()) == expected
    commit()
    assert _names(report("HEAD~1", "HEAD")) == expected  # the graph at the old side
    commit.sync()
    assert _names(report("HEAD~1", "HEAD")) == expected  # and at the new side


def test_impact_of_diff_reads_the_commit_of_the_last_sync(tmp_path, monkeypatch):
    """Review (#1258): a commit's sync leaves the `base_commit` and `dirty_paths` of an earlier
    folder's sync, and the lines were translated to that older version."""
    r, commit, report = _behind(tmp_path, dirty=_SYNCED + "# edited\n")
    (r / "m.py").write_text("# note\n" * 5 + _SYNCED)
    commit()
    commit.sync()
    (r / "m.py").write_text("# note\n" * 12 + _edited(_SYNCED, ("return Box()", "return Box")))
    got = report()
    assert _names(got) == ["last"]
    assert not any("auryn sync" in f for f in got["flags"])


def test_impact_of_diff_tells_an_indexed_file_from_an_unmapped_one(tmp_path, monkeypatch):
    r, _commit, report = _behind(tmp_path)
    (r / "m.py").write_text(_SYNCED + "\n\ndef new():\n    return 5\n")
    got = report()
    assert (got["unmapped_files"], got["no_symbol_files"]) == ([], ["m.py"])
    assert "new code" in got["flags"][0]


def test_impact_of_diff_says_when_the_synced_version_is_gone(tmp_path, monkeypatch):
    """A file synced with uncommitted edits is in no commit. While it stays as synced its lines are
    the graph's; edited again, the report says its symbols may be wrong."""
    dirty = "# note\n" * 9 + _SYNCED
    r, _commit, report = _behind(tmp_path, dirty=dirty.replace("return 1", "return 10"))
    got = report()
    assert _names(got) == ["one"] and not any("auryn sync" in f for f in got["flags"])

    (r / "m.py").write_text("# note\n" * 9 + dirty.replace("return 1", "return 11"))
    assert any("m.py changed since the graph was synced" in f for f in report()["flags"])


@pytest.mark.parametrize("files", [
    {"a.rb": "class Store\n  def a\n    1\n  end\nend\n",  # a Ruby class reopened in b.rb
     "b.rb": "class Store\n  def b\n    2\n  end\nend\n"},
    {"a.swift": "struct Store {\n  func a() -> Int {\n    return 1\n  }\n}\n",  # a Swift extension in b.swift
     "b.swift": "extension Store {\n  func b() -> Int {\n    return 2\n  }\n}\n"},
], ids=["ruby-reopened-class", "swift-extension"])
def test_impact_of_diff_maps_a_member_to_the_file_declaring_it(tmp_path, files):
    """Review (#816): a member declared in another file than its type (a reopened Ruby class, a
    Swift extension) hung off the type alone, so its lines were read against the type's file: a
    change in `a.<ext>` selected `b` too, and a change in `b.<ext>` mapped nothing. Each member
    carries the file it is declared in."""
    g = _ingested(tmp_path, files)
    a_file, b_file = sorted(files)
    assert [s["name"] for s in impact_of_diff(g, {a_file: [(3, 3)]})["changed_symbols"]] == ["a"]
    assert [s["name"] for s in impact_of_diff(g, {b_file: [(3, 3)]})["changed_symbols"]] == ["b"]


@pytest.mark.parametrize("line", [3, 4], ids=["header", "promoted-property"])
def test_impact_of_diff_keeps_a_kotlin_class_for_its_primary_constructor(tmp_path, line):
    """Review (#816): a Kotlin primary constructor's span is the class header, and its `val`s are
    the class's properties. A change there (the class's visibility, a property's type) fell inside
    the constructor's span, so the class was dropped and whoever uses it -- `find`, which takes a
    `User` -- went unreported. A change inside a method body is still the method's alone."""
    g = _ingested(tmp_path, {"User.kt": (
        "package demo\n"
        "\n"
        "data class User(\n"
        "    val id: Int,\n"
        ") {\n"
        "    fun label(): String {\n"
        "        return id.toString()\n"
        "    }\n"
        "}\n"
        "\n"
        "fun find(u: User): Int {\n"
        "    return u.id\n"
        "}\n"
    )})
    report = impact_of_diff(g, {"User.kt": [(line, line)]})
    assert "Class" in {s["kind"] for s in report["changed_symbols"]}
    assert "find" in {a["name"] for a in report["impact"]["affected"]}
    in_body = impact_of_diff(g, {"User.kt": [(7, 7)]})
    assert [(s["name"], s["kind"]) for s in in_body["changed_symbols"]] == [("label", "Method")]


def test_impact_of_diff_finds_a_changed_kotlin_top_level_function(tmp_path):
    """It is in no type, and nothing ties its package to a file: only its own DEFINED_IN edge says which file
    it is in."""
    g = _ingested(tmp_path, {"Text.kt": "package demo\n\nfun trimmed(s: String): String {\n    return s\n}\n"})
    changed = impact_of_diff(g, {"Text.kt": [(4, 4)]})["changed_symbols"]
    assert [(s["name"], s["kind"]) for s in changed] == [("trimmed", "Function")]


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


def test_impact_of_diff_maps_a_roslyn_method_by_its_own_file(tmp_path):
    """Review (#816): Roslyn names a symbol's file `file`, not `file_path`, so a method of a
    partial C# class was taken as file-less: read against the class's file, a change in `A.cs`
    selected `b` from `B.cs` (and dropped the class), and a change in `B.cs` mapped nothing."""
    g = _seeded(tmp_path, (
        "CREATE (fa:File {id:'csharp://shop/file/A.cs', path:'A.cs'}), (fb:File {id:'csharp://shop/file/B.cs', path:'B.cs'}),"
        "(cls:Class {id:'csharp://shop/Store', name:'Store', file:'A.cs', line_start:1, line_end:10}),"
        "(a:Method {id:'csharp://shop/Store.a()', name:'a', file:'A.cs', line_start:3, line_end:5}),"
        "(b:Method {id:'csharp://shop/Store.b()', name:'b', file:'B.cs', line_start:3, line_end:5}) "
        "CREATE (cls)-[:DEFINED_IN]->(fa), (cls)-[:HAS_METHOD]->(a), (cls)-[:HAS_METHOD]->(b)"
    ))
    assert [s["name"] for s in symbols_in_ranges(g, {"A.cs": [(4, 4)]})[0]] == ["a"]
    assert [s["name"] for s in symbols_in_ranges(g, {"B.cs": [(4, 4)]})[0]] == ["b"]


def test_impact_of_diff_reads_a_reopened_classs_fields_in_their_own_file(tmp_path):
    """Review (#816): a field of a reopened Ruby class declared in `b.rb` was compared with the
    spans of `a.rb`'s methods, so an edit inside `a` kept `Store` too and reported its users."""
    g = _ingested(tmp_path, {
        "a.rb": "class Store\n  def a\n    1\n  end\nend\n",
        "b.rb": "class Store\n\n  attr_reader :x\nend\n",
    })
    assert [s["name"] for s in impact_of_diff(g, {"a.rb": [(3, 3)]})["changed_symbols"]] == ["a"]


def test_endpoint_names_prefers_a_declared_route_across_handlers():
    """Review (#816): declared-over-stitched priority held only within one handler, so a stitched
    `GET /{param}/widgets/list` of one handler, read first, named the route another handler
    declares as `GET /{tenant}/widgets/list`. A stitched route nobody declares is still kept."""
    from auryn.core.impact import _endpoint_names

    rows = [
        ("h1", "extern://http/GET:/{param}/widgets/list", "GET /{param}/widgets/list", "http-stitch"),
        ("h3", "extern://http/GET:/legacy", "GET /legacy", "http-stitch"),
        ("h2", "csapi://shop#GET:/{tenant}/widgets/list", "GET /{tenant}/widgets/list", None),
    ]
    assert _endpoint_names(rows) == ["GET /legacy", "GET /{tenant}/widgets/list"]


class _CantLiftCap:
    """A graph whose connection may not change the server's config (a read-only ACL user)."""

    def __init__(self, g):
        self._g = g
        self._graph = self

    def __getattr__(self, name):
        return getattr(self._g, name)

    def execute_command(self, *args):
        if args[:2] == ("GRAPH.CONFIG", "SET"):
            from redis.exceptions import ResponseError
            raise ResponseError("NOPERM this user has no permissions to run the 'graph.config' command")
        return self._g.execute_command(*args)


def _seed_fan_in(graph, n):
    graph.query(
        "CREATE (:Function:Entity {id: 'p://p/core.hub', name: 'hub', file_path: 'p/core.py', line_start: 1, line_end: 5})")
    graph.query(
        "MATCH (h:Entity {id: 'p://p/core.hub'}) UNWIND range(1, $n) AS i "
        "CREATE (:Function:Entity {id: 'p://p/use.c' + toString(i), name: 'c' + toString(i)})-[:CALLS]->(h)",
        {"n": n})


def test_impact_lifts_the_server_result_cap(graph):
    # a restart puts RESULTSET_SIZE's default back: one hop's callers past it were dropped without a word
    _seed_fan_in(graph, 7)
    graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", 3)
    try:
        report = impact_of_diff(graph, {"p/core.py": [(2, 3)]}, limit=0)
    finally:
        graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", -1)
    assert report["impact"]["total_affected"] == 7 and "server_capped" not in report


def test_impact_reports_a_server_cap_it_cannot_lift(graph):
    _seed_fan_in(graph, 7)
    graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", 3)
    try:
        report = impact_of_diff(_CantLiftCap(graph), {"p/core.py": [(2, 3)]}, limit=0)
    finally:
        graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", -1)
    assert report["server_capped"] is True and report["truncated"] is True
    assert any("RESULTSET_SIZE" in f and "incomplete" in f for f in report["flags"])


def test_impact_watches_the_diff_mapping_reads_for_the_cap(graph):
    # a file with more symbols than the cap: the mapping read is cut, so changed roots go missing
    graph.query(
        "UNWIND range(1, 5) AS i CREATE (:Function:Entity {id: 'p://p/core.f' + toString(i), "
        "name: 'f' + toString(i), file_path: 'p/core.py', line_start: i * 10, line_end: i * 10 + 5})")
    graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", 3)
    try:
        report = impact_of_diff(_CantLiftCap(graph), {"p/core.py": [(1, 100)]}, limit=0)
    finally:
        graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", -1)
    assert report["server_capped"] is True and report["truncated"] is True
    assert any("RESULTSET_SIZE" in f for f in report["flags"])


def test_fail_on_refuses_to_pass_a_server_capped_report(monkeypatch, tmp_path):
    """Copilot #1015: a read-only connection that can't lift the cap must not let `--fail-on` pass on
    an incomplete blast radius."""
    from click.testing import CliRunner

    import auryn.cli as cli_mod
    from auryn.core import impact as impact_mod

    capped = {"impact": {"total_affected": 0, "cross_service_consumers": [], "api_endpoints_reached": []},
              "server_capped": True, "truncated": True, "flags": []}
    monkeypatch.setattr(impact_mod, "git_toplevel", lambda p: str(tmp_path))
    monkeypatch.setattr(impact_mod, "git_diff", lambda *a, **k: "diff --git a/x.py b/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+x\n")
    monkeypatch.setattr(impact_mod, "impact_of_diff", lambda *a, **k: capped)
    monkeypatch.setattr(cli_mod, "_render_impact", lambda r: None)
    from unittest.mock import MagicMock

    client = MagicMock()
    client.list_graphs.return_value = ["g"]
    monkeypatch.setattr(cli_mod, "connect_client", lambda *a, **k: client)
    monkeypatch.setattr(cli_mod, "_resolve_connection", lambda *a, **k: object())
    res = CliRunner().invoke(cli_mod.cli, ["impact", "--path", str(tmp_path), "--graph-name", "g", "--fail-on", "endpoint"])
    assert res.exit_code == 2, res.output
    assert "incomplete" in res.output


def test_fail_on_refuses_to_pass_a_report_with_stale_files(monkeypatch, tmp_path):
    """CodeRabbit (#1258): a file whose synced version is unknown may hide changed symbols, so
    `--fail-on` must not pass on it, as for a server-capped report."""
    from unittest.mock import MagicMock

    import auryn.cli as cli_mod

    stale = {"changed_symbols": [], "stale_files": ["m.py"], "flags": [],
             "impact": {"total_affected": 0, "cross_service_consumers": [], "api_endpoints_reached": []}}
    monkeypatch.setattr(impact_mod, "git_toplevel", lambda p: str(tmp_path))
    monkeypatch.setattr(impact_mod, "git_diff", lambda *a, **k: "diff --git a/m.py b/m.py\n+++ b/m.py\n@@ -1 +1 @@\n+x\n")
    monkeypatch.setattr(impact_mod, "impact_of_diff", lambda *a, **k: stale)
    monkeypatch.setattr(cli_mod, "_render_impact", lambda r: None)
    client = MagicMock()
    client.list_graphs.return_value = ["g"]
    monkeypatch.setattr(cli_mod, "connect_client", lambda *a, **k: client)
    monkeypatch.setattr(cli_mod, "_resolve_connection", lambda *a, **k: object())
    args = ["impact", "--path", str(tmp_path), "--graph-name", "g"]
    res = CliRunner().invoke(cli_mod.cli, [*args, "--fail-on", "any"])
    assert res.exit_code == 2, res.output
    assert "m.py" in res.output and "auryn sync" in res.output
    assert CliRunner().invoke(cli_mod.cli, args).exit_code == 0  # no gate, no failure


def test_render_impact_lists_the_files_without_a_changed_symbol_beside_the_others(capsys):
    """Review (#1258): they were printed only when no symbol changed anywhere."""
    from auryn.cli import _render_impact

    report = {"changed_symbols": [{"id": "p/a", "name": "alpha", "kind": "Function"}], "unmapped_files": [],
              "no_symbol_files": ["imports.py"], "flags": [],
              "impact": {"total_affected": 0, "tests_covering": [], "tests_covering_measured": [],
                         "tests_covering_by_symbol": {}}}
    _render_impact(report)
    assert "only imports, comments or new code changed in: imports.py" in capsys.readouterr().out


def test_a_source_file_that_became_a_pipe_is_not_read(tmp_path):
    # Review (#1258): reading a pipe, or a link to /dev/zero, never ends
    os.mkfifo(tmp_path / "pipe.py")
    (tmp_path / "link.py").symlink_to("/dev/zero")
    (tmp_path / "a.py").write_text("x = 1\n")
    assert impact_mod._file_lines(str(tmp_path), None, "pipe.py") == []
    assert impact_mod._file_lines(str(tmp_path), None, "link.py") == []
    assert impact_mod._file_lines(str(tmp_path), None, "a.py") == ["x = 1", ""]
    # CodeRabbit (#1258): nor is a file out of the folder that a link names
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    outside.write_text("secret = 1\n")
    (tmp_path / "out.py").symlink_to(outside)
    (tmp_path / "in.py").symlink_to(tmp_path / "a.py")
    assert impact_mod._file_lines(str(tmp_path), None, "out.py") == []
    assert impact_mod._file_lines(str(tmp_path), None, "in.py") == ["x = 1", ""]


def test_impact_of_diff_reads_a_removal_in_a_renamed_file(tmp_path, monkeypatch):
    """CodeRabbit (#1258): the old side of a renamed file was read at its new path, where it isn't,
    so a line removed inside a function that stayed named nothing once the graph held the new side."""
    synced = _SYNCED.replace("    return one()\n", "    x = 1\n    return one()\n")
    r, commit, report = _behind(tmp_path, synced=synced)
    (r / "m.py").unlink()
    (r / "n.py").write_text(_SYNCED)
    commit()
    commit.sync()
    assert _names(report("HEAD~1", "HEAD")) == ["two"]


@pytest.mark.parametrize("edit, expected", [
    (('    return 1\n', '    return """a\n\nb"""\n'), ["one"]),
    (('    return """a\n\nb"""\n', '    return """a\n  \nb"""\n'), ["one"]),
    (('    return """a\n\nb"""\n', '    return """a\nb"""\n'), ["one"]),
    (('\n\ndef two', '\n\n\ndef two'), []),
], ids=["string-grows", "blank-line-of-a-string-edited", "blank-line-of-a-string-removed", "blank-line-between-functions"])
def test_impact_of_diff_reads_a_blank_line_inside_a_function(tmp_path, monkeypatch, edit, expected):
    """CodeRabbit (#1258): a changed line holding only whitespace was dropped, though in a string it
    changes the value. It belongs to what holds the lines around it."""
    synced = _SYNCED if edit[0] == '    return 1\n' else _edited(_SYNCED, ('    return 1\n', '    return """a\n\nb"""\n'))
    r, commit, report = _behind(tmp_path, synced=synced)
    (r / "m.py").write_text(_edited(synced, edit))
    assert _names(report()) == expected
    commit()
    commit.sync()
    assert _names(report("HEAD~1", "HEAD")) == expected  # the graph at the new side


def test_a_file_without_line_spans_stays_unmapped(tmp_path):
    """CodeRabbit (#1258): a file the graph holds with no symbol line spans (C# indexed without
    Roslyn) went to `no_symbol_files`, as if nothing changed in it, instead of `unmapped_files`."""
    g = _seeded(tmp_path, "CREATE (:File {id:'cs://shop/file/Svc.cs', path:'Svc.cs'})"
                          "-[:DEFINES]->(:Class {id:'cs://shop/Svc', name:'Svc'})")
    report = impact_of_diff(g, {"Svc.cs": [(3, 3)]})
    assert (report["unmapped_files"], report["no_symbol_files"]) == (["Svc.cs"], [])


@pytest.mark.parametrize("old, new, path, at", [
    # a statement added below a one-line function, indented: not the function's
    ("function a() { return 0; }\n\nfunction b() {\n  return limit;\n}\n",
     "// c\nfunction a() { return 0; }\n  limit = 2;\n\nfunction b() {\n  return limit;\n}\n", "a.js", (2, 2)),
    # comments after the closing brace
    ("class A {\n    int one() { return 1; } /* end */ // note\n    int v;\n}\n",
     "// c\nclass A {\n    int one() { return 1; } /* end */ // note\n    {\n        v = 2;\n    }\n    int v;\n}\n",
     "A.java", (3, 3)),
    # a string with `//` in it before the brace
    ("class A {\n    String one() { return \"https://x\"; }\n    int v;\n}\n",
     "// c\nclass A {\n    String one() { return \"https://x\"; }\n    {\n        v = 2;\n    }\n    int v;\n}\n",
     "A.java", (3, 3)),
    # its closing line rewritten, a statement added below it
    ("function a() {\n  return 0;\n} // old\n\nfunction b() {\n  return limit;\n}\n",
     "// c\nfunction a() {\n  return 0;\n} // updated\n  limit = 2;\n\nfunction b() {\n  return limit;\n}\n", "a.js", (2, 4)),
])
def test_a_brace_delimited_function_ends_at_its_closing_brace(tmp_path, old, new, path, at):
    (tmp_path / "a").write_text(old)
    (tmp_path / "b").write_text(new)
    diff = subprocess.run(["git", "diff", "--no-index", "-U0", str(tmp_path / "a"), str(tmp_path / "b")],
                          capture_output=True, text=True).stdout
    hunks = next(iter(impact_mod._hunks(diff).values()))
    lo = 1 if path.endswith(".js") else 2
    assert impact_mod._Side(new.split("\n"), hunks, path, {lo}).place(lo, lo) == at


def test_projects_distinguishes_sha256_commit_from_directory_hash(tmp_path):
    sha64 = "a" * 64
    tree64 = "b" * 64
    g = _seeded(
        tmp_path,
        f"CREATE (:Project {{id:'python://git256', name:'git256', commit_sha:'{sha64}', _commit_kind:'commit', base_commit:'old'}})"
        f" CREATE (:Project {{id:'python://dir256', name:'dir256', commit_sha:'{tree64}', _commit_kind:'tree', base_commit:'base1', dirty_paths:'[\"a.py\"]'}})"
        f" CREATE (:Project {{id:'python://legacy', name:'legacy', commit_sha:'{tree64}', base_commit:'base2'}})",
    )
    projects = impact_mod._projects(g)
    assert projects["python://git256"].commit == sha64
    assert projects["python://git256"].dirty == frozenset()
    assert projects["python://dir256"].commit == "base1"
    assert projects["python://dir256"].dirty == frozenset({"a.py"})
    assert projects["python://legacy"].commit == "base2"


def test_ingest_stamps_commit_kind_for_sha256_repo_and_directory(tmp_path):
    from auryn.cli import _graph_at
    from auryn.core import ingest
    from auryn.core.graph_client import GraphWriter

    repo_dir = tmp_path / "sha256_app"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "--object-format=sha256", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Ada"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "ada@example.org"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("def run():\n    return 1\n")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    sha1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True).stdout.strip()
    assert len(sha1) == 64

    git_db = tmp_path / "git"
    git_db.mkdir()
    g_git = _seeded(git_db, "RETURN 1")
    ingest.ingest_repository(GraphWriter(g_git), str(repo_dir), project_name="sha256_app", cache_root=tmp_path / "cache", deep="off", embed="off")
    assert g_git.ro_query("MATCH (p:Project) RETURN p._commit_kind").result_set == [["commit"]]
    assert next(iter(impact_mod._projects(g_git).values())).commit == sha1
    assert _graph_at(g_git, "sha256_app", sha1)
    assert not _graph_at(g_git, "sha256_app", "0" * 64)

    # A resync that changes nothing writes no `_commit_kind` (it reads first).
    writer = GraphWriter(g_git)
    writes = []
    real_query = writer.query
    writer.query = lambda cypher, params=None: (writes.append(cypher), real_query(cypher, params))[1]
    ingest.ingest_repository(writer, str(repo_dir), project_name="sha256_app", cache_root=tmp_path / "cache", deep="off", embed="off")
    assert not [w for w in writes if "_commit_kind" in w]

    plain_dir = tmp_path / "plain_app"
    plain_dir.mkdir()
    (plain_dir / "app.py").write_text("def run():\n    return 2\n")
    dir_db = tmp_path / "dir"
    dir_db.mkdir()
    g_dir = _seeded(dir_db, "RETURN 1")
    ingest.ingest_directory(GraphWriter(g_dir), str(plain_dir), project_name="plain_app", cache_root=tmp_path / "cache2", deep="off", embed="off")
    assert g_dir.ro_query("MATCH (p:Project) RETURN p._commit_kind").result_set == [["tree"]]
    assert next(iter(impact_mod._projects(g_dir).values())).commit is None
    assert _graph_at(g_dir, "plain_app", "0" * 64)


def test_a_sha1_commit_records_no_commit_kind():
    """A 40-character id is a SHA-1 commit by its length alone: nothing is read or written for it."""
    from auryn.core.parser_version import record_commit_kind

    calls = []

    class Writer:
        def ro_query(self, *a):
            calls.append(a)

        query = ro_query

    record_commit_kind(Writer(), ["python://x"], "a" * 40, "commit")
    assert calls == []  # (asserted here: record_commit_kind swallows its writer's errors)
    assert impact_mod.is_commit_sha("a" * 40, None) and not impact_mod.is_commit_sha("a" * 64, None)
    assert impact_mod.is_commit_sha("a" * 64, "commit") and not impact_mod.is_commit_sha("a" * 64, "tree")
