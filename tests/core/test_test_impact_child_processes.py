"""Code a test runs in a child process is the test's (issue #1218): a multiprocessing child (spawn,
forkserver, fork) or a Python started by `subprocess` measures itself under the test that started
it, so a change there selects the test; and a test whose child couldn't be measured (started with
`-E`, killed) runs on every change. Real pytest runs in a temp project."""

from __future__ import annotations

import json
import multiprocessing
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

LIB = """\
def in_spawn():
    return 1


def in_forkserver():
    return 2


def in_fork():
    return 3


def in_subprocess():
    return 4


def in_unmeasured():
    return 5


def plain():
    return 6


def in_killed():
    return 7


def in_pool(x):
    return x * 2


def in_g1():
    return 8


def in_g2():
    return 9
"""

METHODS = [m for m in ("spawn", "forkserver", "fork") if m in multiprocessing.get_all_start_methods()]

TESTS = """\
import concurrent.futures
import multiprocessing
import subprocess
import sys
import time

import pytest

from pkg import lib


def _child(q, name):
    q.put(getattr(lib, name)())


def _start(method, name):
    ctx = multiprocessing.get_context(method)
    q = ctx.Queue()
    p = ctx.Process(target=_child, args=(q, name))
    p.start()
    got = q.get(timeout=60)
    p.join()
    return got


def test_spawn():
    assert _start("spawn", "in_spawn") == 1


def test_forkserver():
    assert _start("forkserver", "in_forkserver") == 2


def test_fork():
    assert _start("fork", "in_fork") == 3


def test_subprocess():
    out = subprocess.run([sys.executable, "-c", "from pkg import lib; print(lib.in_subprocess())"],
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "4" and not out.stderr, out.stderr


def test_unmeasured():  # -E: no $PYTHONPATH, so nothing measures the child
    subprocess.run([sys.executable, "-E", "-c", "from pkg import lib; lib.in_unmeasured()"], check=True)


def test_killed():
    p = subprocess.Popen([sys.executable, "-c", "import time; from pkg import lib; lib.in_killed(); time.sleep(60)"])
    time.sleep(0.5)
    p.kill()
    p.wait()


def test_plain():
    assert lib.plain() == 6


def test_pool():  # leaving `with` terminates the workers, some still starting, some saving
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        assert pool.map(lib.in_pool, range(8)) == [x * 2 for x in range(8)]
        if sys.platform == "win32":  # TerminateProcess: no process saves anything there
            pool.close()
            pool.join()


POOL = []


def _pool():  # one worker, kept for the whole run: started by the first test to need it
    if not POOL:
        POOL.append(concurrent.futures.ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")))
    return POOL[0]


def test_global_pool_1():
    assert _pool().submit(lib.in_g1).result() == 8


def test_global_pool_2():
    assert _pool().submit(lib.in_g2).result() == 9


def test_grandchild():  # a measured child starting an unmeasured one
    subprocess.run([sys.executable, "-c", "import subprocess, sys; "
                    "subprocess.run([sys.executable, '-E', '-c', 'pass'], check=True)"], check=True)


@pytest.mark.parametrize("unmeasured", [False, True])
def test_case(unmeasured):
    subprocess.run([sys.executable, *(["-E"] if unmeasured else []), "-c", "pass"], check=True)


def test_git():  # a child that isn't Python runs none of the project's code
    subprocess.run(["git", "--version"], check=True, capture_output=True)
"""

T = "tests/test_children.py::"


def _tests_text(methods=METHODS):
    text = TESTS
    for m in ("spawn", "forkserver", "fork"):
        if m not in methods:  # not on this platform (Windows: spawn only)
            text = text.replace(f"def test_{m}():\n    assert _start(\"{m}\"", f"def _no_{m}():\n    assert _start(\"{m}\"")
    return text


def _project(tmp_path):
    root = tmp_path / "proj"
    for rel, text in {"pytest.ini": "[pytest]\n", "pkg/__init__.py": "", "pkg/lib.py": LIB,
                      "tests/__init__.py": "", "tests/test_children.py": _tests_text()}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return root, repo


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _run(root, only=None, jobs=1):
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=jobs,
                                 **({"want": test_collect._wanted(set(only)), "subset": True} if only else {}))
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    return out


def _record(graph, root, only=None):
    """Run the suite (or the tests `only` names) and ingest it, as `auryn coverage collect` does."""
    out = _run(root, only)
    test_impact.mark_tests(graph, out.listed, str(root), unmark=only is None)
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=only is None,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    return out


def _tests_for(monkeypatch, graph, root, base, head):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _change(root, repo, old, new):
    lib = root / "pkg" / "lib.py"
    lib.write_text(lib.read_text().replace(old, new))
    return _commit(repo, f"{old} -> {new}")


