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


def test_a_fixture_made_a_test_is_selected_before_the_graph_syncs(project):
    """The graph still has the decorator the change removed: the new side's source says it's a test."""
    root, repo, base, graph = project
    f = root / "tests/test_fixture_named.py"
    f.write_text(f.read_text().replace("@pytest.fixture()\ndef test_data():\n    return 2",
                                       "def test_data():\n    assert mod.helper() == 1"))
    head = _commit(repo, "change")  # (not ingested: the graph holds the old side)
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    selected = set(json.loads(res.stdout)["tests"])
    assert "tests/test_fixture_named.py::test_data" in selected, selected


def _fixtures(source):
    import ast
    return test_impact._pytest_fixture_names(ast.parse(textwrap.dedent(source)))


def test_only_pytest_fixture_decorators_count():
    assert _fixtures("""
        import pytest
        import pytest as pt
        import pytest_asyncio
        import _pytest.fixtures

        @pytest.fixture
        def test_a(): ...

        @pytest.fixture(scope="module")
        def test_b(): ...

        @pt.fixture
        def test_c(): ...

        @pytest_asyncio.fixture
        async def test_d(): ...

        @_pytest.fixtures.fixture
        def test_e(): ...

        @pytest.mark.slow
        @pytest.fixture()
        def test_f(): ...

        class TestK:
            @pytest.fixture
            def test_g(self): ...

            def test_real(self): ...

        @pytest.mark.usefixtures("db")
        def test_h(): ...

        @pytest.mark.parametrize("x", [1])
        def test_i(x): ...
    """) == {"test_a", "test_b", "test_c", "test_d", "test_e", "test_f", "TestK.test_g"}
    # pytest's `fixture` imported by name, under its own name or another
    assert _fixtures("""
        from pytest import fixture
        from pytest import fixture as fx
        from pytest_asyncio import fixture as afx

        @fixture
        def test_a(): ...

        @fx()
        def test_b(): ...

        @afx
        def test_c(): ...
    """) == {"test_a", "test_b", "test_c"}


def test_another_librarys_fixture_leaves_a_test_a_test():
    assert _fixtures("""
        from app import fixture
        import app

        @fixture
        def test_a(): ...

        @app.fixture
        def test_b(): ...
    """) == set()
    # a name the module binds to pytest's and to something else: not surely pytest's
    assert _fixtures("""
        from pytest import fixture

        fixture = lambda f: f

        @fixture
        def test_a(): ...
    """) == set()
    # defined twice, a fixture on one branch only: a test on the other
    assert _fixtures("""
        import pytest

        if SLOW:
            @pytest.fixture
            def test_a(): ...
        else:
            def test_a(): ...
    """) == set()
    # rebound in a class body, by a match pattern, in an except clause, by a function's `global`, by
    # assigning to it (also in a function's header), by binding it to two of pytest's, or maybe by a star import: not surely pytest's
    for source in ["""
        from pytest import fixture

        class TestK:
            from app import fixture

            @fixture
            def test_a(self): ...
    """, """
        from pytest import fixture

        match (lambda fn: fn):
            case fixture:
                @fixture
                def test_a(): ...
    """, """
        from pytest import fixture

        try:
            pass
        except Exception as fixture:
            pass

        @fixture
        def test_a(): ...
    """, """
        import pytest

        def setup():
            global pytest
            pytest = object()

        @pytest.fixture
        def test_a(): ...
    """, """
        import pytest

        pytest.fixture = lambda f: f

        @pytest.fixture
        def test_a(): ...
    """, """
        from pytest import fixture

        def helper(value=(fixture := lambda fn: fn)):
            pass

        @fixture
        def test_a(): ...
    """, """
        import pytest as deco
        from pytest import mark as deco

        @deco.fixture
        def test_a(): ...
    """, """
        from pytest import fixture
        from app import *

        @fixture
        def test_a(): ...
    """]:
        assert _fixtures(source) == set(), source
