"""The selection plugin `tests-for --pytest-plugin` writes (auryn_select.py): real pytest runs in a
temp project, the way a CI job runs a selection where Auryn isn't installed (#1216)."""

from __future__ import annotations

import importlib.util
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
        p.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


def _run(cwd: Path, args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    # the project's own config only: none of this repository's addopts (xdist, plugins)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AURYN_TESTS_FILE", "AURYN_CASES_FILE", "AURYN_SELECT_WHOLE"))}
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rs", *args], cwd=cwd,
                          env={**base, **(env or {})}, capture_output=True, text=True)


def _select(root: Path, ids: list[str], *extra: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """`tests-for --pytest-plugin` into a folder outside the project, then the recipe:
    PYTHONPATH=DIR pytest -p auryn_select (extra: more options, or paths)."""
    plugin = root.parent / f"{root.name}-select"
    cli._write_pytest_plugin(str(plugin), ids)
    return _run(cwd or root, ["-p", "auryn_select", *extra], {"PYTHONPATH": str(plugin)})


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
    files = _select(root, ids, "-v", "tests/test_a.py", "tests/test_b.py")  # the files as arguments: the same
    assert files.returncode == 0 and "1 passed, 1 skipped, 1 deselected" in files.stdout, files.stdout + files.stderr


def test_only_the_selected_files_are_collected(tmp_path):
    """A test file the selection doesn't name isn't even imported: an import that fails in this
    environment there doesn't stop the selection, nor a folder of other tests."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN,
                                     "tests/test_unrelated.py": "import no_such_module_auryn_1216\n",
                                     "other/test_c.py": "import no_such_module_auryn_1216\n",
                                     "tests/[sub]/test_d.py": "def test_d(): pass\n"})
    res = _select(root, ["tests/test_b.py::test_y", "tests/[sub]"], "-v")   # a folder: every test in it
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "2 passed, 1 deselected" in out and "test_d PASSED" in out
    assert _run(root, []).returncode == 2                        # unselected, pytest alone fails


def test_every_selected_module_skipped_here_is_a_pass_not_exit_5(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_a.py": SKIPPED_AT_IMPORT})
    assert _run(root, ["tests/test_a.py"]).returncode == 5       # pytest alone: "no tests collected"
    res = _select(root, ["tests/test_a.py::test_x", "tests/test_a.py::test_z"])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "1 skipped" in res.stdout


def test_a_selected_file_none_of_whose_tests_matches_runs_whole(tmp_path):
    """A selected file is collected but no test of it matches the selection (ids written for another
    layout): never "nothing to run", every test of it runs -- and fails the run when one fails."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN,
                                     "tests/test_c.py": "def test_c(): pass\ndef test_bad(): assert False\n"})
    res = _select(root, ["tests/test_b.py::test_gone"])          # listed, no longer in the file
    assert res.returncode == 0, res.stdout + res.stderr
    assert "2 passed" in res.stdout and "every test of them runs" in res.stdout, res.stdout
    res = _select(root, ["tests/test_b.py::test_y", "tests/test_c.py::TestOld::test_c"], "-v")
    assert res.returncode == 1, res.stdout + res.stderr            # test_c.py whole: test_bad fails
    assert "test_y PASSED" in res.stdout and "test_bad FAILED" in res.stdout and "test_w" not in res.stdout


def test_a_selection_whose_paths_dont_exist_here_runs_every_test(tmp_path):
    """The POC audit's case: the tests run in a container built from the repository's `backend/`
    folder, with no `.git`. The ids (`backend/tests/...`) resolve to nothing here: that is never a
    pass with nothing run (it was: exit 5 became 0). Every test runs, and a failing one fails."""
    app = tmp_path / "app"
    (app / "tests").mkdir(parents=True)
    (app / "pytest.ini").write_text("[pytest]\n")
    (app / "tests" / "test_x.py").write_text("def test_x(): assert False\n")
    (app / "tests" / "test_y.py").write_text("def test_y(): pass\n")
    plugin = tmp_path / "sel"
    cli._write_pytest_plugin(str(plugin), ["backend/tests/test_x.py::test_x"])
    res = _run(app, ["-p", "auryn_select"], {"PYTHONPATH": str(plugin)})
    out = res.stdout + res.stderr
    assert res.returncode == 1, out
    assert "1 failed, 1 passed" in out and "1 selected test file(s) don't exist here" in out, out
    # one selected file there, one not: still every test (the one there may be skipped at import)
    (app / "tests" / "test_z.py").write_text("import pytest\npytest.importorskip('no_such_module_auryn')\n"
                                             "def test_z(): pass\n")
    cli._write_pytest_plugin(str(plugin), ["backend/tests/test_x.py::test_x", "tests/test_z.py::test_z"])
    res = _run(app, ["-p", "auryn_select"], {"PYTHONPATH": str(plugin)})
    assert res.returncode == 1 and "1 failed, 1 passed, 1 skipped" in res.stdout, res.stdout + res.stderr