def _lib(out, test):
    return out.coverage.get(T + test, {}).get("pkg/lib.py", set())


UNRECORDED = "starts processes whose coverage wasn't recorded"
MARKED = [T + "test_case[True]", T + "test_grandchild", T + "test_killed", T + "test_unmeasured"]


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    pytest.importorskip("pytest_cov")
    return _project(tmp_path_factory.mktemp("children"))


@pytest.fixture(scope="module")
def collected(project):
    return _run(project[0])


@pytest.mark.parametrize("test, line", [(f"test_{m}", {"spawn": 2, "forkserver": 6, "fork": 10}[m]) for m in METHODS]
                         + [("test_subprocess", 14), ("test_pool", 30), ("test_global_pool_1", 34),
                            ("test_global_pool_2", 38)])
def test_code_a_child_process_runs_is_its_tests(collected, test, line):
    assert line in _lib(collected, test)
    for other in ("test_plain", "test_git", "test_global_pool_1" if test == "test_global_pool_2" else "test_global_pool_2"):
        assert line not in _lib(collected, other)
    assert line not in collected.everywhere.get("pkg/lib.py", set())


def test_tests_whose_children_went_unmeasured_are_marked_and_only_they(collected):
    assert sorted(collected.unrecorded) == MARKED
    assert _lib(collected, "test_plain") == {22}


def test_pytest_xdist_workers_measure_their_tests_children(project):
    pytest.importorskip("xdist")
    out = _run(project[0], jobs=2)
    assert 2 in _lib(out, "test_spawn") and 14 in _lib(out, "test_subprocess")
    assert sorted(out.unrecorded) == MARKED


def test_a_change_to_code_run_in_a_child_selects_its_test(monkeypatch, graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path)
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _record(graph, root)
    assert test_impact.unrecorded_children(graph) == MARKED
    marked = {test_impact._PARAMS.sub("", t): [UNRECORDED] for t in MARKED}
    for old, new, test in [("return 1", "return 11", "test_spawn"), ("return 2", "return 22", "test_forkserver"),
                           ("return 3", "return 33", "test_fork"), ("return 4", "return 44", "test_subprocess")]:
        if test.split("_", 1)[1] not in METHODS + ["subprocess"]:
            continue
        head = _change(root, repo, old, new)
        sel = _tests_for(monkeypatch, graph, root, base, head)
        assert set(sel["tests"]) == {T + test} | set(marked), (old, sel["tests"])
        assert all(sel["tests"][t] == why for t, why in marked.items())
        assert not sel["run_all"]
        repo.git.reset("--hard", base)
    # a test starting no process, or no Python, is selected by its own code alone
    head = _change(root, repo, "return 6", "return 66")
    assert set(_tests_for(monkeypatch, graph, root, base, head)["tests"]) == {T + "test_plain"} | set(marked)


def test_the_mark_goes_once_a_recording_measures_the_test_whole(graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path)
    _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _record(graph, root)
    assert test_impact.unrecorded_children(graph) == MARKED
    # by case: another case of the test, run measured, leaves the unmeasured one's mark
    _record(graph, root, only=[T + "test_case[False]"])
    assert test_impact.unrecorded_children(graph) == MARKED
    tests = root / "tests" / "test_children.py"
    tests.write_text(tests.read_text().replace('"-E", ', "").replace("'-E', ", "").replace('["-E"]', "[]"))
    # a part of the suite that doesn't run it keeps its mark; one that runs it measured drops it
    _record(graph, root, only=[T + "test_plain"])
    assert test_impact.unrecorded_children(graph) == MARKED
    _record(graph, root, only=[T + "test_unmeasured"])
    assert test_impact.unrecorded_children(graph) == MARKED[:3]
    sel = test_impact.select_tests(graph, {"pkg/lib.py": [(18, 18)]}, source_root=str(root))
    assert sel.tests[T + "test_unmeasured"] != [UNRECORDED] and sel.tests[T + "test_killed"] == [UNRECORDED]
    # a test the whole suite no longer lists loses its mark with it; so does a dropped parameter case
    tests.write_text(tests.read_text().replace("def test_killed", "def _killed"))
    test_impact._update_project_tests(graph, None, "_unrecorded_children", [T + "test_case[gone]"], [])
    assert T + "test_case[gone]" in test_impact.unrecorded_children(graph)
    _record(graph, root)
    assert test_impact.unrecorded_children(graph) == []


