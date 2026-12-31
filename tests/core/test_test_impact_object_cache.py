"""A result kept on the object it was read from (`cached_property`): when every test makes its own
object, each test reading the value computes it, and its coverage names them all -- a change to it runs
those tests, not every one of its module's users. When the object outlives the test that computed it, or
the recording can't tell, every test that may read it runs, as for any cache. Real pytest runs."""

from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import threading
import types

import git
import pluggy
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, object_cache
from auryn.core.graph_client import GraphWriter

pytestmark = pytest.mark.skipif(sys.version_info < (3, 12), reason="watched with sys.monitoring (Python 3.12)")

LIB = '''\
import functools
from functools import cached_property


class stored_property(property):  # another library's: a property that keeps its value itself
    def __set_name__(self, owner, name):
        self.slot = "_cache_" + name

    def __get__(self, obj, owner=None):
        if obj is None:
            return self
        try:
            return getattr(obj, self.slot)
        except AttributeError:
            setattr(obj, self.slot, self.fget(obj))
            return getattr(obj, self.slot)


cached_slot = stored_property
KEPT = {}


class cached_aside:  # keeps the value beside the object, not on it: under a key, another object may read it
    def __init__(self, fn):
        self.fn = fn

    def __get__(self, obj, owner=None):
        if "ten" not in KEPT:
            KEPT["ten"] = self.fn(obj)
        return KEPT["ten"]


class Fresh:
    @cached_property
    def one(self):
        return len("a")

    @cached_slot
    def two(self):
        return len("bb")

    def other(self):
        return 0


class Slotted:
    __slots__ = ("_cache_three", "__weakref__")

    @cached_slot
    def three(self):
        return len("ccc")


class NoWeak:
    __slots__ = ("_cache_four",)

    @cached_slot
    def four(self):
        return len("dddd")


class Cyclic:
    def __init__(self):
        self.me = self

    @cached_property
    def five(self):
        return len("eeeee")


class Module:
    @cached_property
    def six(self):
        return len("ffffff")


MODULE = Module()


class Unread:
    @cached_property
    def never(self):
        return len("m")

    @property
    def plain(self):
        return len("oo")

    @property
    def beneath(self):
        return len("ss")


class Asked:  # a property is asked on every read: who read the shared object's value is known
    @cached_slot
    def once(self):
        return len("kkkkkkkkkkk")

    @cached_slot
    def often(self):
        return len("llllllllllll")


ASKED = Asked()


class Wider:
    @cached_property
    def seven(self):
        return len("ggggggg")


class Under:
    @cached_property
    def eight(self):
        return len("hhhhhhhh")


@functools.cache
def total():
    return Under().eight + 1


@functools.cache
def fill():
    return Unread().beneath


class Imported:
    @cached_property
    def nine(self):
        return len("iiiiiiiii")


class cached_through(functools.cached_property):  # copies a value kept for the process to each object
    def __get__(self, obj, owner=None):
        value = KEPT.get("through")
        if value is None:
            value = KEPT["through"] = self.func(obj)
        obj.__dict__[self.attrname] = value
        return value


class Through:
    @cached_through
    def copied(self):
        return len("ppppppppppppp")


class Hidden:
    @cached_property
    def tardy(self):
        return len("qqqqqqqqqqqqqq")

    @cached_property
    def half(self):
        return len("rrrrrrrrrrrrrrr")


HIDDEN = Hidden()


class Aside:
    @cached_aside
    def ten(self):
        return len("jjjjjjjjjj")
'''
READS = {"one": "Fresh().one == 1", "two": "Fresh().two == 2", "three": "Slotted().three == 3",
         "four": "NoWeak().four == 4", "five": "Cyclic().five == 5", "six": "MODULE.six == 6",
         "eight": "total() == 9", "ten": "Aside().ten == 10",
         "often": "ASKED.often == 12", "copied": "Through().copied == 13", "beneath": "fill() == 2"}
