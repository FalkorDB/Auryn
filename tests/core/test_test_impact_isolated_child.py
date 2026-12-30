"""A child Python that can run nothing but its own script -- started isolated and without `site`
(`python -I -S script.py`), the script importing only the standard library -- never measures itself,
but what it can run is known: the whole script, credited to the test that started it. Such a child
started by a session fixture (a watchdog beside an embedded database) used to leave every test using
the fixture marked "starts processes whose coverage wasn't recorded", run on every change. Real
pytest runs in a temp project."""

from __future__ import annotations

import json
import os
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import child_coverage, ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

LIB = """\
def a():
    return 1


def b():
    return 2


def plain():
    return 3
"""

# what a session fixture starts beside the suite, alive until the suite ends: standard library only
WATCH = """\
import os
import sys


def beat():
    return os.getpid()


def main():
    beat()
    sys.stdin.read()  # until its owner is gone


if __name__ == "__main__":
    main()
"""

# isolated too, but it puts the project back on its import path: what it runs is not known
LOADER = """\
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pkg import lib

lib.plain()
"""

CONFTEST = """\
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="session")
def watched():
    p = subprocess.Popen([sys.executable, "-I", "-S", os.path.join(HERE, "pkg", "watch.py")], stdin=subprocess.PIPE)
    yield p
    p.stdin.close()
    p.wait()
"""

TESTS = """\
import os
import subprocess
import sys

from pkg import lib

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_a(watched):
    assert lib.a() == 1


def test_b(watched):
    assert lib.b() == 2


def test_loader():
    subprocess.run([sys.executable, "-I", "-S", os.path.join(HERE, "pkg", "loader.py")], check=True)


def test_plain():
    assert lib.plain() == 3
"""

T = "tests/test_watched.py::"
UNRECORDED = "starts processes whose coverage wasn't recorded"


def _project(tmp_path):
    root = tmp_path / "proj"
    for rel, text in {"pytest.ini": "[pytest]\n", "pkg/__init__.py": "", "pkg/lib.py": LIB, "pkg/watch.py": WATCH,
                      "pkg/loader.py": LOADER, "tests/__init__.py": "", "tests/conftest.py": CONFTEST,
                      "tests/test_watched.py": TESTS}.items():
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


def _run(root):
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    return out


@pytest.fixture(scope="module")
def collected(tmp_path_factory):
    pytest.importorskip("pytest_cov")
    return _run(_project(tmp_path_factory.mktemp("isolated"))[0])


def test_only_the_test_whose_child_may_run_unknown_code_is_marked(collected):
    # test_a and test_b share the fixture's isolated child: its code is the script's, known
    assert collected.unrecorded == [T + "test_loader"]


def test_an_isolated_childs_script_is_credited_to_the_tests_using_its_fixture(collected):
    for test in ("test_a", "test_b"):
        watch = collected.coverage[T + test].get("pkg/watch.py", set())
        assert {6, 10, 11} <= watch, (test, watch)  # beat's body, main's body
    assert "pkg/watch.py" not in collected.coverage[T + "test_plain"]
    assert "pkg/watch.py" not in collected.everywhere


def test_a_change_selects_by_what_the_isolated_child_runs(monkeypatch, graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path)
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out = _run(root)
    test_impact.mark_tests(graph, out.listed, str(root), unmark=True)
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    assert test_impact.unrecorded_children(graph) == [T + "test_loader"]
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))

    def tests_for(path, old, new):
        f = root / path
        f.write_text(f.read_text().replace(old, new))
        head = _commit(repo, f"{old} -> {new}")
        res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
        repo.git.reset("--hard", base)
        assert res.exit_code == 0, res.output
        sel = json.loads(res.stdout)
        assert not sel["run_all"], sel["run_all"]
        assert sel["tests"].get(T + "test_loader") == [UNRECORDED]
        return set(sel["tests"]) - {T + "test_loader"}

    # the fixture's users no longer run on every change: each by its own code
    assert tests_for("pkg/lib.py", "return 1", "return 11") == {T + "test_a"}
    assert tests_for("pkg/lib.py", "return 2", "return 22") == {T + "test_b"}
    # a change to the script the isolated child runs selects every test whose fixture started it
    assert tests_for("pkg/watch.py", "return os.getpid()", "return os.getppid()") == {T + "test_a", T + "test_b"}