# -- a child's import-time code (issue #1223) -----------------------------------------------------
# What a child runs as it imports a module -- `def` lines, decorators, a signature's default values,
# constants -- is no function's code: it runs in every process importing the module. A test that
# starts a child covers the functions the child calls, not every function of the modules it imports.
WIDE = """\
import functools

LIMIT = 10


def register(f):
    @functools.wraps(f)
    def wrapper(*args):
        return f(*args)
    return wrapper


def used(
    x,
    scale=2,
):
    return helper(x) * scale


def helper(x):
    return x + 1


def unused(
    x,
    scale=3,
):
    return x * scale


@register
def decorated(
    x,
    flag=True,
):
    return x if flag else -x


class Model:
    def encode(
        self,
        batch_size=32,
    ):
        return batch_size


def unused_2(
    a=1,
):
    return a


def configure(
    callback=lambda: 7,
):
    return callback


def annotated(
    x,
) -> (lambda: 9):
    return x


def generated(
    x,
) -> (
    v + 1 for v in range(2)
):
    return x


def unused_lambda(
    callback=lambda: 8,
):
    return callback
"""

SEEDING = """\
def seed():
    return 5
"""

INIT_TESTS = """\
from pkg import seeding

SEED = seeding.seed()  # at collection: this module's tests' (a child importing it runs it too)


def test_init():
    assert SEED == 5
"""

SCRIPT = """\
from pkg import wide

TOTAL = wide.used(1)


def unused_in_script(
    x=1,
):
    return x


print(TOTAL)
"""

WIDE_TESTS = """\
import multiprocessing
import subprocess
import sys


def _child(q):
    from pkg import wide
    assert wide.configure()() == 7  # a default lambda, called
    assert wide.annotated.__annotations__["return"]() == 9  # a return annotation's lambda, called
    assert tuple(wide.generated.__annotations__["return"]) == (1, 2)  # ... a generator's, run
    q.put(wide.used(1))


def _init_child(q):
    from tests import test_init
    q.put(test_init.SEED)


def _spawn(target):
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    p = ctx.Process(target=target, args=(q,))
    p.start()
    got = q.get(timeout=60)
    p.join()
    assert p.exitcode == 0
    return got


def test_spawn_wide():
    assert _spawn(_child) == 4


def test_spawn_init():
    assert _spawn(_init_child) == 5


def test_script():
    out = subprocess.run([sys.executable, "-m", "tools.script"], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "4", out.stderr
"""

W = "tests/test_wide.py::"


def _wide_project(tmp_path):
    root = tmp_path / "proj"
    for rel, text in {"pytest.ini": "[pytest]\n", "pkg/__init__.py": "", "pkg/wide.py": WIDE,
                      "tools/__init__.py": "", "tools/script.py": SCRIPT, "tests/__init__.py": "", "tests/test_wide.py": WIDE_TESTS,
                      "pkg/seeding.py": SEEDING, "conftest.py": "import pkg.seeding\n",
                      "tests/test_init.py": INIT_TESTS}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return root, repo


def _line(text, snippet):
    return next(i for i, ln in enumerate(text.splitlines(), 1) if snippet in ln)