TESTS = ("import pytest\n\nfrom pkg.v import ASKED, MODULE, Aside, Asked, Cyclic, Fresh, HIDDEN, Hidden, NoWeak, Slotted, Through, Unread, Wider, fill, total\n\n\n"
         + "".join(f"def test_{k}_{n}():\n    assert {v}\n\n\n" for k, v in READS.items() for n in "ab")
         + "def test_once_a():\n    assert ASKED.once == 11\n\n\ndef test_once_b():\n    assert Asked().once == 11\n\n\n"
         "def test_plain():\n    assert Unread().plain == 2\n\n\n"
         "@pytest.mark.no_cover\ndef test_late():\n    assert HIDDEN.tardy == 14\n\n\n"
         "def test_half_a():\n    assert Hidden().half == 15\n\n\n"
         "@pytest.mark.no_cover\ndef test_half_b():\n    assert Hidden().half == 15\n\n\n"
         "def test_other():\n    assert Fresh().other() == 0\n\n\n"
         "class TestWider:\n    @pytest.fixture(scope='class')\n    def wide(self):\n        return Wider()\n\n"
         "    def test_seven_a(self, wide):\n        assert wide.seven == 7\n\n"
         "    def test_seven_b(self, wide):\n        assert wide.seven == 7\n\n\n"
         "def test_nine_a():\n    from pkg.late import NINE\n\n    assert NINE == 9\n\n\n"
         "def test_nine_b():\n    from pkg.late import NINE\n\n    assert NINE == 9\n")
WORDS = {"one": '"a"', "two": '"bb"', "three": '"ccc"', "four": '"dddd"', "five": '"eeeee"', "six": '"ffffff"',
         "seven": '"ggggggg"', "eight": '"hhhhhhhh"', "nine": '"iiiiiiiii"', "ten": '"jjjjjjjjjj"',
         "never": '"m"', "once": '"kkkkkkkkkkk"', "often": '"llllllllllll"',
         "copied": '"ppppppppppppp"', "half": '"rrrrrrrrrrrrrrr"'}
FRESH, SHARED = ("one", "two", "three", "five", "once"), ("four", "six", "seven", "eight", "nine", "ten", "often", "copied", "half")
ACTOR = git.Actor("T", "t@example.com")


def _readers(name):
    where = "tests/test_v.py::TestWider::" if name == "seven" else "tests/test_v.py::"
    return {f"{where}test_{name}_{n}" for n in "ab"}


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


def _collect(root, *args):
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "1", *args])
    assert res.exit_code == 0, (res.output, repr(res.exception))


def _partly(root, tmp_path, test):
    (tmp_path / "ids.txt").write_text(test + "\n")
    _collect(root, "--tests", str(tmp_path / "ids.txt"))


@pytest.fixture
def repo(monkeypatch, graph, tmp_path):
    root = tmp_path / "repo"
    r = git.Repo.init(str(root), initial_branch="main")
    base = _commit(r, root, {"pkg/__init__.py": "", "pkg/v.py": LIB, "tests/__init__.py": "", "tests/test_v.py": TESTS,
                             "pkg/late.py": "from pkg.v import Imported\n\nNINE = Imported().nine\n",
                             "pyproject.toml": "[tool.pytest.ini_options]\n",
                             ".gitignore": "__pycache__/\n.coverage*\n"}, "A")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=base, project_name="repo", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *x: (root, graph, None))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
    return root, r, base


def _own(graph):
    return {n for (n,) in graph.ro_query("MATCH (n:Entity) WHERE n._per_object = true RETURN n.name").result_set}


def _select(root, r, base, name):
    text = (root / "pkg/v.py").read_text()
    word = WORDS[name]
    assert text.count(word) == 1
    head = _commit(r, root, {"pkg/v.py": text.replace(word, word[:-1] + 'x"')}, "change")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    r.git.reset("--hard", base)
    assert res.exit_code == 0, res.output
    return set(json.loads(res.stdout[res.stdout.index("{"):])["tests"])


