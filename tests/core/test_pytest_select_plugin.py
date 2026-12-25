"""The selection plugin `tests-for --pytest-plugin` writes (auryn_select.py): real pytest runs in a
temp project, the way a CI job runs a selection where Auryn isn't installed (#1216)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from auryn import cli
from auryn.core import auryn_select

SKIPPED_AT_IMPORT = """\
import pytest
pytest.importorskip("no_such_module_auryn_1216")
def test_x(): pass
def test_z(): pass
"""
PLAIN = "def test_y(): pass\ndef test_w(): pass\n"


def _project(root: Path, files: dict[str, str]) -> Path:
    (root / ".git").mkdir(parents=True)  # the repository's root
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
    return root


def _run(cwd: Path, args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    # the project's own config only: none of this repository's addopts (xdist, plugins)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AURYN_TESTS_FILE"))}
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rs", *args], cwd=cwd,
                          env={**base, **(env or {})}, capture_output=True, text=True)


def _select(root: Path, ids: list[str], *extra: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """`tests-for --pytest-plugin` into a folder outside the project, then the recipe:
    PYTHONPATH=DIR pytest -p auryn_select <the selection's files>."""
    plugin = root.parent / f"{root.name}-select"
    cli._write_pytest_plugin(str(plugin), ids)
    files = (plugin / auryn_select.TEST_FILES_FILE).read_text().split()
    return _run(cwd or root, ["-p", "auryn_select", *extra, *files], {"PYTHONPATH": str(plugin)})


def test_a_module_skipped_at_import_is_reported_and_the_rest_of_the_selection_runs(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_a.py": SKIPPED_AT_IMPORT,
                                     "tests/test_b.py": PLAIN})
    ids = ["tests/test_a.py::test_x", "tests/test_a.py::test_z", "tests/test_b.py::test_y"]
    bare = _run(root, ids)  # the ids as arguments: pytest stops, test_y never runs
    assert bare.returncode == 4 and "found no collectors" in bare.stdout + bare.stderr, bare.stdout + bare.stderr
    res = _select(root, ids, "-v")
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "tests/test_b.py::test_y PASSED" in out
    assert "test_w" not in out.replace("deselected", "")       # not listed: deselected
    assert "1 passed, 1 skipped, 1 deselected" in out
    assert "no_such_module_auryn_1216" in out                  # the skip and its reason are reported


def test_every_selected_module_skipped_here_is_a_pass_not_exit_5(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_a.py": SKIPPED_AT_IMPORT})
    assert _run(root, ["tests/test_a.py"]).returncode == 5       # pytest alone: "no tests collected"
    res = _select(root, ["tests/test_a.py::test_x", "tests/test_a.py::test_z"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "1 skipped" in res.stdout


def test_everything_deselected_is_a_pass(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN})
    res = _select(root, ["tests/test_b.py::test_gone"])          # listed, no longer in the file
    assert res.returncode == 0, res.stdout + res.stderr
    assert "2 deselected" in res.stdout and "exit code 0" in res.stdout


def test_parameter_cases_classes_and_bracketed_folders(tmp_path):
    test = """\
        import pytest


        @pytest.mark.parametrize("x", ["1", "a::b", "c[d]"])
        def test_a(x):
            pass


        @pytest.mark.parametrize("x", ["1"])
        def test_b(x):
            pass


        class TestK:
            def test_m(self):
                pass

            def test_n(self):
                pass


        class TestL:
            def test_m(self):
                pass
    """
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\naddopts = --import-mode=importlib\n",
                                     "tests/[one]/test_p.py": test, "tests/[two]/test_p.py": test})
    ids = ["tests/[one]/test_p.py::test_a[1]",       # a case: the test, with all its cases
           "tests/[one]/test_p.py::TestK",           # a class: its every test
           "tests/[two]/test_p.py::test_b",          # no case: all its cases
           "tests/[two]/test_p.py::TestL::test_m"]
    res = _select(root, ids, "-v")
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    ran = sorted(line.split(" PASSED")[0] for line in res.stdout.splitlines() if " PASSED" in line)
    assert ran == ["tests/[one]/test_p.py::TestK::test_m", "tests/[one]/test_p.py::TestK::test_n",
                   "tests/[one]/test_p.py::test_a[1]", "tests/[one]/test_p.py::test_a[a::b]",
                   "tests/[one]/test_p.py::test_a[c[d]]", "tests/[two]/test_p.py::TestL::test_m",
                   "tests/[two]/test_p.py::test_b[1]"], out
    assert "7 passed, 7 deselected" in out