def test_a_childs_import_time_code_is_no_functions(graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _wide_project(tmp_path)
    _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out = _record(graph, root)
    spawned = out.coverage[W + "test_spawn_wide"]["pkg/wide.py"]
    # the lines the child ran in the functions it called; none of the other functions' headers
    assert {_line(WIDE, "return helper(x) * scale"), _line(WIDE, "return x + 1")} <= spawned
    for snippet in ("scale=3,", "flag=True,", "batch_size=32,", "a=1,", "scale=2,"):
        assert _line(WIDE, snippet) not in spawned, snippet
    # a module only the child imports: its own load-time code is still the test's (its Module node)
    assert _line(WIDE, "LIMIT = 10") in spawned
    assert _line(WIDE, "callback=lambda: 7,") in spawned  # a lambda in a header runs as it's called
    assert _line(WIDE, ") -> (lambda: 9):") in spawned
    assert _line(WIDE, "    v + 1 for v in range(2)") in spawned
    assert _line(WIDE, "@functools.wraps(f)") in spawned  # a nested function's decorator: register's body
    assert _line(WIDE, "callback=lambda: 8,") not in spawned  # ... and is only made as the module loads
    # what one test module's import ran at collection is its tests'; a child importing that module
    # runs it as well, for the test that started the child
    assert 2 in out.coverage[W.replace("test_wide", "test_init") + "test_init"]["pkg/seeding.py"]
    assert 2 in out.coverage[W + "test_spawn_init"]["pkg/seeding.py"]
    script = out.coverage[W + "test_script"]
    # a script's body runs because the test runs it: its Module node is the test's, its unused function isn't
    assert {_line(SCRIPT, "TOTAL = wide.used(1)"), _line(SCRIPT, "print(TOTAL)")} <= script["tools/script.py"]
    assert _line(SCRIPT, "x=1,") not in script["tools/script.py"]
    assert _line(WIDE, "return helper(x) * scale") in script["pkg/wide.py"]
    covers = {f for (f,) in graph.ro_query(
        "MATCH (t {id: $t})-[:COVERS]->(f) RETURN f.name",
        {"t": "python://proj/module/tests.test_wide.func.test_spawn_wide()"}).result_set}
    assert {"used", "helper"} <= covers
    assert not covers & {"unused", "decorated", "encode", "unused_2", "unused_in_script", "unused_lambda"}, covers


def test_a_change_to_a_function_a_child_only_imports_selects_no_test(monkeypatch, graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _wide_project(tmp_path)
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _record(graph, root)
    both = {W + "test_spawn_wide", W + "test_script"}
    for rel, old, new, want in [("wide", "return x * scale", "return x * scale * 2", set()),
                                ("wide", "return batch_size", "return batch_size + 1", set()),
                                ("wide", "return x if flag else -x", "return -x if flag else x", set()),
                                ("wide", "return x + 1", "return x + 2", both),
                                ("seeding", "return 5", "return 6", {W + "test_spawn_init", "tests/test_init.py::test_init"})]:
        f = root / "pkg" / f"{rel}.py"
        f.write_text(f.read_text().replace(old, new))
        head = _commit(repo, old)
        sel = _tests_for(monkeypatch, graph, root, base, head)
        assert set(sel["tests"]) == want and not sel["run_all"], (old, sel)
        repo.git.reset("--hard", base)


PATCHED_LIB = """\
def in_dash_e():
    return 1


def in_shell():
    return 2


def in_plain_child():
    return 3


def in_fixture():
    return 4


def plain():
    return 5


def at_the_end():
    return 6
"""

PATCHED_TESTS = """\
import subprocess
import sys

import pytest

from pkg import lib


def _run(function, *flags, shell=False):
    code = f"from pkg import lib; lib.{function}()"
    cmd = [sys.executable, *flags, "-c", code]
    subprocess.run(subprocess.list2cmdline(cmd) if shell else cmd, shell=shell, check=True)


def test_dash_e():  # -E: no $PYTHONPATH, so only coverage.py's own .pth measures the child
    _run("in_dash_e", "-E")


def test_shell():  # the shell's child: no one counts it
    _run("in_shell", "-E", shell=True)


def test_plain_child():
    _run("in_plain_child")


@pytest.fixture(scope="session")
def ran():
    _run("in_fixture", "-E")


def test_fixture_1(ran):
    pass


def test_fixture_2(ran):
    pass


def test_plain():
    assert lib.plain() == 5
"""


PATCHED_CONFTEST = """\
import subprocess
import sys


def pytest_sessionfinish():  # no test is running
    subprocess.run([sys.executable, "-E", "-c", "from pkg import lib; lib.at_the_end()"], check=True)
"""


def test_a_child_only_coverages_own_patch_measures_is_its_tests(tmp_path):
    coverage = pytest.importorskip("coverage")
    pytest.importorskip("pytest_cov")
    if coverage.version_info < (7, 10, 3):
        pytest.skip("coverage.py hands child processes its settings (COVERAGE_PROCESS_CONFIG) since 7.10.3")
    for rel, text in {"pytest.ini": "[pytest]\n", ".coveragerc": "[run]\npatch = subprocess\n", "pkg/__init__.py": "",
                      "pkg/lib.py": PATCHED_LIB, "tests/__init__.py": "", "tests/test_children.py": PATCHED_TESTS,
                      "conftest.py": PATCHED_CONFTEST}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    out = _run(tmp_path)
    ran = {t: _lib(out, t) for t in ("test_dash_e", "test_shell", "test_plain_child", "test_fixture_1", "test_fixture_2",
                                     "test_plain")}
    assert {t: ls & {2, 6, 10, 14, 18} for t, ls in ran.items()} == {
        "test_dash_e": {2}, "test_shell": {6}, "test_plain_child": {10}, "test_fixture_1": {14}, "test_fixture_2": {14},
        "test_plain": {18}}
    assert not any(22 in _lib(out, t) for t in ran)  # the session's own child is no test's
    assert 22 in out.everywhere.get("pkg/lib.py", set())
    # no function's body counts as run outside the tests: a change there would run every one
    assert not out.everywhere.get("pkg/lib.py", set()) & {2, 6, 10, 14, 18}
    # what couldn't say it saved its coverage still runs on every change (test_plain, the last one to run:
    # the session's child counts as started by it)
    assert sorted(out.unrecorded) == [T + "test_dash_e", T + "test_fixture_1", T + "test_fixture_2", T + "test_plain"]
