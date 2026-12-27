"""Python: a file's scope depends on which folders have an `__init__.py`, so adding or removing one
renames modules that didn't change, and a removed file's nodes are under the name it had then.

Each case walks one graph through the trees and back, comparing it with a full ingest at every step.
"""

from __future__ import annotations

import pytest

from auryn.core.graph_client import GraphWriter
from sync._helpers import (
    GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir, ingest_repo, python_report, walk_and_assert,
)

_T = "def t():\n    pass\n"
_USE = "from u.e import t\n\ndef go():\n    t()\n"

_LEFT, _RIGHT = "def left():\n    pass\n", "def right():\n    pass\n"
_CALLS = "from lib import f\nf()\n"
_USES_V = "from v.m import t\nt()\n"
_TWO = {"a/u/__init__.py": "", "a/u/e.py": _LEFT, "b/u/__init__.py": "", "b/u/e.py": _RIGHT}

_CASES = {
    # click's tests/test_utils/ -> tests/test_utils.py: `tests` has no __init__.py
    "package becomes a module": [
        {"tests/u/__init__.py": "", "tests/u/e.py": _T, "tests/z.py": _T}, {"tests/u.py": _T, "tests/z.py": _T}],
    "package removed": [
        {"src/u/__init__.py": "", "src/u/e.py": _T, "use.py": _USE}, {"use.py": _USE}],
    "one module of the package removed": [
        {"src/u/__init__.py": "", "src/u/e.py": _T, "src/u/k.py": _T, "use.py": _USE},
        {"src/u/__init__.py": "", "src/u/k.py": _T, "use.py": _USE}],
    "package moved": [
        {"src/u/__init__.py": "", "src/u/e.py": _T, "use.py": _USE},
        {"lib/v/__init__.py": "", "lib/v/e.py": _T, "use.py": _USE}],
    # e.py and s/f.py don't change, but `u.e` becomes `src.u.e`
    "only the __init__.py removed": [
        {"src/u/__init__.py": "", "src/u/e.py": "from . import k\n" + _T, "src/u/k.py": _T, "use.py": _USE},
        {"src/u/e.py": "from . import k\n" + _T, "src/u/k.py": _T, "use.py": _USE}],
    "a parent's __init__.py removed": [
        {"p/u/__init__.py": "", "p/__init__.py": "", "p/u/e.py": _T, "p/k.py": "from p.u.e import t\nt()\n"},
        {"p/u/__init__.py": "", "p/u/e.py": _T, "p/k.py": "from p.u.e import t\nt()\n"}],
    # both files are module `u.e`: the one that stays must keep it
    "one of two same-named packages removed": [
        {"a/u/__init__.py": "", "a/u/e.py": _T, "b/u/__init__.py": "", "b/u/e.py": _T, "use.py": _USE},
        {"b/u/__init__.py": "", "b/u/e.py": _T, "use.py": _USE}],
    # the two write one Module, which stores one file path: whichever it is, both files' functions follow
    **{f"one of two same-named packages loses its __init__.py ({x})": [
        {"a/u/__init__.py": "", "a/u/e.py": _LEFT, "b/u/__init__.py": "", "b/u/e.py": _RIGHT, "use.py": "import u.e\n"},
        {f"{x}/u/__init__.py": "", "a/u/e.py": _LEFT, "b/u/e.py": _RIGHT, "use.py": "import u.e\n"}] for x in "ab"},
    # ...and with a subpackage: the removed `a/p/u/__init__.py` was `p.u` only because `a/p` was a package too
    **{f"one of two same-named nested packages removed ({x})": [
        {f"{d}/p/{f}": t for d, fn in (("a", _LEFT), ("b", _RIGHT))
         for f, t in {"__init__.py": "", "u/__init__.py": "", "u/e.py": fn}.items()} | {"use.py": "import p.u.e\n"},
        {f"{x}/p/__init__.py": "", f"{x}/p/u/__init__.py": "", f"{x}/p/u/e.py": {"a": _LEFT, "b": _RIGHT}[x],
         "use.py": "import p.u.e\n"}] for x in "ab"},
    # k.py is `p.k` either way, but in no package without the __init__.py
    "the package holding a module of unchanged name": [
        {"p/__init__.py": "", "p/k.py": _T, "use.py": "from p.k import t\nt()\n"},
        {"p/k.py": _T, "use.py": "from p.k import t\nt()\n"}],
    # two files of one dotted name and no __init__.py that changes: every stage has to take both
    "one of two same-named modules edited": [
        {**_TWO, "use.py": "import u.e\n"}, {**_TWO, "a/u/e.py": _LEFT + "x = 1\n", "use.py": "import u.e\n"}],
    "what two same-named modules call changed": [
        {**_TWO, "a/u/e.py": _CALLS + _LEFT, "b/u/e.py": _CALLS + _RIGHT, "lib.py": "def f():\n    pass\n"},
        {**_TWO, "a/u/e.py": _CALLS + _LEFT, "b/u/e.py": _CALLS + _RIGHT, "lib.py": "def f(a):\n    pass\n"}],
    "a package renamed under two same-named modules calling it": [
        {**_TWO, "a/u/e.py": _USES_V + _LEFT, "b/u/e.py": _USES_V + _RIGHT, "s/v/__init__.py": "", "s/v/m.py": _T},
        {**_TWO, "a/u/e.py": _USES_V + _LEFT, "b/u/e.py": _USES_V + _RIGHT, "s/v/m.py": _T}],
    "module beside a removed package of its name": [
        {"u.py": _T, "src/u/__init__.py": "def g():\n    pass\n", "use.py": "from u import t\nt()\n"},
        {"u.py": _T, "use.py": "from u import t\nt()\n"}],
}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_resync_matches_a_full_ingest(name, falkordb_connection, tmp_path):
    repo = GitRepo.init(tmp_path / "app")
    refs = []
    for files in _CASES[name]:
        for old in [p for p in repo.root.rglob("*.py")]:
            old.unlink()
        refs.append(repo.write(files).commit())
    walk_and_assert(falkordb_connection, repo, tmp_path / "c", [*refs, refs[0]], project="app", label=name)