def test_a_broken_import_still_fails(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_a.py": SKIPPED_AT_IMPORT,
                                     "tests/test_broken.py": "import no_such_module_auryn_1216\ndef test_q(): pass\n"})
    res = _select(root, ["tests/test_a.py::test_x", "tests/test_broken.py::test_q"])
    assert res.returncode == 2, res.stdout + res.stderr          # a collection error, not "nothing to run"
    assert "error" in res.stdout.lower()


def test_a_failing_test_still_fails(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_f.py": "def test_f(): assert 0\n"})
    assert _select(root, ["tests/test_f.py::test_f"]).returncode == 1


def test_thousands_of_ids(tmp_path):
    n = 6000
    root = _project(tmp_path / "p", {
        "pytest.ini": "[pytest]\n",
        "tests/test_many.py": f"import pytest\n@pytest.mark.parametrize('i', range({n}))\ndef test_n(i): pass\n"
                              "def test_other(): pass\n",
        "tests/test_b.py": PLAIN})
    ids = [f"tests/test_many.py::test_n[{i}]" for i in range(n)] + ["tests/test_b.py::test_w"]
    res = _select(root, ids, "-q")
    assert res.returncode == 0, res.stdout[-2000:] + res.stderr
    assert f"{n + 1} passed, 2 deselected" in res.stdout


def test_windows_separators_and_a_rootdir_below_the_repository(tmp_path):
    """Ids are repository-relative with `/`; pytest's node ids are relative to its rootdir (here
    `py/`, which holds the config), and a list written on Windows may use `\\`."""
    root = _project(tmp_path / "p", {"py/pytest.ini": "[pytest]\n", "py/tests/test_a.py": SKIPPED_AT_IMPORT,
                                     "py/tests/test_b.py": PLAIN})
    ids = ["py\\tests\\test_b.py::test_y", ".\\py\\tests\\test_a.py::test_x", "./py/tests/test_a.py::test_z"]
    res = _select(root, ids, "-v")                               # run from the repository's root
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "tests/test_b.py::test_y PASSED" in out and "1 passed, 1 skipped, 1 deselected" in out
    # from the runner's folder, with its own files
    plugin = root.parent / f"{root.name}-select"
    res = _run(root / "py", ["-p", "auryn_select", "tests/test_b.py"], {"PYTHONPATH": str(plugin)})
    assert res.returncode == 0 and "1 passed, 1 deselected" in res.stdout, res.stdout + res.stderr


def test_a_missing_selection_is_an_error(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN})
    cli._write_pytest_plugin(str(tmp_path / "sel"), ["tests/test_b.py::test_y"])
    res = _run(root, ["-p", "auryn_select", "tests/test_b.py"],
               {"PYTHONPATH": str(tmp_path / "sel"), "AURYN_TESTS_FILE": str(tmp_path / "nope.txt")})
    assert res.returncode == 4 and "can't read the selection" in res.stdout + res.stderr


def test_the_selection_files(tmp_path):
    ids = ["tests/test_b.py::test_y", "tests\\test_b.py::test_w[1]", "tests/[x]/t.py::T::m[a::b]", "lone.py",
           "pkg/foo::TestGo", "crate::tests::it_works", "# a comment"]
    cli._write_pytest_plugin(str(tmp_path / "sel"), ids)
    assert (tmp_path / "sel" / auryn_select.TEST_FILES_FILE).read_text() == "lone.py\ntests/[x]/t.py\ntests/test_b.py\n"
    assert (tmp_path / "sel" / auryn_select.TESTS_FILE).read_text().splitlines() == ids
    listing = subprocess.run([sys.executable, str(tmp_path / "sel" / "auryn_select.py"), "--files",
                              str(tmp_path / "sel" / auryn_select.TESTS_FILE)], capture_output=True, text=True)
    assert listing.stdout.splitlines() == ["lone.py", "tests/[x]/t.py", "tests/test_b.py"], listing.stderr