def test_only_the_tests_that_computed_it_run_when_no_object_outlived_its_test(graph, repo):
    root, r, base = repo
    _collect(root)
    assert _own(graph) == set(FRESH)
    for name in FRESH:
        assert _select(root, r, base, name) == _readers(name), name
    # an object at module level, one of a class's fixture, one without weak references, one read by a
    # function cached for the process, one read as a module is imported, one whose value is kept elsewhere,
    # a property's that two tests read, one copied to each object from a value kept for the process, and
    # one a test read with its coverage off
    for name in SHARED:
        assert _readers(name) <= _select(root, r, base, name), name


@pytest.mark.parametrize("how", ["older recording", "older python"])
def test_a_recording_that_cannot_tell_keeps_every_possible_reader(graph, repo, monkeypatch, tmp_path, how):
    root, r, base = repo
    _collect(root)
    if how == "older python":
        stub = tmp_path / "object_cache.py"  # as where there is no sys.monitoring
        with open(object_cache.__file__, encoding="utf-8") as fh:
            stub.write_text(fh.read().replace('getattr(sys, "monitoring", None)', "None"))
        monkeypatch.setattr(object_cache, "__file__", str(stub))
        _collect(root)
    else:
        _collect(root, "--save", str(tmp_path / "saved"))
        side = next((tmp_path / "saved").glob("*.json"))
        doc = json.loads(side.read_text())
        assert doc.pop("per_object")
        side.write_text(json.dumps(doc))
        _merge(root, tmp_path / "saved")
    assert _own(graph) == set()
    assert _readers("two") < _select(root, r, base, "one")


def _merge(root, *dirs):
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), *(x for d in dirs for x in ("--merge", str(d)))])
    assert res.exit_code == 0, (res.output, repr(res.exception))


def test_a_saved_recording_tells_it_too(graph, repo, tmp_path):
    root, _, _ = repo
    _collect(root, "--save", str(tmp_path / "saved"))
    _merge(root, tmp_path / "saved")
    assert _own(graph) == set(FRESH)


def test_recorded_across_processes(graph, repo):
    pytest.importorskip("xdist")
    root, _, _ = repo
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "2"])
    assert res.exit_code == 0, res.output
    assert set(FRESH) <= _own(graph) and not _own(graph) & {"four", "six", "eight", "nine", "ten"}


def test_the_mark_outlives_a_resync_and_goes_with_a_partial_run_that_shares_the_object(graph, repo, tmp_path):
    root, r, base = repo
    _collect(root)
    head = _commit(r, root, {"pkg/v.py": "# moved down\n" + LIB.replace('"a"', '"z"'),
                             "tests/test_v.py": TESTS + "\n\nKEPT = Fresh()\n\n\ndef test_kept():\n    assert KEPT.one == 1\n"},
                   "share it")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    assert _own(graph) == set(FRESH)
    _partly(root, tmp_path, "tests/test_v.py::test_two_a")  # says nothing of the others
    assert _own(graph) == set(FRESH)
    _partly(root, tmp_path, "tests/test_v.py::test_kept")
    assert _own(graph) == set(FRESH) - {"one"}
    _partly(root, tmp_path, "tests/test_v.py::test_one_a")  # not told by a part of the suite
    assert _own(graph) == set(FRESH) - {"one"}


def test_nothing_is_inferred_beyond_what_the_recording_watched(graph, repo):
    """No mark for a cache no test was seen to read (`never`), or whose reader the coverage lacks
    (`tardy`), nor for a property made a cache since: `beneath` ran under another cache, and its
    coverage names the test that filled it, not the others."""
    root, r, _ = repo
    _collect(root)
    text = LIB
    for name in ("plain", "beneath"):
        assert f"    @property\n    def {name}" in text
        text = text.replace(f"    @property\n    def {name}", f"    @cached_property\n    def {name}")
    head = _commit(r, root, {"pkg/v.py": text}, "cache them")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    assert _own(graph) == set(FRESH)


