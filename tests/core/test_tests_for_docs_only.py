"""A change to documentation alone can't change what a test runs: not even the tests that run on every
change (`UNCONDITIONAL`) are selected -- only those a runner's `always` patterns name."""
from __future__ import annotations

import json
import sys

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {
    "pkg/__init__.py": "", "pkg/a.py": "def f():\n    return 1\n",
    "README.md": "hi\n", "LICENSE.md": "hi\n", "docs/usage.rst": "hi\n", "docs/other.rst": "hi\n",
    "docs/conftest.py": "X = 1\n", "tests/data/page.md": "hi\n", "tests/__init__.py": "",
    "tests/test_a.py": (
        "import subprocess\nimport sys\n\nimport pytest\n\nfrom pkg.a import f\n\n\n"
        "def test_f():\n    assert f() == 1\n\n\n"
        "def test_child():  # isolated: its coverage can't be recorded\n"
        "    subprocess.run([sys.executable, '-I', '-c', 'print(1)'], check=True)\n\n\n"
        "@pytest.mark.skipif(True, reason='x')\ndef test_skipped():\n    f()\n"),
}
CHILD, SKIPPED = "tests/test_a.py::test_child", "tests/test_a.py::test_skipped"
EXAMPLES = ["docs/usage.rst::line:3,column:1", "docs/other.rst::line:3,column:1"]


@pytest.fixture
def project(graph, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    actor = git.Actor("T", "t@example.com")

    def commit(*changed):
        for rel in changed:
            (root / rel).write_text((root / rel).read_text() + "\nY = 2\n")
        repo.git.add(A=True)
        return repo.index.commit("c", author=actor, committer=actor).hexsha
    base = commit()
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out = test_collect.Collected()
    test_collect._pytest(str(root), test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1),
                         out, False, lambda m: None)
    assert not out.errors, out.errors
    test_impact.mark_tests(graph, out.listed, str(root))
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True, skipped_cases=out.skipped_cases,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    test_impact.set_coverage_commit(graph, base)
    test_impact._update_unknown_tests(graph, "proj", EXAMPLES, EXAMPLES)
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def select(base, *extra) -> set[str]:
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), *(["--base", base, "--head", "HEAD"] if base else []),
                                            "--json", *extra])
        assert res.exit_code in (0, 3), res.output
        doc = json.loads(res.stdout)
        return {"every test"} if doc["run_all"] else set(doc["tests"])
    select.root = root
    return base, commit, select


def test_a_change_to_documentation_alone_selects_nothing(project):
    base, commit, select = project
    commit("README.md", "LICENSE.md", "docs/usage.rst")
    assert select(base) == set()


@pytest.mark.parametrize("staged", [False, True])
def test_nor_does_one_not_committed_yet(project, staged):
    _, _, select = project
    (select.root / "README.md").write_text("more\n")
    if staged:
        git.Repo(select.root).git.add("README.md")
    assert select(None, *(["--staged"] if staged else [])) == set()


@pytest.mark.parametrize("commit_known", [None, "0" * 40])
def test_nor_does_one_with_the_coverages_commit_not_found(project, graph, commit_known):
    base, commit, select = project
    commit("README.md")
    test_impact.set_coverage_commit(graph, commit_known)
    assert select(base, "--own-changes") == set()


def test_what_the_project_says_always_runs_does(project):
    _, commit, select = project
    (select.root / ".auryn").mkdir()
    (select.root / ".auryn/tests.toml").write_text('[[runner]]\nname = "py"\nkind = "pytest"\nalways = ["docs/usage.rst"]\n')
    base = commit()
    commit("README.md")
    assert select(base, "--own-changes") == {EXAMPLES[0]}  # (the settings came after the recording)


@pytest.mark.parametrize("tests", ['tests = ["docs/*.rst"]\n', ""])
def test_but_not_those_of_a_document_the_change_deletes(project, tests):
    _, commit, select = project
    (select.root / ".auryn").mkdir()
    (select.root / ".auryn/tests.toml").write_text(
        '[[runner]]\nname = "py"\nkind = "pytest"\nalways = ["docs/*.rst"]\n' + tests)
    base = commit()
    git.Repo(select.root).git.rm("docs/usage.rst")
    git.Repo(select.root).index.commit("delete")
    assert select(base, "--own-changes") == {"docs/other.rst::line:3,column:1"}


def test_nor_those_of_one_it_only_renames(project):
    _, commit, select = project
    (select.root / ".auryn").mkdir()
    (select.root / ".auryn/tests.toml").write_text('[[runner]]\nname = "py"\nkind = "pytest"\ntests = ["docs/*.rst"]\n')
    base = commit()
    git.Repo(select.root).git.mv("docs/usage.rst", "docs/renamed.rst")
    git.Repo(select.root).index.commit("rename")
    assert EXAMPLES[0] not in select(base, "--own-changes")


def test_a_document_the_project_names_as_a_test_runs_when_it_changes(project, tmp_path):
    _, commit, select = project
    (select.root / ".auryn").mkdir()
    (select.root / ".auryn/tests.toml").write_text('[[runner]]\nname = "py"\nkind = "pytest"\ntests = ["docs/*.rst"]\n')
    base = commit()
    commit("docs/usage.rst")
    listing = tmp_path / "listed.txt"
    listing.write_text("\n".join([*EXAMPLES, "tests/test_a.py::test_child"]) + "\n")
    assert select(base, "--own-changes", "--test-list", str(listing)) == {EXAMPLES[0]}


def test_a_document_among_the_tests_is_their_data():
    assert test_impact.only_docs(["README.md", "docs/a.rst"])
    assert not any(test_impact.only_docs([p]) for p in ("tests/a.md", "web/__tests__/page.md", "a/fixtures/b.md"))


@pytest.mark.parametrize("other", ["pkg/a.py", "docs/conftest.py", "tests/data/page.md"])
def test_with_any_other_file_they_all_run(project, other):
    base, commit, select = project
    commit("README.md", other)
    got = select(base)
    assert got == {"every test"} or got >= {CHILD, SKIPPED, *EXAMPLES}


def test_the_bases_newer_code_is_not_the_documents(project):
    """--own-changes: the coverage is a commit behind, and that commit changed f."""
    _, commit, select = project
    behind = commit("pkg/a.py")
    commit("README.md")
    assert select(behind, "--own-changes") == set()
