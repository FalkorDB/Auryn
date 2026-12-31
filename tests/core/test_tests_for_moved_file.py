"""A file the change renames or moves without an edit has no changed line, so it selected nothing: a test
running unchanged code that still imports its old name, which is gone, was missed. It selects what deleting
its old path does, and what adding its new one does -- not every test, once its importers are updated."""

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


OLD = "src/pkg/kit/first.py"


@pytest.mark.parametrize("synced", [True, False], ids=["synced", "unsynced"])
@pytest.mark.parametrize("new", ["src/pkg/kit/moved.py", "src/pkg/core/first.py"], ids=["renamed", "other-folder"])
def test_a_moved_file_runs_the_tests_of_what_still_imports_its_old_name(select, new, synced):
    sel = select({OLD: new}, synced=synced)
    assert USE in sel["tests"] and not sel["run_all"], sel


def test_a_moved_file_leaves_out_who_imports_another_file_of_its_name(select):
    sel = select({OLD: "src/pkg/core/first.py"})
    assert set(sel["tests"]) == {USE} and not sel["run_all"], sel


@pytest.mark.parametrize("new", ["src/pkg/kit/moved.py", "src/pkg/core/first.py"], ids=["renamed", "other-folder"])
def test_a_move_with_its_importers_updated_does_not_run_every_test(select, new):
    module = new[len("src/"):-3].replace("/", ".")
    sel = select({OLD: new}, {"src/pkg/user.py": PY["src/pkg/user.py"].replace("pkg.kit.first", module)})
    assert USE in sel["tests"] and not sel["run_all"], sel


def test_code_loading_the_old_name_by_a_string_runs(select):
    loads = "import importlib\n\n\ndef use():\n    return importlib.import_module('pkg.kit.first').one()\n"
    sel = select({OLD: "src/pkg/kit/moved.py"}, files={**PY, "src/pkg/user.py": loads})
    assert USE in sel["tests"] and not sel["run_all"], sel


def test_a_listing_beside_an_import_of_another_file_of_its_name_runs(select):
    lists = ("import os\n\nfrom pkg.lib.first import two\n\n\ndef other():\n    return two() + 0 * len(os.listdir('src/pkg/core'))\n")
    sel = select({OLD: "src/pkg/core/first.py"}, {"src/pkg/user.py": PY["src/pkg/user.py"].replace("kit", "core")},
                 files={**PY, "src/pkg/core/__init__.py": "", "src/pkg/else_.py": lists},
                 ran={**RAN, ELSE: {**RAN[ELSE], "src/pkg/else_.py": {7}}})
    assert set(sel["tests"]) == {USE, ELSE} and not sel["run_all"], sel


TS = {"package.json": '{"name": "r"}\n',
      "src/kit/first.ts": "export function one() {\n  return 1;\n}\n",
      "src/kit/deep/user.ts": 'import { one } from "../first";\n\nexport function use() {\n  return one();\n}\n',
      "src/else.ts": "export function other() {\n  return 2;\n}\n",
      "test/user.test.ts": 'import { use } from "../src/kit/deep/user";\n\ntest("use", () => {\n  expect(use()).toBe(1);\n});\n',
      "test/else.test.ts": 'import { other } from "../src/else";\n\ntest("other", () => {\n  expect(other()).toBe(2);\n});\n'}
TS_RAN = {"test/user.test.ts": {"src/kit/deep/user.ts": {4}}, "test/else.test.ts": {"src/else.ts": {2}}}


def test_a_relative_import_need_not_name_the_folder(select):
    sel = select({"src/kit/first.ts": "src/lib/first.ts"}, files=TS, ran=TS_RAN)
    assert set(sel["tests"]) == {"test/user.test.ts"} and not sel["run_all"], sel


def test_a_folders_index_moved_with_its_folder(select):
    files = {**TS, "src/kit/first/index.ts": TS["src/kit/first.ts"]}
    del files["src/kit/first.ts"]
    sel = select({"src/kit/first/index.ts": "src/lib/first/index.ts"}, files=files, ran=TS_RAN)
    assert set(sel["tests"]) == {"test/user.test.ts"} and not sel["run_all"], sel


def test_a_test_importing_it_runs_though_no_coverage_holds_it(select):
    files = {**TS, "test/user.test.ts": 'import { one } from "../src/kit/first";\n\ntest("one", () => {\n  expect(one()).toBe(1);\n});\n'}
    sel = select({"src/kit/first.ts": "src/kit/moved.ts"}, files=files, ran={**TS_RAN, "test/user.test.ts": {"src/else.ts": {2}}})
    assert "test/user.test.ts" in sel["tests"] and not sel["run_all"], sel


def test_a_moved_runner_config_runs_its_folders_tests(select):
    files = {**TS, "vitest.config.ts": "export default {};\n"}
    sel = select({"vitest.config.ts": "tools/vitest.config.ts"}, files=files, ran=TS_RAN)
    assert sel["run_all"] or set(sel["tests"]) == set(TS_RAN), sel