@pytest.mark.parametrize("argv, script", [
    (["-I", "-S", "{s}"], True),
    (["-IS", "{s}", "arg"], True),
    (["-ISx", "{s}"], False),            # -x skips the line the scan parsed first
    (["-I", "-S", "-"], False),           # stdin, whatever file is named `-`
    (["-I", "-S", "--", "-"], False),
    (["-SI", "-u", "{s}"], True),
    (["-X", "dev", "-I", "-S", "{s}"], False),       # -X pycache_prefix=...: compiled stdlib from elsewhere
    (["-W", "ignore", "-I", "-S", "{s}"], False),    # -W ...::category: imports the category's module
    (["-I", "-S", "--", "{s}"], True),
    (["-I", "{s}"], False),            # site-packages: the project, installed, is importable
    (["-S", "{s}"], False),            # the script's folder and $PYTHONPATH are on the import path
    (["-E", "-s", "-S", "{s}"], False),  # the script's folder still is (no -P)
    (["-I", "-S", "-c", "pass"], False),
    (["-I", "-S", "-m", "json.tool"], False),
    (["-I", "-S", "-i", "{s}"], False),
    (["-I", "-S", "--check-hash-based-pycs", "always", "{s}"], False),
    (["-I", "-S"], False),
])
def test_what_counts_as_an_isolated_script_run(tmp_path, argv, script):
    s = tmp_path / "w.py"
    s.write_text(WATCH)
    (tmp_path / "-").write_text(WATCH)  # a self-contained file named `-`: still not what `-` runs
    got = child_coverage.isolated_script([sys.executable, *(a.replace("{s}", str(s)) for a in argv)],
                                         cwd=str(tmp_path))
    assert (got is not None) == script, got
    if script:
        assert got == (str(s.resolve()), WATCH.count("\n"))


def test_a_relative_script_is_found_from_the_childs_folder(tmp_path):
    (tmp_path / "w.py").write_text(WATCH)
    assert child_coverage.isolated_script([sys.executable, "-I", "-S", "w.py"], cwd=str(tmp_path)) is not None
    assert child_coverage.isolated_script([sys.executable, "-I", "-S", "w.py"], cwd=str(tmp_path / "x")) is None
    assert child_coverage.isolated_script(f"{sys.executable} -I -S w.py") is None  # one string: not parsed
    # only this interpreter, by its path: not a name looked up on PATH, nor a launcher whose #! names one
    assert child_coverage.isolated_script(["python3", "-I", "-S", "w.py"], cwd=str(tmp_path)) is None
    launcher = tmp_path / "launch"
    launcher.write_text(f"#!{sys.executable}\nimport runpy\n")
    launcher.chmod(0o755)
    assert child_coverage.isolated_script([str(launcher), "-I", "-S", "w.py"], cwd=str(tmp_path)) is None
    # an executable given: argv[0] then names what `sys.executable` reports in the child, anything
    assert child_coverage.isolated_script(["ps", "-I", "-S", "w.py"], executable=sys.executable, cwd=str(tmp_path)) is None
    assert child_coverage.isolated_script([str(launcher), "-I", "-S", "w.py"], executable=sys.executable,
                                          cwd=str(tmp_path)) is None
    assert child_coverage.isolated_script([sys.executable, "-I", "-S", "w.py"], cwd=str(tmp_path), shell=True) is None


