"""A pytest fixture whose name starts with test is not selected as a test (FalkorDB/Auryn#1444)."""

from __future__ import annotations

import json
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter


def _commit(repo, msg):
    repo.git.add(A=True)
    return repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com")).hexsha


@pytest.fixture
def project(tmp_path, monkeypatch, graph):
    root = tmp_path / "proj"
    files = {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "",
        "pkg/mod.py": "VALUE = 1\n\n\ndef helper():\n    return VALUE\n",
        "tests/__init__.py": "",
        "tests/test_fixture_named.py": textwrap.dedent("""\
            import pytest
            from pkg import mod

            CONST = 1

            @pytest.fixture
            def tests_for():
                return mod.helper()

            @pytest.fixture()
            def test_data():
                return 2

            def test_uses_fixture(tests_for):
                assert tests_for == 1
        """),
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T")
        cw.set_value("user", "email", "t@example.com")
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root), unmark=True)
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, repo, base, graph


def test_fixture_named_like_a_test_is_not_selected(project):
    root, repo, base, graph = project
    f = root / "tests/test_fixture_named.py"
    f.write_text(f.read_text().replace("CONST = 1", "CONST = 2"))
    head = _commit(repo, "change")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout)
    selected = set(sel["tests"])
    assert "tests/test_fixture_named.py::test_uses_fixture" in selected, sel
    assert "tests/test_fixture_named.py::tests_for" not in selected, sel
    assert "tests/test_fixture_named.py::test_data" not in selected, sel



def test_new_fixture_named_like_a_test_is_not_selected(project):
    """A fixture the change adds, beside a new test using it: the test is selected, the fixture isn't."""
    root, repo, base, graph = project
    f = root / "tests/test_fixture_named.py"
    f.write_text(f.read_text() + textwrap.dedent("""

        @pytest.fixture
        def test_added_data():
            return 3

        def test_uses_added(test_added_data):
            assert test_added_data == 3
    """))
    head = _commit(repo, "change")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    selected = set(json.loads(res.stdout)["tests"])
    assert "tests/test_fixture_named.py::test_uses_added" in selected, selected
    assert "tests/test_fixture_named.py::test_added_data" not in selected, selected

@pytest.mark.parametrize(("decorators", "fixture"), [
    (["pytest.fixture"], True),
    (["pytest.fixture(scope='module')"], True),
    (["fixture"], True),
    (["pytest_asyncio.fixture"], True),
    (["pytest.mark.slow", "pytest.fixture()"], True),
    # another library's `fixture` may leave a test a test: it must still be selected
    (["app.fixture"], False),
    (["pytest.mark.usefixtures('db')"], False),
    (["pytest.mark.parametrize('x', [1])"], False),
    ([], False),
    (None, False),
])
def test_only_pytest_fixture_decorators_count(decorators, fixture):
    assert test_impact._pytest_fixture(decorators) is fixture