def test_one_a_child_process_ran_is_not_trusted(graph, repo):
    """A worker that outlives the test may keep the object: nothing watches it there."""
    root, r, _ = repo
    child = "import subprocess, sys\n\n\ndef test_child():\n    code = 'from pkg.v import Fresh; assert Fresh().one == 1'\n" \
            "    subprocess.run([sys.executable, '-c', code], check=True)\n"
    head = _commit(r, root, {"tests/test_child.py": child}, "child")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    _collect(root)
    assert _own(graph) == set(FRESH) - {"one"}


def test_one_a_child_process_ran_in_another_shard_is_not_trusted(graph, repo, monkeypatch, tmp_path):
    root, r, _ = repo
    child = "import subprocess, sys\n\n\ndef test_child():\n    code = 'from pkg.v import Fresh; assert Fresh().one == 1'\n" \
            "    subprocess.run([sys.executable, '-c', code], check=True)\n"
    head = _commit(r, root, {"tests/test_child.py": child}, "child")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    for shard in ("v", "child"):  # the child's reads no value in a test's own process: it reports no function
        monkeypatch.setenv("PYTEST_ADDOPTS", f"--ignore=tests/test_{'child' if shard == 'v' else 'v'}.py")
        _collect(root, "--save", str(tmp_path / shard))
    _merge(root, tmp_path / "v", tmp_path / "child")
    assert _own(graph) == set(FRESH) - {"one"}


def test_a_value_read_in_a_wrapper_of_the_setup_is_that_tests(graph, repo):
    """Read again there, by the next test: before any plain setup hook, even one that asks to be first."""
    root, r, _ = repo
    head = _commit(r, root, {
        "tests/conftest.py": "import pytest\nfrom pkg.v import cached_slot\n\n\nclass Slow:\n    @cached_slot\n"
                             "    def late(self):\n        return 'late'\n\n\nKEPT = Slow()\n\n\n"
                             "@pytest.hookimpl(hookwrapper=True, tryfirst=True)\ndef pytest_runtest_setup(item):\n"
                             "    if item.name == 'test_second':\n        assert KEPT.late == 'late'\n    yield\n",
        "tests/test_v.py": "from tests.conftest import KEPT\n\n\ndef test_first():\n    assert KEPT.late == 'late'\n\n\n"
                           "def test_second():\n    pass\n"}, "wrapper")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    _collect(root)
    assert "late" not in _own(graph)


def test_reading_a_recording_loads_no_pytest():
    """Auryn's own process pays for its import otherwise: twice the memory of a small collect."""
    code = "import sys, auryn.core.test_collect; sys.exit('_pytest' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_one_a_plugin_may_have_filled_before_the_watch_is_not_trusted(graph, repo):
    """A plugin the project's own `-p` loads first: its object already holds the value the test reads."""
    root, r, _ = repo
    head = _commit(r, root, {
        "primed.py": "from functools import cached_property\n\n\nclass Early:\n    @cached_property\n    def early(self):\n"
                     "        return len('early')\n\n\nEARLY = Early()\nEARLY.early\n",
        "pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-p primed'\n",
        "tests/test_primed.py": "from primed import EARLY, Early\n\n\ndef test_kept():\n    assert EARLY.early == 5\n\n\n"
                                "def test_fresh():\n    assert Early().early == 5\n"}, "plugin")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    _collect(root)
    assert _own(graph) == set(FRESH)


