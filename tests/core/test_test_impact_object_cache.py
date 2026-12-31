"""A result kept on the object it was read from (`cached_property`): when every test makes its own
object, each test reading the value computes it, and its coverage names them all -- a change to it runs
those tests, not every one of its module's users. When the object outlives the test that computed it, or
the recording can't tell, every test that may read it runs, as for any cache. Real pytest runs."""

from __future__ import annotations

import json
import os
import sys

import git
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

    @functools.lru_cache
    def nor(self):
        return len("n")

    @property
    def plain(self):
        return len("oo")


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


class Imported:
    @cached_property
    def nine(self):
        return len("iiiiiiiii")


class Aside:
    @cached_aside
    def ten(self):
        return len("jjjjjjjjjj")
'''
READS = {"one": "Fresh().one == 1", "two": "Fresh().two == 2", "three": "Slotted().three == 3",
         "four": "NoWeak().four == 4", "five": "Cyclic().five == 5", "six": "MODULE.six == 6",
         "eight": "total() == 9", "ten": "Aside().ten == 10",
         "often": "ASKED.often == 12"}
TESTS = ("import pytest\n\nfrom pkg.v import ASKED, MODULE, Aside, Asked, Cyclic, Fresh, NoWeak, Slotted, Unread, Wider, total\n\n\n"
         + "".join(f"def test_{k}_{n}():\n    assert {v}\n\n\n" for k, v in READS.items() for n in "ab")
         + "def test_once_a():\n    assert ASKED.once == 11\n\n\ndef test_once_b():\n    assert Asked().once == 11\n\n\n"
         "def test_plain():\n    assert Unread().plain == 2\n\n\n"
         "def test_other():\n    assert Fresh().other() == 0\n\n\n"
         "class TestWider:\n    @pytest.fixture(scope='class')\n    def wide(self):\n        return Wider()\n\n"
         "    def test_seven_a(self, wide):\n        assert wide.seven == 7\n\n"
         "    def test_seven_b(self, wide):\n        assert wide.seven == 7\n\n\n"
         "def test_nine_a():\n    from pkg.late import NINE\n\n    assert NINE == 9\n\n\n"
         "def test_nine_b():\n    from pkg.late import NINE\n\n    assert NINE == 9\n")
WORDS = {"one": '"a"', "two": '"bb"', "three": '"ccc"', "four": '"dddd"', "five": '"eeeee"', "six": '"ffffff"',
         "seven": '"ggggggg"', "eight": '"hhhhhhhh"', "nine": '"iiiiiiiii"', "ten": '"jjjjjjjjjj"',
         "never": '"m"', "once": '"kkkkkkkkkkk"', "often": '"llllllllllll"'}
FRESH, SHARED = ("one", "two", "three", "five", "once"), ("four", "six", "seven", "eight", "nine", "ten", "often")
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
    rows = graph.ro_query("MATCH (n:Entity) WHERE n._per_object = true RETURN n.name").result_set
    return {n for (n,) in rows} - {"never"}  # (a cached_property no test reads)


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
    # and a property's that two tests read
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
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--merge", *map(str, dirs)])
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


def test_one_no_test_ran_or_that_was_no_cache_when_recorded_adds_no_test(graph, repo):
    """A cache's coverage can lack readers of a value it kept: `never` kept none, and `plain` ran on
    every read. An `lru_cache` keeps today's rule (`nor`)."""
    root, r, base = repo
    _collect(root)
    marked = "MATCH (n:Entity {name: $name}) RETURN n._per_object"
    assert graph.ro_query(marked, {"name": "never"}).result_set == [[True]]
    assert graph.ro_query(marked, {"name": "nor"}).result_set == [[None]]
    text = LIB.replace("    @property\n    def plain", "    @cached_property\n    def plain")
    head = _commit(r, root, {"pkg/v.py": text}, "cache it")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    assert graph.ro_query(marked, {"name": "plain"}).result_set == [[True]]
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0 and "test_plain" in res.stdout, res.output
    for name in ("never", "plain"):  # neither itself, nor as the decorator's line outside any function
        assert f"{name}, which caches" not in res.stdout, res.stdout


def test_a_cache_dropped_and_put_back_since_the_recording_is_still_one(graph, repo):
    root, r, base = repo
    _collect(root)
    six = "    @cached_property\n    def six"
    for text in (LIB.replace(six, "    @property\n    def six"), LIB + "# again\n"):
        head = _commit(r, root, {"pkg/v.py": text}, "toggle")
        ingest.ingest_repository(GraphWriter(graph), str(root), ref=head, project_name="repo", deep="off", embed="off")
    assert _own(graph) == set(FRESH)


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
        w.settle()
        assert lib["Fresh"]().one == 1
    w.settle()
    assert list(_seen(w).values()) == [False] and w.end()


def test_a_result_is_shared_when_its_object_is_alive_as_the_next_test_starts(watch):
    w, lib = watch
    w.settle()
    kept = lib["Fresh"]()
    assert kept.one == 1
    w.settle()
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
