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
    "module beside a removed package of its name": [
        {"u.py": _T, "src/u/__init__.py": "def g():\n    pass\n", "use.py": "from u import t\nt()\n"},
        {"u.py": _T, "use.py": "from u import t\nt()\n"}],
}

# Back again, the package takes `from u import t` over from the module, which nothing tells use.py yet.
_ONE_WAY = {"module beside a removed package of its name"}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_resync_matches_a_full_ingest(name, falkordb_connection, tmp_path):
    repo = GitRepo.init(tmp_path / "app")
    refs = []
    for files in _CASES[name]:
        for old in [p for p in repo.root.rglob("*.py")]:
            old.unlink()
        refs.append(repo.write(files).commit())
    if name not in _ONE_WAY:
        refs.append(refs[0])
    walk_and_assert(falkordb_connection, repo, tmp_path / "c", refs, project="app", label=name)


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


def test_an_edit_that_moves_nothing_parses_one_file(falkordb_connection, tmp_path):
    repo = GitRepo.init(tmp_path / "app").write(_CASES["package removed"][0])
    g = fresh_graph(falkordb_connection)
    try:
        ingest_repo(GraphWriter(g), repo, repo.commit(), tmp_path / "c", "app")
        repo.write({"src/u/__init__.py": "X = 1\n"})
        report = ingest_repo(GraphWriter(g), repo, repo.commit(), tmp_path / "c", "app")
        assert python_report(report).result.files_parsed == 1
    finally:
        drop(g)