def test_one_filled_before_the_watch_in_another_shard_is_not_trusted(graph, repo, monkeypatch, tmp_path):
    """That shard's tests read the kept value unseen: it has no read of its own to report."""
    root, r, _ = repo
    head = _commit(r, root, {
        "early.py": "from functools import cached_property\n\n\nclass Early:\n    @cached_property\n    def early(self):\n"
                     "        return len('early')\n\n\nEARLY = Early()\n",
        "primed.py": "from early import EARLY\n\nEARLY.early\n",
        "tests/test_kept.py": "from early import EARLY\n\n\ndef test_kept():\n    assert EARLY.early == 5\n",
        "tests/test_new.py": "from early import Early\n\n\ndef test_new():\n    assert Early().early == 5\n"}, "plugin")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    for shard, options in (("new", "--ignore=tests/test_kept.py"), ("kept", "-p primed --ignore=tests/test_new.py")):
        monkeypatch.setenv("PYTEST_ADDOPTS", options)
        _collect(root, "--save", str(tmp_path / shard))
    _merge(root, tmp_path / "new")
    assert "early" in _own(graph)
    _merge(root, tmp_path / "new", tmp_path / "kept")
    assert "early" not in _own(graph)


def test_the_mark_goes_when_the_cache_becomes_another(graph, repo):
    root, r, _ = repo
    _collect(root)
    text = LIB.replace("    @cached_property\n    def one", "    @functools.lru_cache\n    def one")
    head = _commit(r, root, {"pkg/v.py": text}, "for the process")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    assert _own(graph) == set(FRESH) - {"one"}


def test_a_report_that_leaves_tests_out_tells_nothing(graph, repo):
    """Not even of a function both of whose readers it keeps: what else ran, it can't say."""
    root, _, _ = repo
    (root / ".coveragerc").write_text("[report]\ncontexts = test_one_\n")
    _collect(root)
    assert not graph.ro_query("MATCH (n:Entity) WHERE n._per_object = true RETURN n.name").result_set


def test_the_mark_follows_a_file_that_moves(graph, repo):
    root, r, _ = repo
    _collect(root)
    r.git.mv("pkg/v.py", "pkg/w.py")
    head = _commit(r, root, {"pkg/v.py": "from pkg.w import *\n"}, "move")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    rows = graph.ro_query("MATCH (n:Entity) WHERE n._per_object = true RETURN n.name, n.file_path").result_set
    assert {n for n, p in rows if p.endswith("w.py")} == set(FRESH), rows


def test_a_removed_one_leaves_its_file_to_the_tests_that_computed_it(graph, repo):
    """`_gone_ran`: for one on a shared object, every possible reader's."""
    root, r, _ = repo
    _collect(root)
    gone = {n: LIB.replace(f"    @cached_property\n    def {n}(self):\n        return len({WORDS[n]})\n", "    pass\n")
            for n in ("one", "six")}
    for name, text in gone.items():
        assert text != LIB
        head = _commit(r, root, {"pkg/v.py": text}, f"no {name}")
        ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
        rows = graph.ro_query("MATCH (t:Entity) WHERE t._gone_ran IS NOT NULL RETURN t.name, t._gone_ran").result_set
        had = {t for t, entries in rows if any(name in e.rsplit(":", 1)[-1] for e in entries)}
        want = {f"test_{name}_{n}" for n in "ab"}
        assert had == want if name == "one" else had > want, (name, rows)


# -- the watcher's files ---------------------------------------------------------------------------
def _files(tmp_path, *texts):
    for i, t in enumerate(texts):
        (tmp_path / f"objects.{i}").write_text(t)
    return object_cache.read(str(tmp_path / "objects"), str(tmp_path))


def test_any_process_that_shares_the_object_or_cannot_tell_counts_for_all(tmp_path):
    def rec(shared):
        return json.dumps({"at": [str(tmp_path / "a.py"), 3], "shared": shared, "under": [["/elsewhere/x.py", 1]]}) + "\n"
    start, end = '{"start": true}\n', '{"end": true}\n'
    assert _files(tmp_path, start + rec(False) + end) == {("a.py", 3): set()}
    assert _files(tmp_path, start + rec(False) + end, start + rec(True) + end) == {("a.py", 3): None}
    assert _files(tmp_path, start + rec(False) + end, start + rec(False)) is None  # it crashed
    assert _files(tmp_path, start + rec(False) + end, '{"start": false}\n') is None
    assert _files(tmp_path, start + rec(False) + end, start + '{"at"') is None


def test_nothing_recorded_tells_nothing(tmp_path):
    assert _files(tmp_path) is None