@pytest.mark.parametrize("source, contained", [
    (WATCH, True),
    ("from __future__ import annotations\nimport os.path, json\n", True),
    ("from collections import abc\n", False),  # only `from __future__` and `from os import path`
    ("getattr(object, 'x', None)\n", True),
    (LOADER, False),                                  # sys.path
    ("import sys\nsys.meta_path.append(None)\n", False),
    ("from sys import path\npath.append('x')\n", False),
    ("from sys import *\n", False),
    ("import pkg\n", False),                          # not the standard library's
    ("from . import x\n", False),
    ("import importlib\nimportlib.import_module('x')\n", False),
    ("import runpy\nrunpy.run_path('x.py')\n", False),
    ("from importlib import util\n", False),
    ("import site\nsite.main()\n", False),
    ("exec(open('x.py').read())\n", False),
    ("eval('1')\n", False),
    ("__import__('os')\n", False),
    ("import builtins\nbuiltins.exec('pass')\n", False),
    ("import sys\ngetattr(sys, 'pa' + 'th')\n", False),
    ("def f(:\n", False),                             # not Python
    ("import sys as s\ns.path.append('x')\n", False),  # sys.path under another name
    ("import os\nos = __import__('sys')\n", False),
    ("import os\nos.path.join('a')\nfrom os import path\n", True),
    ("x: 'subprocess.Popen'\nimport subprocess\ny: subprocess.Popen | None = None\n", False),  # evaluated, kept
    ("from __future__ import annotations\nimport subprocess\ny: subprocess.Popen | None = None\n", True),
    # what it starts: a program that isn't Python, or itself isolated (what it runs is credited)
    ("import subprocess\nsubprocess.run(['/bin/ps', '-p', '1'], capture_output=True)\n", True),
    ("import subprocess\nsubprocess.run(['/usr/bin/kill', '-0', '1'])\n", True),
    # a program by its name is looked up on PATH, where a project folder may come first (#1428)
    ("import subprocess\nsubprocess.run(['ps', '-p', '1'], capture_output=True)\n", False),
    ("import subprocess\nsubprocess.run(['./ps'])\n", False),
    ("import subprocess\nsubprocess.run(['bin/ps'])\n", False),
    ("import subprocess\nsubprocess.run(['/project/bin/ps'])\n", False),
    ("import subprocess\nsubprocess.run(['/bin/../project/ps'])\n", False),
    ("import subprocess\nsubprocess.run(['/usr/bin/python3', 'x.py'])\n", False),
    ("import subprocess, sys\nsubprocess.Popen([sys.executable, '-I', '-S', __file__, 'x'])\n", True),
    ("import subprocess, sys\nsubprocess.Popen([sys.executable, '-I', __file__])\n", False),
    ("import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'pass'])\n", False),
    ("import subprocess\nsubprocess.run(['python3', 'x.py'])\n", False),
    ("import subprocess\nsubprocess.run('python3 x.py', shell=True)\n", False),
    ("import subprocess\nsubprocess.run(['/bin/ps'], executable='/usr/bin/python3')\n", False),
    ("import subprocess, sys\nsubprocess.run(sys.argv[1:])\n", False),
    ("import subprocess\nrun = subprocess.run\n", False),
    ("from subprocess import run\n", False),
    ("import os\nos.system('python3 x.py')\n", False),
    ("import os\nos.execv('/bin/sh', ['sh'])\n", False),
    ("import os, sys\nos.posix_spawn(sys.executable, [], {})\n", False),
    ("import multiprocessing\n", False),
    ("from concurrent import futures\n", False),
    ("import sys\nprint(sys.executable)\n", False),
    # the reviews' cases: whatever could run another file, or start a Python, is counted
    ("from builtins import exec as run\nrun(open('lib.py').read())\n", False),
    ("import doctest\ndoctest.testfile('/x/lib.py', module_relative=False)\n", False),
    ("import pickle\npickle.loads(b'')\n", False),         # not on the allowlist
    ("import subprocess\nsp = subprocess\nsp.run(['python3', '-I', '-S', 'other.py'])\n", False),
    ("import subprocess\nf(subprocess)\n", False),
    ("import subprocess\nsubprocess.Popen(['/bin/ps', '-I', '-S', 'other.py'], 0, 'python3')\n", False),
    ("import subprocess\nsubprocess.run(['/bin/sh', '-c', 'python3 -I -S other.py'])\n", False),
    ("import subprocess\nsubprocess.run(['env', 'python3', 'other.py'])\n", False),
    ("import subprocess, sys\n__file__ = sys.argv[1]\nsubprocess.run([sys.executable, '-I', '-S', __file__])\n", False),
    ("import subprocess, sys\ndef f(__file__):\n    subprocess.run([sys.executable, '-I', '-S', __file__])\n", False),
    ("import subprocess, sys\ndef f():\n    global __file__\n", False),
    ("import sys\ndef __file__():\n    pass\n", False),
    ("import sys\nclass __file__:\n    pass\n", False),
    ("import sys\ntry:\n    pass\nexcept OSError as __file__:\n    pass\n", False),
    ("from os import path as __file__\n", False),
    ("import sys\nmatch sys.argv:\n    case [_, __file__]:\n        pass\n", False),
    ("import sys\nmatch {}:\n    case {**__file__}:\n        pass\n", False),
    ("import sys\ndel __file__\n", False),
    ("import sys\nfor __file__ in sys.argv:\n    pass\n", False),
    # round two
    ("import typing\ntyping.get_type_hints(object)\n", False),
    ("import subprocess\ndef f():\n    import math as subprocess\nsubprocess.run(['python3', 'x.py'])\n", False),
    ("import subprocess\nclass C:\n    x: subprocess.Popen\nC.__annotations__['x'](['python3', 'x.py'])\n", False),
    ("from __future__ import annotations\nimport subprocess\ndef f(p: subprocess.Popen) -> None:\n    pass\n", True),
    ("import subprocess\nsubprocess.run(['/bin/ps'], env={'PATH': '/project/bin'})\n", False),
    ("import subprocess\nsubprocess.run(['/bin/ps'], cwd='/project')\n", False),
    ("import os, subprocess\nsubprocess.run(['/bin/ps'], preexec_fn=os.getpid)\n", False),
    ("import subprocess, sys\nsys.modules['subprocess'].run(['python3', 'x.py'])\n", False),
    ("import subprocess\ndef subprocess():\n    pass\n", False),
    ("import os\ntry:\n    pass\nexcept OSError as os:\n    pass\n", False),
    # round three
    ("from os.path import exists\nexists.__globals__['__builtins__']\n", False),
    ("import os\nos.__class__\n", False),
    ("from os.path import exists\ngetattr(exists, '__globals__')\n", False),
    ("import os, subprocess\nos.environ['PATH'] = '/project/bin'\nsubprocess.run(['/bin/ps'])\n", False),
    ("import os\nos.putenv('PATH', '/project/bin')\n", False),
    ("from os import environ\n", False),
    ("import operator\n", False),
    ("import functools\n", False),
    ("import os, sys\nos._execvpe(sys.argv[1], [sys.argv[1]], {})\n", False),
    ("from os import _execvpe\n", False),
    ("import sys\nsys._getframe().f_globals\n", False),
    ("import sys\ntry:\n    1/0\nexcept Exception:\n    sys.exc_info()[2].tb_frame\n", False),
    ("import os\nx = {'__globals__': 1}\n", False),
    ("import os\ng = getattr\ng(os, 'getpid')\n", False),
    ("import sys\ngetattr(sys, '_getframe')()\n", False),
    ("from dataclasses import inspect\n", False),
    ("import dataclasses\ndataclasses.inspect.get_annotations(print, eval_str=True)\n", False),
    ("import os as s\nfrom subprocess import sys as s\ns.path.insert(0, s.argv[1])\n", False),
    ("import os\nos.sys.path.insert(0, '/project')\n", False),
    ("import os\ngetattr(os, 'sys')\n", False),
    ("import subprocess\nsubprocess.os\n", False),
    ("from __future__ import annotations as a\n", False),
    ("from json import dumps\n", False),
    ("import string, os\nstring.Formatter().get_field('0.__globals__[x]', (os.walk,), {})\n", False),
    ("import os\n'{0.__class__}'.format(os)\n", False),
    ("import shutil, sys\nshutil.copyfile(sys.argv[1], sys.argv[0])\n", False),
    ("import os, sys\nos.replace(sys.argv[1], sys.argv[0])\n", False),
    ("import os, sys\nos.open(sys.argv[0], os.O_WRONLY)\n", False),
    ("import sys\nopen(sys.argv[0], 'w').write('')\n", False),
    ("import sys\nopen(sys.argv[0], mode='a')\n", False),
    ("import io\n", False),
    ("import shutil, sys\nshutil.unpack_archive(sys.argv[1], '.')\n", False),
    ("import shutil, sys\ngetattr(shutil, 'unpack_archive')(sys.argv[1], '.')\n", False),
    ("import os, sys\ngetattr(os, 'open')(sys.argv[0], os.O_WRONLY)\n", False),
    ("import subprocess\ngetattr(subprocess, 'run')(['python3', 'x.py'])\n", False),
    ("import os\nx = getattr(os, 'getpid')()\n", True),
    ("import os, sys\nos.write(3, b'')\n", False),
    ("import os\nos.fdopen(3, 'w')\n", False),
    ("import os\np = os.path\np.os.open('x', 1)\n", False),
    ("import os\nf(os.path)\n", False),
    ("import os\np = getattr(os, 'path')\np.os.open('x', 1)\n", False),
    ("import sys\nsys.breakpointhook()\n", False),
    ("import sys\ntype(open(sys.argv[0], 'rb').raw)\n", False),
    ("import collections, sys\ncollections.__path__ = [sys.argv[1]]\n", False),
    ("import collections.extra\n", False),
    ("import dataclasses\n", False),
    ("import sys\n__annotations__ = {open(sys.argv[1]).read(): int}\n", False),
    ("import sys\nif __name__ == '__main__':\n    print(__file__)\n", True),
    ("import os\nos.getpid = print\n", False),
    ("import os\nclass C:\n    pass\nC.__init__ = print\n", False),
    ("import subprocess\ndef hasattr(x, n):\n    return x\nsp = hasattr(subprocess, 'noop')\n", False),
    ("import os\ngetattr = lambda x, n: x\n", False),
    ("import os\nfor open in [print]:\n    pass\n", False),
    ("import os\ndef f(getattr):\n    pass\n", False),
    ("import sys\nopen(*[sys.argv[0], 'w'])\n", False),
    ("import os\nF = type(os.walk)\nmatch os.walk:\n    case F(__name__=g):\n        pass\n", False),
    ("import os\nmatch 1:\n    case int(real=r):\n        pass\n", False),
    ("import sys\nopen(sys.argv[0], **{'mode': 'w'})\n", False),
    ("import os\n[f for f in os.supports_fd]\n", False),
    ("import os\nos.path.join('a', 'b')\n", True),
    ("import sys\nf = open\nf(sys.argv[0], 'w')\n", False),
    ("import shutil, sys\nshutil.rmtree(sys.argv[1], ignore_errors=True)\n", True),
    ('import sys\n"""What a __del__ would do: a docstring."""\nopen(sys.argv[1]).read()\nopen(sys.argv[1], "rb")\n', True),
    ("import sys\ngetattr(sys.exc_info()[2], 'tb_frame')\n", False),
    ("import os\nos._exit(0)\nclass C:\n    pass\nC._seen = 1\nif __name__ == '__main__':\n    pass\n", True),
    ("import os\nif hasattr(os, 'register_at_fork'):\n    os.register_at_fork(after_in_child=print)\n", True),
])
def test_what_counts_as_a_self_contained_script(tmp_path, source, contained):
    s = tmp_path / "w.py"
    s.write_text(source)
    assert (child_coverage._self_contained(str(s)) is not None) == contained