_BROKEN = "def t(:\n"
_PKG = {"src/u/__init__.py": "", "src/u/e.py": _T, "src/u/k.py": _T, "use.py": _USE}
_GONE = {p: t for p, t in _PKG.items() if p != "src/u/__init__.py"}
_SUB = {**_PKG, "src/u/w/__init__.py": _T}

# (before, a file that moves doesn't parse, what must still be there, then)
_BROKEN_MOVES = {
    "repaired": (_PKG, {**_GONE, "src/u/e.py": _BROKEN}, "u.e.t", {**_GONE, "src/u/e.py": _T + "x = 1\n"}),
    "edited elsewhere, then repaired": (
        _PKG, {**_GONE, "src/u/e.py": _BROKEN}, "u.e.t", {**_GONE, "src/u/e.py": _BROKEN, "src/u/k.py": "x = 1\n"}, _GONE),
    "deleted": (_PKG, {**_GONE, "src/u/e.py": _BROKEN}, "u.e.t", {p: t for p, t in _GONE.items() if p != "src/u/e.py"}),
    "package restored": (_PKG, {**_GONE, "src/u/e.py": _BROKEN}, "u.e.t", _PKG),
    "package added": (_GONE, {**_PKG, "src/u/e.py": _BROKEN}, "src.u.e.t", _PKG),
    # its old id `u.w` continues `u`'s, which goes
    "a subpackage": (_SUB, {**_GONE, "src/u/w/__init__.py": _BROKEN}, "u.w.t", {**_GONE, "src/u/w/__init__.py": _T}),
    # no move: `u.e` keeps what both files wrote, though the other one parses
    "one of two same-named modules": (
        _TWO, {**_TWO, "a/u/e.py": _BROKEN}, "u.e.left", {**_TWO, "a/u/e.py": _BROKEN, "b/u/e.py": _RIGHT + "x = 1\n"}, _TWO),
}


