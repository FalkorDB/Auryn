"""A file the change renames or moves without an edit has no changed line, so it selected nothing, and a test
running code that still imports its old name was missed. It runs every test, but for documentation (none) and
a test file no other file imports (its own tests)."""

from __future__ import annotations

import json

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

ACTOR = git.Actor("T", "t@example.com")
KIT = "def one():\n    return 1\n"
PY = {
    "src/pkg/__init__.py": "",
    "src/pkg/kit/__init__.py": "",
    "src/pkg/kit/first.py": KIT,
    "src/pkg/lib/__init__.py": "",
    "src/pkg/lib/first.py": "def two():\n    return 2\n",
    "src/pkg/user.py": "from pkg.kit.first import one\n\n\ndef use():\n    return one()\n",
    "src/pkg/else_.py": "from pkg.lib.first import two\n\n\ndef other():\n    return two()\n",
    "tests/test_user.py": "from pkg.user import use\n\n\ndef test_use():\n    assert use() == 1\n",
    "tests/test_else.py": "from pkg.else_ import other\n\n\ndef test_else():\n    assert other() == 2\n",
}
# (what ran in each test: whole files, by the line of each function's body)
RAN = {"tests/test_user.py::test_use": {"src/pkg/user.py": {5}, "src/pkg/kit/first.py": {2}, "tests/test_user.py": {5}},
       "tests/test_else.py::test_else": {"src/pkg/else_.py": {5}, "src/pkg/lib/first.py": {2}, "tests/test_else.py": {5}}}
USE, ELSE = RAN


@pytest.fixture
def select(graph, tmp_path, monkeypatch):
    """The selection for moving `moves` ({old: new}) and writing `edits`, in a project recorded as `ran`."""
    def run(moves, edits=None, files=PY, ran=RAN, synced=True):
        root = tmp_path / "r"
        repo = git.Repo.init(str(root), initial_branch="main")

        def commit(texts):
            for rel, text in texts.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            repo.git.add(A=True)
            return repo.index.commit("c", author=ACTOR, committer=ACTOR).hexsha

        def sync(sha):
            ingest.ingest_repository(GraphWriter(graph), str(root), ref=sha, project_name="r", deep="off", embed="off")
        base = commit(files)
        sync(base)
        test_impact.mark_tests(graph, list(ran), str(root))
        test_impact.ingest_coverage(graph, ran, complete=True)
        for old, new in moves.items():
            (root / new).parent.mkdir(parents=True, exist_ok=True)
            (root / old).rename(root / new)
        head = commit(edits or {})
        if synced:
            sync(head)
        monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        assert res.exit_code in (0, 3), (res.output, repr(res.exception))
        return json.JSONDecoder().raw_decode(res.stdout[res.stdout.index("{"):])[0]
    return run


GO = {
    "go.mod": "module example.com/r\n\ngo 1.22\n",
    "kit/first.go": "package kit\n\nfunc One() int {\n\treturn 1\n}\n",
    "kit/first_test.go": 'package kit\n\nimport "testing"\n\nfunc TestOne(t *testing.T) {\n\tif One() != 1 {\n\t\tt.Fatal()\n\t}\n}\n',
    "other/other_test.go": 'package other\n\nimport "testing"\n\nfunc TestOther(t *testing.T) {\n\tt.Log("two")\n}\n',
}
GO_RAN = {"kit::TestOne": {"kit/first.go": {4}, "kit/first_test.go": {6}}, "other::TestOther": {"other/other_test.go": {6}}}
CONFIG = {**PY, "plugins.toml": 'load = ["pkg.kit.first"]\n', "tests/conftest.py": "A = 1\n"}
synced_or_not = pytest.mark.parametrize("synced", [True, False], ids=["synced", "unsynced"])


@synced_or_not
@pytest.mark.parametrize("old, new, files, ran", [
    ("src/pkg/kit/first.py", "src/pkg/kit/moved.py", PY, RAN), ("kit/first.go", "lib/first.go", GO, GO_RAN),
    ("plugins.toml", "conf/plugins.toml", CONFIG, RAN), ("tests/conftest.py", "tests/unit/conftest.py", CONFIG, RAN),
], ids=["python", "go", "config", "conftest"])
def test_a_file_moved_without_an_edit_runs_every_test(select, old, new, files, ran, synced):
    assert select({old: new}, files=files, ran=ran, synced=synced)["run_all"] == [f"{new} (moved from {old})"]


@pytest.mark.parametrize("new", ["docs/start.md", "src/pkg/kit/guide.md"])
def test_moved_documentation_runs_no_test(select, new):
    files = {**PY, "docs/guide.md": "# Guide\n\nIt has one page.\n"}
    sel = select({"docs/guide.md": new}, files=files)
    assert not sel["tests"] and not sel["run_all"], sel


def test_moved_documentation_adds_nothing_to_another_change(select):
    files = {**PY, "docs/guide.md": "# Guide\n\nIt has one page.\n"}
    sel = select({"docs/guide.md": "docs/start.md"}, {"src/pkg/user.py": PY["src/pkg/user.py"].replace("one()\n", "one() + 0\n")}, files)
    assert set(sel["tests"]) == {USE} and not sel["run_all"], sel


@synced_or_not
@pytest.mark.parametrize("old, new, files, ran, test", [
    ("tests/test_user.py", "tests/unit/test_used.py", PY, RAN, "tests/unit/test_used.py::test_use"),
    ("kit/first_test.go", "kit/one_test.go", GO, GO_RAN, "kit::TestOne"),
], ids=["python", "go"])
def test_a_moved_test_file_runs_its_own_tests(select, old, new, files, ran, test, synced):
    sel = select({old: new}, files=files, ran=ran, synced=synced)
    assert set(sel["tests"]) == {test} and not sel["run_all"] or sel["run_all"] and old.endswith(".go") and not synced, sel


@synced_or_not
def test_a_moved_test_file_another_file_imports_runs_every_test(select, synced):
    files = {**PY, "tests/__init__.py": "", "tests/test_more.py": "from tests.test_user import test_use as again\n\n\ndef test_more():\n    again()\n"}
    assert select({"tests/test_user.py": "tests/test_used.py"}, files=files, synced=synced)["run_all"]


@synced_or_not
@pytest.mark.parametrize("moves, files", [
    ({"test_user.py": "test_used.py"}, {"test_user.py": "def test_one():\n    pass\n", "test_more.py": "from test_user import test_one as again\n\n\ndef test_more():\n    again()\n"}),
    ({"web/kit.test.ts": "web/used.test.ts"}, {"web/kit.test.ts": "export const one = 1;\ntest('one', () => {});\n", "web/more.test.ts": "import { one } from './kit.test';\ntest('more', () => { one; });\n"}),
], ids=["python-at-the-root", "typescript"])
def test_other_moved_test_files_that_run_every_test(select, moves, files, synced):
    assert select(moves, files={**PY, **files}, synced=synced)["run_all"]


def test_the_files_a_diff_moves_without_an_edit():
    diff = ('diff --git a/x y.py b/z.py\nsimilarity index 100%\nrename from x y.py\nrename to z.py\n'
            'diff --git "a/\\303\\251.py" b/e.py\nsimilarity index 100%\nrename from "\\303\\251.py"\nrename to e.py\n'
            'diff --git a/a.py b/b.py\nsimilarity index 90%\nrename from a.py\nrename to b.py\n--- a/a.py\n+++ b/b.py\n@@ -1 +1 @@\n'
            '-similarity index 100%\n+rename from a\n')
    assert test_impact._only_moved(diff) == [("x y.py", "z.py"), ("é.py", "e.py")]