# Every test uses the fixture, so the child's lines are code every test runs (`everywhere`); one test
# also starts the child itself, so its own coverage holds them too. A constant outside any function
# was then credited to that test alone, though every test reads it through the fixture's child.
SHARED_CONFTEST = CONFTEST.replace('[sys.executable, "-I", "-S",', "[sys.executable, *FLAGS,").replace(
    "import pytest\n", 'import pytest\n\nFLAGS = ["-I", "-S"]\n')
SHARED_TESTS = """\
import os
import subprocess
import sys

from tests.conftest import FLAGS, HERE


def test_reads(watched):
    assert watched


def test_starts_its_own(watched):
    p = subprocess.Popen([sys.executable, *FLAGS, os.path.join(HERE, "pkg", "watch.py")], stdin=subprocess.PIPE)
    p.stdin.close()
    p.wait()
"""


@pytest.mark.parametrize("functions", [True, False], ids=["read-by-its-functions", "module-code-only"])
@pytest.mark.parametrize("isolated", [True, False])
def test_a_constant_every_tests_fixture_child_reads_runs_every_test(monkeypatch, graph, tmp_path, isolated, functions):
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path)
    conftest = SHARED_CONFTEST if isolated else SHARED_CONFTEST.replace('FLAGS = ["-I", "-S"]', "FLAGS = []")
    (root / "tests" / "conftest.py").write_text(conftest)
    (root / "tests" / "test_watched.py").write_text(SHARED_TESTS)
    (root / "pkg" / "watch.py").write_text(WATCH.replace("import sys\n", "import sys\n\nK = 1\n").replace(
        "return os.getpid()", "return os.getpid() + K") if functions else
        "import sys\n\nK = 1\nsys.stdout.write(str(K))\nsys.stdin.read()\n")  # nothing but module code
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out = _run(root)
    assert out.unrecorded == []
    test_impact.mark_tests(graph, out.listed, str(root), unmark=True)
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    watch = root / "pkg" / "watch.py"
    watch.write_text(watch.read_text().replace("K = 1", "K = 2"))
    head = _commit(repo, "K = 2")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout)
    assert sel["run_all"] or {T + "test_reads", T + "test_starts_its_own"} <= set(sel["tests"]), sel