# -- the watcher itself, in this process (a recording runs a copy of it, in another) ------------------
@pytest.fixture
def watch(tmp_path):
    lib = {"__name__": "lib"}
    exec(compile(LIB, str(tmp_path / "lib.py"), "exec"), lib)
    w = object_cache._Watch(None)
    if not w.begin():
        pytest.skip("no free sys.monitoring tool id")
    yield w, lib
    if sys.monitoring.get_tool(w.tool) == "auryn":
        w.end()


def _seen(w) -> dict:
    return {at: at in w.shared for at in w.under}


def test_a_result_is_one_tests_when_its_object_goes_with_the_test(watch):
    w, lib = watch
    for _ in range(2):  # an object of its own for each test
        w.settle("t.py::test")
        assert lib["Fresh"]().one == 1
    w.settle("t.py::test")
    assert list(_seen(w).values()) == [False] and w.end()


def test_a_result_is_shared_when_its_object_is_alive_as_the_next_test_starts(watch):
    w, lib = watch
    w.settle("t.py::test")
    kept = lib["Fresh"]()
    assert kept.one == 1
    w.settle("t.py::test")
    assert list(_seen(w).values()) == [True]


def test_what_took_the_tool_away_is_noticed(watch):
    w, _ = watch
    sys.monitoring.set_events(w.tool, 0)
    assert w.end() is False
    sys.monitoring.free_tool_id(w.tool)