@pytest.mark.parametrize("route", ["commit", "save"])
@pytest.mark.parametrize("name", sorted(_BROKEN_MOVES))
def test_a_file_that_moves_unparsed_keeps_its_last_good_graph(name, route, falkordb_connection, tmp_path):
    before, broken, kept, *later = _BROKEN_MOVES[name]
    g = _walk(falkordb_connection, tmp_path, route, before, broken)
    try:
        names = _functions(g)
        assert kept in names, names
        _walk(falkordb_connection, tmp_path, route, *later, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, route), dump(g), name)
    finally:
        drop(g)


def test_a_file_that_leaves_a_shared_scope_unparsed_loses_its_symbols_until_it_parses(falkordb_connection, tmp_path):
    """`u.e` stays b/u/e.py's, so it can't keep a/u/e.py's last-good symbols: nothing would say, once a/u/e.py
    parses as `a.u.e`, which of them to remove."""
    moved = {p: t for p, t in _TWO.items() if p != "a/u/__init__.py"}
    g = _walk(falkordb_connection, tmp_path, "commit", _TWO, {**moved, "a/u/e.py": _BROKEN})
    try:
        names = _functions(g)
        assert names == {"u.e.right"}
        _walk(falkordb_connection, tmp_path, "commit", moved, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, "commit"), dump(g), "repaired")
    finally:
        drop(g)


@pytest.mark.parametrize("route", ["commit", "save"])
def test_a_broken_init_that_comes_and_goes_moves_its_modules_back(route, falkordb_connection, tmp_path):
    """No node ever named `src/u/__init__.py`, yet `e.py` was `u.e` while it was there."""
    g = _walk(falkordb_connection, tmp_path, route, _GONE, {**_GONE, "src/u/__init__.py": _BROKEN})
    try:
        assert _functions(g) == {"u.e.t", "u.k.t", "use.go"}
        _walk(falkordb_connection, tmp_path, route, _GONE, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, route), dump(g), "init gone again")
    finally:
        drop(g)


@pytest.mark.parametrize("route", ["commit", "save"])
def test_a_new_file_that_never_parsed_keeps_nothing_of_the_one_whose_name_it_takes(route, falkordb_connection, tmp_path):
    """`a/u/e.py` and `a.u.e.py` are both `a.u.e`, but only the deleted one is in the graph."""
    use = {"use.py": "from a.u.e import left\nleft()\n"}
    g = _walk(falkordb_connection, tmp_path, route, {"a/u/e.py": _LEFT, **use}, {"a.u.e.py": _BROKEN, **use})
    try:
        assert _functions(g) == set()
        _walk(falkordb_connection, tmp_path, route, {"a.u.e.py": _RIGHT, **use}, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, route), dump(g), "repaired")
    finally:
        drop(g)


@pytest.mark.parametrize("route", ["commit", "save"])
@pytest.mark.parametrize("gone, stays", ["ab", "ba"])
def test_a_broken_file_keeps_a_scope_it_shares_with_a_deleted_one(gone, stays, route, falkordb_connection, tmp_path):
    """The Module names one of the two files, so for one of these cases it isn't the one that stays."""
    name = {"a": "left", "b": "right"}[stays]
    tree = {**_TWO, "use.py": f"from u.e import {name}\n\ndef go():\n    {name}()\n"}
    left = {p: t for p, t in tree.items() if not p.startswith(f"{gone}/")}
    g = _walk(falkordb_connection, tmp_path, route, tree, {**tree, f"{stays}/u/e.py": _BROKEN},
              {**left, f"{stays}/u/e.py": _BROKEN})
    try:
        assert f"u.e.{name}" in _functions(g)
        calls = "MATCH (:Function {qualified_name: 'use.go'})-[:CALLS]->(t) RETURN t.qualified_name"
        assert g.ro_query(calls).result_set == [[f"u.e.{name}"]]
        _walk(falkordb_connection, tmp_path, route, left, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, route), dump(g), "repaired")
    finally:
        drop(g)