def test_an_option_popen_takes_by_position_is_read_as_such(tmp_path, monkeypatch):
    # `Popen(args, bufsize, executable, ..., cwd)`: a positional cwd (or anything past `executable`)
    # gives the child a directory the credit could not know -- counted, not credited
    script = tmp_path / "w.py"
    script.write_text("import os\n")
    seen = []
    monkeypatch.setattr(child_coverage, "_credit", lambda ctx, s: seen.append(s) or True)
    monkeypatch.setattr(child_coverage, "_count", lambda: seen.append("lost"))
    monkeypatch.setenv(child_coverage.CFG, "x")
    monkeypatch.setenv(child_coverage.CTX, "t")
    child_coverage._popen_started([sys.executable, "-I", "-S", str(script)], (), {})
    child_coverage._popen_started([sys.executable, "-I", "-S", "w.py"],
                                  (-1, None, None, None, None, None, True, False, str(tmp_path)), {})
    child_coverage._popen_started([sys.executable, "-I", "-S", str(script)], (), {"preexec_fn": os.getpid})
    assert seen[0][0] == os.path.realpath(script) and seen[1:] == ["lost", "lost"], seen



def test_an_isolated_script_outside_the_project_keeps_its_test_unrecorded(tmp_path):
    # the coverage keeps no file outside the project: crediting the script there would leave the
    # child neither recorded nor counted lost, so a change to the project file it was copied from
    # (or that copies it) could select nothing
    pytest.importorskip("pytest_cov")
    root, _ = _project(tmp_path)
    outside = tmp_path / "elsewhere" / "watch.py"
    outside.parent.mkdir()
    outside.write_text(WATCH)
    (root / "tests" / "test_outside.py").write_text(
        "import subprocess\nimport sys\n\n\ndef test_outside():\n"
        f"    p = subprocess.Popen([sys.executable, '-I', '-S', {str(outside)!r}], stdin=subprocess.PIPE)\n"
        "    p.stdin.close()\n    p.wait()\n")
    out = _run(root)
    assert sorted(out.unrecorded) == ["tests/test_outside.py::test_outside", T + "test_loader"], out.unrecorded