def test_shared_or_untold_in_one_process_wins(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    at, other = [str(root / "a.py"), 3], [str(root / "b.py"), 5]

    def write(n, *records):
        (tmp_path / f"o.{n}").write_text("".join(json.dumps(r) + "\n" for r in records))
    write(1, {"start": True}, {"at": at, "shared": False, "under": [other]}, {"end": True})
    write(2, {"start": True}, {"at": at, "shared": False, "under": []}, {"end": True})
    assert object_cache.read(str(tmp_path / "o"), str(root)) == {("a.py", 3): {("b.py", 5)}}
    write(2, {"start": True}, {"at": at, "shared": True, "under": []}, {"end": True})
    assert object_cache.read(str(tmp_path / "o"), str(root)) == {("a.py", 3): None}
    write(2, {"start": True}, {"at": at, "shared": False, "under": []})  # crashed
    assert object_cache.read(str(tmp_path / "o"), str(root)) is None
    write(2, {"start": False})  # couldn't watch
    assert object_cache.read(str(tmp_path / "o"), str(root)) is None


def test_a_value_read_before_the_first_test_is_shared(watch):
    w, lib = watch
    assert lib["Fresh"]().one == 1
    assert list(_seen(w).values()) == [True]


def test_the_attribute_that_holds_the_value_is_the_functions():
    class Holder:
        pass

    def held(name):
        obj, value = Holder(), object()
        setattr(obj, name, value)
        return object_cache._kept_on(obj, value, None, "ten")
    assert all(held(n) for n in ("ten", "_ten", "__ten", "_cache_ten", "_Holder__ten"))
    assert not any(held(n) for n in ("ten_extra", "_ten_extra", "often", "_often", "my_ten"))


def test_a_reader_the_coverage_does_not_name_makes_it_shared(tmp_path):
    rec = {"at": [str(tmp_path / "a.py"), 4], "shared": False, "lines": [3, 4], "tests": ["t::a", "t::b"], "under": []}
    (tmp_path / "objects.1").write_text("".join(json.dumps(r) + "\n" for r in ({"start": True}, rec, {"end": True})))
    ran = {("t::a", "a.py"): {3}, ("t::b", "a.py"): {1, 9}}

    def read():
        return object_cache.read(str(tmp_path / "objects"), str(tmp_path),
                                 lambda t, p, lines: bool(ran[t, p] & set(lines)))
    assert read() == {("a.py", 4): None}
    ran["t::b", "a.py"].add(4)
    assert read() == {("a.py", 4): set()}


@pytest.mark.skipif(not hasattr(os, "register_at_fork"), reason="no fork here")
def test_an_object_alive_at_a_fork_is_shared(watch):
    w, lib = watch
    for _ in range(2):  # as os.fork calls it, without a fork of this process
        w.settle("t.py::test")
        kept = lib["Fresh"]()
        assert kept.one == 1 and kept.two == 2
        w._fork()
        del kept
    w.settle()
    assert list(_seen(w).values()) == [True, True]


def test_a_process_has_told_all_by_the_end_of_its_session(watch, tmp_path, monkeypatch):
    """pytest-xdist may kill a worker right after: nothing would be told, now and then."""
    w, lib = watch
    monkeypatch.setenv(object_cache.OUT, str(tmp_path / "objects"))
    monkeypatch.setattr(object_cache, "_watch", w)
    w.settle("t.py::test")
    assert lib["Fresh"]().one == 1
    object_cache._write({"start": True})
    object_cache.pytest_sessionfinish(types.SimpleNamespace(config=w.config))
    w.tool = 4  # (freed: the fixture looks it up)
    assert list(object_cache.read(str(tmp_path / "objects"), str(tmp_path)).values()) == [set()]


def test_an_object_that_may_come_back_as_it_is_collected_is_shared(watch):
    w, lib = watch
    kept = []

    class Back(lib["Cyclic"]):
        def __del__(self):
            kept.append(self)
    w.settle("t.py::test")
    assert Back().five == 5
    w.settle()
    gc.collect()
    assert kept and list(_seen(w).values()) == [True]


@pytest.mark.parametrize("folder", ["pluggy", "_pytest"])
def test_a_checkout_named_as_the_runner_hides_no_caller(watch, folder):
    w, lib = watch
    code = compile("def outer(fresh):\n    return fresh.one\n", f"/x/{folder}/lib.py", "exec")
    exec(code, lib)
    w.settle("t.py::test")
    assert lib["outer"](lib["Fresh"]()) == 1
    assert "outer" in {c.co_name for codes in w.under.values() for c in codes}


def test_a_hook_the_project_calls_with_pluggy_hides_no_caller(watch):
    w, lib = watch

    class Hooks:
        @pluggy.HookspecMarker("app")(firstresult=True)
        def value(self, obj):
            pass

    class Plugin:
        @pluggy.HookimplMarker("app")
        def value(self, obj):
            return obj.one
    app = pluggy.PluginManager("app")
    app.add_hookspecs(Hooks)
    app.register(Plugin())

    def outer(fresh):
        return app.hook.value(obj=fresh)
    w.settle("t.py::test")
    assert outer(lib["Fresh"]()) == 1
    assert outer.__code__ in {c for codes in w.under.values() for c in codes}


def test_pytests_own_helpers_hide_no_caller(watch):
    w, lib = watch

    def fail(fresh):
        raise ValueError(fresh.one)

    def outer(fresh):
        return pytest.raises(ValueError, fail, fresh)
    w.settle("t.py::test")
    outer(lib["Fresh"]())
    assert outer.__code__ in {c for codes in w.under.values() for c in codes}


def test_a_value_read_in_another_thread_is_shared(watch):
    """Its stack doesn't show what started it: a function cached for the process, maybe."""
    w, lib = watch
    w.settle("t.py::test")
    thread = threading.Thread(target=lambda: lib["Fresh"]().one)
    thread.start()
    thread.join()
    w.settle()
    assert list(_seen(w).values()) == [True]


def test_a_class_with_its_own_attribute_lookup_may_answer_unseen(watch):
    w, lib = watch

    class Direct(lib["Asked"]):
        def __getattribute__(self, name):
            own = object.__getattribute__(self, "__dict__")
            return own.get("_cache_" + name) or object.__getattribute__(self, name)
    w.settle("t.py::test")
    kept = Direct()
    assert kept.once == 11
    w.settle()
    assert kept.once == 11 and list(_seen(w).values()) == [True]