_APART = {p: t for p, t in _TWO.items() if not p.endswith("__init__.py")}  # a.u.e and b.u.e


@pytest.mark.parametrize("route", ["commit", "save"])
@pytest.mark.parametrize("before, right", [({**_APART, "b/u/__init__.py": ""}, "u.e.right"), (_APART, "b.u.e.right")],
                         ids=["joins", "both move"])
@pytest.mark.parametrize("later", ["repaired", "deleted", "its package deleted", "moved back"])
def test_a_file_that_moves_beside_a_broken_one_keeps_its_symbols(later, before, right, route, falkordb_connection, tmp_path):
    """`a/u/e.py` becomes `u.e`, which waits for b/u/e.py to parse: until then its symbols stay in `a.u.e`."""
    last = {"repaired": _TWO, "deleted": {p: t for p, t in _TWO.items() if p != "b/u/e.py"},
            "its package deleted": {p: t for p, t in _TWO.items() if p.startswith("a/")}, "moved back": before}[later]
    broken = {**_TWO, "b/u/e.py": _BROKEN}
    g = _walk(falkordb_connection, tmp_path, route, before, {**before, "b/u/e.py": _BROKEN}, broken)
    try:
        assert _functions(g) == {"a.u.e.left", right}
        _walk(falkordb_connection, tmp_path, route, {**broken, "z.py": "x = 1\n"}, {**last, "z.py": "x = 1\n"}, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, route), dump(g), later)
    finally:
        drop(g)


def test_a_broken_file_that_leaves_a_scope_with_another_loses_its_symbols_until_it_parses(falkordb_connection, tmp_path):
    """Both leave `u.e`. a/u/e.py takes it along to `a.u.e`; keeping it for b/u/e.py would keep `left` twice."""
    g = _walk(falkordb_connection, tmp_path, "commit", _TWO, {**_APART, "b/u/e.py": _BROKEN})
    try:
        assert _functions(g) == {"a.u.e.left"}
        _walk(falkordb_connection, tmp_path, "commit", _APART, graph=g)
        assert_graphs_equal(_full(falkordb_connection, tmp_path, "commit"), dump(g), "repaired")
    finally:
        drop(g)


def _functions(g) -> set[str]:
    """The project's own: `use.py` leaves an extern:// placeholder of the same name when one goes."""
    return {r[0] for r in g.ro_query("MATCH (f:Function) WHERE f.id STARTS WITH 'python://' "
                                     "RETURN f.qualified_name").result_set}


def _walk(conn, tmp_path, route, *states, graph=None):
    """Move one graph through these trees, by commits or by saves."""
    root = tmp_path / "app"
    g = graph if graph is not None else fresh_graph(conn)
    repo = GitRepo(root) if root.exists() else GitRepo.init(root)
    for i, files in enumerate(states):
        for old in root.rglob("*.py"):
            old.unlink()
        repo.write(files)
        if route == "commit" or (graph is None and i == 0):
            repo.commit()
        if route == "commit":
            ingest_repo(GraphWriter(g), repo, "HEAD", tmp_path / "c", "app")
        else:
            ingest_dir(GraphWriter(g), root, "app")
    return g


def _full(conn, tmp_path, route):
    root, g = tmp_path / "app", fresh_graph(conn)
    try:
        if route == "commit":
            ingest_repo(GraphWriter(g), GitRepo(root), "HEAD", tmp_path / "c", "app")
        else:
            ingest_dir(GraphWriter(g), root, "app")
        return dump(g)
    finally:
        drop(g)