def test_a_script_is_credited_with_every_line_whatever_its_line_endings(tmp_path):
    s = tmp_path / "w.py"
    s.write_bytes(b"import os\r\r\ndef f():\r    return os.getpid()\r\nf()\n")
    assert child_coverage._self_contained(str(s)) == 5


def test_a_child_that_may_write_its_own_script_stays_counted(tmp_path, monkeypatch):
    # printed to its own script (opened for writing as its output), or handed other descriptors,
    # it could replace the script and start it again: what runs then is not what was credited
    script = tmp_path / "w.py"
    script.write_text("import os\n")
    seen = []
    monkeypatch.setattr(child_coverage, "_credit", lambda ctx, s: seen.append("credited") or True)
    monkeypatch.setattr(child_coverage, "_count", lambda: seen.append("lost"))
    monkeypatch.setenv(child_coverage.CFG, "x")
    monkeypatch.setenv(child_coverage.CTX, "t")
    argv = [sys.executable, "-I", "-S", str(script)]
    with open(script, "r+") as own:
        child_coverage._popen_started(argv, (), {"stdout": own})
        child_coverage._popen_started(argv, (), {"stderr": own.fileno()})
        child_coverage._popen_started(argv, (), {"stdin": own})
    child_coverage._popen_started(argv, (), {"pass_fds": (3,)})
    child_coverage._popen_started(argv, (), {"close_fds": False})
    child_coverage._popen_started(argv, (), {"stdout": -3, "stderr": -3})
    assert seen == ["lost", "lost", "lost", "lost", "lost", "credited"], seen