def test_a_missing_selected_folder_runs_every_test(tmp_path):
    """A folder selection (`tests/unit`) that isn't here is a mismatch too: every test runs."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": "def test_b(): assert False\n"})
    for folder in ("tests/unit", "tests/unit.v2"):  # (a dot in a folder's name: still a folder)
        res = _select(root, [folder])
        assert res.returncode == 1 and "1 failed" in res.stdout, (folder, res.stdout + res.stderr)


def test_a_selected_file_with_no_test_left_fails(tmp_path):
    """A selected file pytest imports, neither skipped nor erroring, that holds no test at all: a
    stale selection, never a pass with nothing run."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_e.py": "X = 1\n",
                                     "tests/test_a.py": SKIPPED_AT_IMPORT})
    res = _select(root, ["tests/test_e.py::test_gone"])
    assert res.returncode == 5 and "hold no test" in res.stdout, res.stdout + res.stderr
    res = _select(root, ["tests/test_a.py::test_x"])  # (skipped at import: still a pass)
    assert res.returncode == 0, res.stdout + res.stderr
    if importlib.util.find_spec("xdist") is not None:  # (a job without the dev group has no xdist)
        res = _select(root, ["tests/test_e.py::test_gone"], "-n", "2", "-p", "xdist")  # (collected by workers)
        assert res.returncode == 5 and "hold no test" in res.stdout, res.stdout + res.stderr
        # plugin autoload off, xdist loaded by its module's name
        res = _run(root, ["-p", "auryn_select", "-p", "xdist.plugin", "-n", "2"],
                   {"PYTHONPATH": str(root.parent / f"{root.name}-select"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
        assert res.returncode == 5 and "hold no test" in res.stdout, res.stdout + res.stderr


def test_another_runners_ids_alone_still_deselect_everything(tmp_path):
    """A selection of Rust, Go or Jest tests only (`crate::tests::t`, `pkg/dir::TestX`, `web/a.test.ts`,
    absent from a Python job's checkout): no Python file to
    check, nothing of pytest's selected, exit 5 a pass -- not the whole Python suite."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN})
    res = _select(root, ["crate::tests::it_works", "pkg/dir::TestX", "web/a.test.ts"])
    assert res.returncode == 0 and "collected 0 items" in res.stdout, res.stdout + res.stderr


def test_a_second_session_in_one_process_reads_its_own_selection(tmp_path):
    """pytest.main() twice in one process: the second selection's missing file runs every test,
    not the first one's filter."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN})
    one, two = tmp_path / "one.txt", tmp_path / "two.txt"
    one.write_text("tests/test_b.py::test_y\n")
    two.write_text("gone/test_q.py::test_q\n")
    plugin = tmp_path / "sel"
    cli._write_pytest_plugin(str(plugin), [])
    script = (f"import os, sys, pytest\nsys.path.insert(0, {str(plugin)!r})\n"
              f"os.environ['AURYN_TESTS_FILE'] = {str(one)!r}\n"
              "a = pytest.main(['-p', 'auryn_select', '-p', 'no:cacheprovider', '-q'])\n"
              f"os.environ['AURYN_TESTS_FILE'] = {str(two)!r}\n"
              "b = pytest.main(['-p', 'no:cacheprovider', '-q'], plugins=[sys.modules['auryn_select']])\n"
              "print('RESULT', int(a), int(b))\n")
    res = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True,
                         env={k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AURYN_"))})
    assert "RESULT 0 0" in res.stdout and "2 passed" in res.stdout, res.stdout + res.stderr


def test_a_selection_outside_the_paths_pytest_is_given_still_passes(tmp_path):
    """A job that runs part of the suite (`pytest tests/unit`) while the selection is elsewhere: the
    files exist, nothing of them is collected here, exit 5 is still a pass."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/unit/test_u.py": PLAIN,
                                     "tests/integration/test_i.py": "def test_i(): assert False\n"})
    res = _select(root, ["tests/integration/test_i.py::test_i"], "tests/unit")
    assert res.returncode == 0 and "exit code 0" in res.stdout, res.stdout + res.stderr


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
    ids = ["tests/[one]/test_p.py::test_a[c[d]]",    # a case: that case only (#1229)
           "tests/[one]/test_p.py::TestK",           # a class: its every test
           "tests/[two]/test_p.py::test_b",          # no case: all its cases
           "tests/[two]/test_p.py::TestL::test_m"]
    res = _select(root, ids, "-v")
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    ran = sorted(line.split(" PASSED")[0] for line in res.stdout.splitlines() if " PASSED" in line)
    assert ran == ["tests/[one]/test_p.py::TestK::test_m", "tests/[one]/test_p.py::TestK::test_n",
                   "tests/[one]/test_p.py::test_a[c[d]]", "tests/[two]/test_p.py::TestL::test_m",
                   "tests/[two]/test_p.py::test_b[1]"], out
    assert "5 passed, 9 deselected" in out
    # `coverage collect --tests` (AURYN_SELECT_WHOLE_TESTS=1): a listed case keeps its test's every case
    plugin = root.parent / f"{root.name}-select"
    res = _run(root, ["-p", "auryn_select", "-v"], {"PYTHONPATH": str(plugin), auryn_select.WHOLE_ENV: "1"})
    ran = sorted(line.split(" PASSED")[0] for line in res.stdout.splitlines() if " PASSED" in line)
    assert [r for r in ran if "test_a" in r] == ["tests/[one]/test_p.py::test_a[1]", "tests/[one]/test_p.py::test_a[a::b]",
                                                 "tests/[one]/test_p.py::test_a[c[d]]"], res.stdout + res.stderr


UGLY = """\
    import pytest

    MODELS = ["resnet50", "vit/base", "c[d]", "x::y", "caf\u00e9", "a b", "back\\\\slash", "new_model"]


    @pytest.mark.parametrize("name", MODELS)
    def test_forward(name):
        pass


    @pytest.mark.parametrize("name", MODELS[:2])
    class TestK:
        def test_m(self, name):
            pass
"""


def _ran(res) -> list[str]:
    return sorted(line.split(" PASSED")[0] for line in res.stdout.splitlines() if " PASSED" in line)


def test_a_case_selects_exactly_itself_and_the_cases_no_recording_measured(tmp_path):
    """#1229: an id naming a parameter case keeps that case only -- ugly ids included (brackets,
    `::`, `/`, unicode, a backslash, a space) -- plus, of its test, every case the recording never
    measured (auryn_cases.txt lists the measured ones): a new model, a case skipped then."""
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_m.py": UGLY})
    listed = _run(root, ["--collect-only", "-q"]).stdout.splitlines()
    fw = [i for i in listed if "::test_forward[" in i]
    assert len(fw) == 8, listed
    measured = fw[:-1]   # all but the last: new since the recording
    for want in measured[:-1]:
        cli._write_pytest_plugin(str(tmp_path / "sel"), [want], measured)
        res = _run(root, ["-p", "auryn_select", "-v"], {"PYTHONPATH": str(tmp_path / "sel")})
        assert res.returncode == 0, res.stdout + res.stderr
        assert _ran(res) == sorted([want, fw[-1]]), (want, res.stdout)
    # a class's case, from a Windows list, and without the measured cases: exactly the case
    k = [i for i in listed if "::TestK::" in i]
    cli._write_pytest_plugin(str(tmp_path / "sel"), [k[1].replace("/", "\\", 1)])
    res = _run(root, ["-p", "auryn_select", "-v"], {"PYTHONPATH": str(tmp_path / "sel")})
    assert res.returncode == 0 and _ran(res) == [k[1]], res.stdout + res.stderr
    # a case the run no longer has: nothing of the test runs, and that's a pass
    cli._write_pytest_plugin(str(tmp_path / "sel"), ["tests/test_m.py::test_forward[gone]"], measured)
    res = _run(root, ["-p", "auryn_select", "-v"], {"PYTHONPATH": str(tmp_path / "sel")})
    assert res.returncode == 0 and _ran(res) == [fw[-1]], res.stdout + res.stderr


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
    res = _select(root, ids, "-v", "py")                         # from the repository's root, pytest given the folder
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "test_y PASSED" in out and "1 passed, 1 skipped, 1 deselected" in out
    res = _select(root, ids, "-v", cwd=root / "py")              # from the runner's folder
    out = res.stdout + res.stderr
    assert res.returncode == 0 and "test_y PASSED" in out and "1 passed, 1 skipped, 1 deselected" in out, out


def test_a_missing_selection_is_an_error(tmp_path):
    root = _project(tmp_path / "p", {"pytest.ini": "[pytest]\n", "tests/test_b.py": PLAIN})
    cli._write_pytest_plugin(str(tmp_path / "sel"), ["tests/test_b.py::test_y"])
    res = _run(root, ["-p", "auryn_select"],
               {"PYTHONPATH": str(tmp_path / "sel"), "AURYN_TESTS_FILE": str(tmp_path / "nope.txt")})
    assert res.returncode == 4 and "can't read the selection" in res.stdout + res.stderr


def test_the_selection_files(tmp_path):
    ids = ["tests/test_b.py::test_y", "tests\\test_b.py::test_w[1]", "tests/[x]/t.py::T::m[a::b]", "lone.py",
           "pkg/foo::TestGo", "crate::tests::it_works", "#checks/test_h.py::test_h"]
    cli._write_pytest_plugin(str(tmp_path / "sel"), ids)
    assert (tmp_path / "sel" / auryn_select.TEST_FILES_FILE).read_text() == "#checks/test_h.py\nlone.py\ntests/[x]/t.py\ntests/test_b.py\n"
    assert (tmp_path / "sel" / auryn_select.TESTS_FILE).read_text().splitlines() == ids
    listing = subprocess.run([sys.executable, str(tmp_path / "sel" / "auryn_select.py"), "--files",
                              str(tmp_path / "sel" / auryn_select.TESTS_FILE)], capture_output=True, text=True)
    assert listing.stdout.splitlines() == ["#checks/test_h.py", "lone.py", "tests/[x]/t.py", "tests/test_b.py"], listing.stderr