def test_every_test_runs_when_a_config_still_names_the_old_file(select):
    sel = select({OLD: "src/pkg/kit/moved.py"}, files={**PY, "pytest.ini": "[pytest]\naddopts = -p pkg.kit.first\n"})
    assert any("pytest.ini" in r for r in sel["run_all"]), sel


def test_every_test_runs_when_a_config_still_names_a_moved_package(select):
    sel = select({"src/pkg/kit/__init__.py": "src/pkg/kits/__init__.py"}, files={**PY, "pytest.ini": "[pytest]\naddopts = -p pkg.kit\n",
                                                                               "src/pkg/kit/__init__.py": "X = 1\n"})
    assert any("pytest.ini" in r for r in sel["run_all"]), sel


def test_every_test_runs_when_a_config_still_names_a_moved_config(select):
    files = {**TS, "tsconfig.base.json": '{"compilerOptions": {}}\n', "tsconfig.json": '{"extends": "./tsconfig.base.json"}\n'}
    assert select({"tsconfig.base.json": "conf/tsconfig.base.json"}, files=files, ran=TS_RAN)["run_all"]


@pytest.mark.parametrize("name", ["pytest.ini", "pyproject.toml"])
def test_a_moved_settings_file_runs_its_folders_tests(select, name):
    text = {"pytest.ini": "[pytest]\nxfail_strict = true\n", "pyproject.toml": "[tool.pytest.ini_options]\nxfail_strict = true\n"}
    sel = select({name: "tools/" + name}, files={**PY, name: text[name]})
    assert sel["run_all"] or set(sel["tests"]) == {USE, ELSE}, sel


@pytest.mark.parametrize("synced", [True, False], ids=["synced", "unsynced"])
def test_a_moved_typescript_test_runs_by_its_new_path(select, synced):
    sel = select({"test/user.test.ts": "test/deep/user.test.ts"}, files=TS, ran=TS_RAN, synced=synced)
    assert set(sel["tests"]) == {"test/deep/user.test.ts"} and not sel["run_all"], sel


@pytest.mark.parametrize("synced", [True, False], ids=["synced", "unsynced"])
def test_a_moved_go_test_runs_by_its_new_package(select, synced):
    files = {"go.mod": "module example.com/r\n\ngo 1.22\n",
             "user/user.go": "package user\n\nfunc Use() int {\n\treturn 1\n}\n",
             "user/user_test.go": 'package user_test\n\nimport (\n\t"testing"\n\n\t"example.com/r/user"\n)\n\nfunc TestUse(t *testing.T) {\n'
                                  '\tif user.Use() != 1 {\n\t\tt.Fatal()\n\t}\n}\n'}
    ran = {"user::TestUse": {"user/user.go": {4}, "user/user_test.go": {10}}}
    sel = select({"user/user_test.go": "lib/user_test.go"}, files=files, ran=ran, synced=synced)
    assert "lib::TestUse" in sel["tests"] and "user::TestUse" not in sel["tests"], sel


def test_every_test_runs_for_a_file_that_becomes_a_packages_init(select):
    files = {**PY, "src/pkg/plain/child.py": KIT, "src/pkg/kit/setup_.py": KIT}
    assert select({"src/pkg/kit/setup_.py": "src/pkg/plain/__init__.py"}, files=files)["run_all"]


def test_every_test_runs_when_a_packages_init_becomes_another_file(select):
    files = {**PY, "src/pkg/kit/__init__.py": KIT}
    assert select({"src/pkg/kit/__init__.py": "src/pkg/kit/plain.py"}, files=files)["run_all"]


@pytest.mark.parametrize("synced", [True, False], ids=["synced", "unsynced"])
def test_a_moved_test_file_runs_by_its_new_path(select, synced):
    sel = select({"tests/test_user.py": "tests/test_used.py"}, synced=synced)
    assert set(sel["tests"]) == {"tests/test_used.py::test_use"} and not sel["run_all"], sel


def test_a_moved_typescript_file(select):
    files = {"package.json": '{"name": "r"}\n',
             "src/kit/my-comp.ts": "export function one() {\n  return 1;\n}\n",
             "src/user.ts": 'import { one } from "./kit/my-comp";\n\nexport function use() {\n  return one();\n}\n',
             "src/else.ts": "export function other() {\n  return 2;\n}\n",
             "test/user.test.ts": 'import { use } from "../src/user";\n\ntest("use", () => {\n  expect(use()).toBe(1);\n});\n',
             "test/else.test.ts": 'import { other } from "../src/else";\n\ntest("other", () => {\n  expect(other()).toBe(2);\n});\n'}
    ran = {"test/user.test.ts": {"src/user.ts": {4}}, "test/else.test.ts": {"src/else.ts": {2}}}
    # (`one` itself isn't in the recording: only the import says who breaks)
    sel = select({"src/kit/my-comp.ts": "src/kit/our-comp.ts"}, files=files, ran=ran)
    assert set(sel["tests"]) == {"test/user.test.ts"} and not sel["run_all"], sel