def test_module_members_are_resolved_on_the_standard_library_only(tmp_path, monkeypatch):
    # a project file named like a stdlib module, first on this process's path: never imported to
    # check a script's `module.attribute` (its import-time code would run in the recording)
    (tmp_path / "colorsys.py").write_text("raise SystemExit('imported')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "colorsys", raising=False)
    assert child_coverage._stdlib_module("colorsys") is None
    assert child_coverage._stdlib_module("json") is sys.modules["json"]



def test_the_embedded_watchdog_stays_self_contained():
    # the session fixture's watchdog (open_embedded) is credited to every DB test only while it
    # qualifies: its `ps` by an absolute system path
    import ast

    from auryn.core import embedded_watchdog
    path = os.path.realpath(embedded_watchdog.__file__)
    with open(path, "rb") as fh:
        tree = ast.parse(fh.read())
    starts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "run" and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"]
    assert len(starts) == 2  # /bin/ps, /usr/bin/ps
    for call in starts:  # what it starts, on any OS
        assert child_coverage._spawns_safely(call, {"subprocess": "subprocess", "sys": "sys"}, set()), ast.unparse(call)
    if os.name == "posix":  # where it runs (watch() starts none elsewhere), as a whole; on Windows its
        # `select` is an extension module outside the stdlib folder, which the check can't vouch for
        assert child_coverage._self_contained(path) is not None


# a project folder ahead of the system's on PATH, holding a `ps` that is a Python script isolated by
# its `#!` (so not measured) and that runs project code: an isolated helper starting `ps` by name
# would start it, unseen (#1428)
PATH_PS = """\
#!{python} -I
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pkg import lib

lib.plain()
"""

PATH_WATCH = """\
import subprocess
import sys

try:
    subprocess.run(["ps"])
except OSError:
    pass
sys.stdin.read()
"""


def test_a_helper_starting_a_program_by_name_keeps_its_tests_unrecorded(tmp_path):
    pytest.importorskip("pytest_cov")
    root, _ = _project(tmp_path)
    ps = root / "bin" / "ps"
    ps.parent.mkdir()
    ps.write_text(PATH_PS.format(python=sys.executable))
    ps.chmod(0o755)
    (root / "pkg" / "watch.py").write_text(PATH_WATCH)
    conftest = root / "tests" / "conftest.py"
    conftest.write_text(conftest.read_text().replace(
        "def watched():\n",
        "def watched():\n    os.environ['PATH'] = os.path.join(HERE, 'bin') + os.pathsep + os.environ['PATH']\n"))
    out = _run(root)
    assert sorted(out.unrecorded) == [T + "test_a", T + "test_b", T + "test_loader"], out.unrecorded


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_the_watchdog_finds_ps_where_bin_ps_cannot_run(monkeypatch, error):
    from auryn.core import embedded_watchdog
    tried = []

    class Done:
        stdout = "server --port 1\n"

    def run(argv, **kw):
        tried.append(argv[0])
        if argv[0] == "/bin/ps":
            raise error(argv[0])
        return Done()

    monkeypatch.setattr(embedded_watchdog.subprocess, "run", run)
    monkeypatch.setattr(embedded_watchdog.os.path, "isdir", lambda p: False)  # a host without /proc
    assert embedded_watchdog._command(123) == "server --port 1"
    assert tried == ["/bin/ps", "/usr/bin/ps"]


def test_the_watchdog_reads_one_source_on_a_host_with_proc(monkeypatch, tmp_path):
    # /proc where there is one, never `ps` there: arming and shutdown compare the same rendering
    import builtins

    from auryn.core import embedded_watchdog
    cmdline = tmp_path / "cmdline"
    cmdline.write_bytes(b"redis-server\0--port\x001\0")
    real_open = builtins.open
    monkeypatch.setattr(embedded_watchdog.os.path, "isdir", lambda p: p == "/proc/self")
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: real_open(
        (cmdline if str(p) == "/proc/123/cmdline" else tmp_path / "gone") if str(p).startswith("/proc/") else p,
        *a, **k))
    monkeypatch.setattr(embedded_watchdog.subprocess, "run", lambda *a, **k: pytest.fail("ran ps"))
    assert embedded_watchdog._command(123) == "redis-server --port 1"
    assert embedded_watchdog._command(456) == ""  # gone