def test_working_tree_resync_matches_a_full_ingest(falkordb_connection, tmp_path):
    """The file-save route sees an added `__init__.py` as modified."""
    repo = GitRepo.init(tmp_path / "app").write({"src/u/e.py": _T, "use.py": _USE})
    repo.commit()
    synced = fresh_graph(falkordb_connection)
    try:
        ingest_dir(GraphWriter(synced), repo.root, "app")
        for step in ("add", "remove"):
            if step == "add":
                repo.write({"src/u/__init__.py": ""})
            else:
                repo.rm("src/u/__init__.py")
            ingest_dir(GraphWriter(synced), repo.root, "app")
            full = fresh_graph(falkordb_connection)
            ingest_dir(GraphWriter(full), repo.root, "app")
            assert_graphs_equal(dump(full), dump(synced), step)
            drop(full)
    finally:
        drop(synced)


def test_another_projects_modules_are_not_touched(falkordb_connection, tmp_path):
    """`app/lib`'s ids continue `app`'s, and the two hold files of the same path."""
    files = {"src/u/__init__.py": "", "src/u/e.py": _T}
    app = GitRepo.init(tmp_path / "1").write({**files, "m.py": "x = 1\n"})
    lib = GitRepo.init(tmp_path / "2").write(files)
    g = fresh_graph(falkordb_connection)
    try:
        ingest_repo(GraphWriter(g), app, app.commit(), tmp_path / "c", "app")
        ingest_repo(GraphWriter(g), lib, lib.commit(), tmp_path / "c", "app/lib")
        before = dump(g, "python://app/lib")
        ingest_repo(GraphWriter(g), app, app.rm("src/u/__init__.py").commit(), tmp_path / "c", "app")
        assert before[0] and dump(g, "python://app/lib") == before
        assert g.query("MATCH (m:Module {id: 'python://app/module/src.u.e'}) RETURN count(m)").result_set == [[1]]
    finally:
        drop(g)


_KEPT = {"src/u/__init__.py": "", "src/u/e.py": _T, "src/u/k.py": _T, "use.py": _USE}


@pytest.mark.parametrize("ingest", ["commit", "save"])
@pytest.mark.parametrize("change", [
    {"src/u/__init__.py": "X = 1\n"},
    {"src/v/__init__.py": "", "src/v/n.py": _T},  # a new package in a new folder
    {"src/u/w/__init__.py": "", "src/u/w/n.py": _T},
], ids=["edited", "new", "new-nested"])
def test_a_change_that_moves_no_file_stays_incremental(change, ingest, falkordb_connection, tmp_path):
    repo = GitRepo.init(tmp_path / "app").write(_KEPT)
    first = repo.commit()
    g = fresh_graph(falkordb_connection)

    def sync(ref):
        if ingest == "save":
            return ingest_dir(GraphWriter(g), repo.root, "app")
        return ingest_repo(GraphWriter(g), repo, ref or repo.commit(), tmp_path / "c", "app")

    try:
        sync(first)
        repo.write(change)
        assert python_report(sync(None)).result.files_parsed == len(change)
    finally:
        drop(g)


def test_a_save_after_a_boundary_moved_is_incremental_again(falkordb_connection, tmp_path):
    """The diff against the last commit reports the deleted `__init__.py` on every save until the next one."""
    repo = GitRepo.init(tmp_path / "app").write(_KEPT)
    repo.commit()
    g = fresh_graph(falkordb_connection)
    try:
        ingest_dir(GraphWriter(g), repo.root, "app")
        repo.rm("src/u/__init__.py")
        assert python_report(ingest_dir(GraphWriter(g), repo.root, "app")).result.files_parsed == 3
        repo.write({"use.py": _USE + "\nx = 1\n"})
        assert python_report(ingest_dir(GraphWriter(g), repo.root, "app")).result.files_parsed == 1
    finally:
        drop(g)