def test_a_go_file_moved_to_another_package(select):
    files = {"go.mod": "module example.com/r\n\ngo 1.22\n",
             "kit/first.go": "package kit\n\nfunc One() int {\n\treturn 1\n}\n",
             "kit/rest.go": "package kit\n\nfunc Two() int {\n\treturn 2\n}\n",
             "user/user.go": 'package user\n\nimport "example.com/r/kit"\n\nfunc Use() int {\n\treturn kit.One()\n}\n',
             "user/user_test.go": 'package user\n\nimport "testing"\n\nfunc TestUse(t *testing.T) {\n\tif Use() != 1 {\n\t\tt.Fatal()\n\t}\n}\n',
             "other/other.go": "package other\n\nfunc Other() int {\n\treturn 2\n}\n",
             "other/other_test.go": 'package other\n\nimport "testing"\n\nfunc TestOther(t *testing.T) {\n\tif Other() != 2 {\n\t\tt.Fatal()\n\t}\n}\n'}
    ran = {"user::TestUse": {"user/user.go": {6}, "user/user_test.go": {6}},
           "other::TestOther": {"other/other.go": {4}, "other/other_test.go": {6}}}
    sel = select({"kit/first.go": "lib/first.go"}, files=files, ran=ran)
    assert "user::TestUse" in sel["tests"] and "other::TestOther" not in sel["tests"] and not sel["run_all"], sel


def test_a_go_file_moved_out_of_the_root_package(select):
    # (imported by the module's name, which no folder has; constants: no test ran a line of it)
    files = {"go.mod": "module example.com/r\n\ngo 1.22\n", "one.go": "package r\n\nconst One = 1\n",
             "rest.go": "package r\n\nfunc Two() int {\n\treturn 2\n}\n",
             "user/user.go": 'package user\n\nimport "example.com/r"\n\nfunc Use() int {\n\treturn r.One\n}\n',
             "user/user_test.go": 'package user\n\nimport "testing"\n\nfunc TestUse(t *testing.T) {\n\tif Use() != 1 {\n\t\tt.Fatal()\n\t}\n}\n'}
    sel = select({"one.go": "lib/one.go"}, files=files, ran={"user::TestUse": {"user/user.go": {6}, "user/user_test.go": {6}}})
    assert sel["run_all"] or "user::TestUse" in sel["tests"], sel


@pytest.mark.parametrize("folder", ["docs", "src/pkg/kit"])
def test_moved_documentation_runs_no_test(select, folder):
    sel = select({"docs/guide.md": f"{folder}/start.md"}, files={**PY, "docs/guide.md": "# Guide\n\nIt has one page.\n"})
    assert not sel["tests"] and not sel["run_all"], sel


def test_a_moved_data_file_runs_the_tests_of_the_code_naming_it(select):
    reads = "from pathlib import Path\n\n\ndef use():\n    return int(Path('data/one.txt').read_text())\n"
    sel = select({"data/one.txt": "data/uno.txt"}, files={**PY, "data/one.txt": "1\n", "src/pkg/user.py": reads})
    assert USE in sel["tests"] and not sel["run_all"], sel


def test_the_renames_of_a_diff():
    diff = ('diff --git a/x y.py b/z.py\nsimilarity index 100%\nrename from x y.py\nrename to z.py\n'
            'diff --git "a/\\303\\251.py" b/e.py\nsimilarity index 90%\nrename from "\\303\\251.py"\nrename to e.py\n'
            '--- "a/\\303\\251.py"\n+++ b/e.py\n@@ -1 +1 @@\n-rename from a\n+rename to b\n')
    assert test_impact._moves(diff) == {"z.py": "x y.py", "e.py": "é.py"}


@pytest.mark.parametrize("path", ["kit/first.py", "a/kit/first/__init__.py", "kit/first/index.ts", "kit/first/mod.rs", "kit/first/x.go"])
def test_the_name_an_import_gives_a_file(path):
    assert test_impact._import_name(path) == ({"first"}, {"kit"})


def test_many_moved_files_are_looked_up_together(graph, monkeypatch, select):
    n, reads = 60, []
    real = test_impact._load_sites
    monkeypatch.setattr(test_impact, "_load_sites", lambda *a: reads.append(1) or real(*a))
    files = {**PY, **{f"src/pkg/gen/m{i}.py": f"def f{i}(x):\n    return x + {i}\n" for i in range(n)}}
    sel = select({f"src/pkg/gen/m{i}.py": f"src/pkg/made/m{i}.py" for i in range(n)}, files=files)
    assert not sel["tests"], sel
    assert len(reads) < 5 * len(files), len(reads)  # (each file read a few times, not once per move)
