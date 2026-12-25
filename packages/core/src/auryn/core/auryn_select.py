"""A pytest plugin that runs only the selected tests: `auryn tests-for --pytest-plugin DIR` writes
this file to DIR, beside the selection (`auryn_tests.txt`) and its test files
(`auryn_test_files.txt`). Standard library only: it runs in the project's environment, where Auryn
usually isn't installed. pytest 7 or newer.

    PYTHONPATH=DIR pytest -p auryn_select

Run pytest as the job always does, without the test ids: the plugin collects only the selected test
files (every other test file and folder is ignored, so nothing else is imported) and deselects every
collected test the selection doesn't list. A module skipped at import (`pytest.importorskip`, an
optional dependency this environment lacks) is then reported as skipped, where pytest given the
ids stops with "found no collectors"; and the ids never pass through a command line (no length
limit, no `[...]` in a path argument, which pytest 9 refuses). Paths given to pytest still work:
the plugin narrows what they collect. A listed id keeps:

- that test, with all its parameter cases (`f.py::test_x[1]` keeps `f.py::test_x[2]` too);
- every test of a class, a file or a folder (`f.py::TestX`, `f.py`, `tests/unit`).

Ids are repository-relative (`/` on every platform). pytest's node ids are relative to its rootdir,
which can be a folder below the repository: a test matches by either. When the selection names tests
but none is left to run (all of them deselected, or their modules skipped in this environment),
pytest's exit code 5 ("no tests collected") becomes 0. An error, in collection or in a test, still
fails the run.

The selection is read from $AURYN_TESTS_FILE, else from `auryn_tests.txt` beside this file. One id
per line; blank lines and lines starting with `#` are ignored. A missing file is an error (exit 4),
never a run of everything or nothing. `python auryn_select.py --files TESTS_FILE` prints the test
files of a selection, one per line."""

from __future__ import annotations

import os
import sys

TESTS_FILE = "auryn_tests.txt"
TEST_FILES_FILE = "auryn_test_files.txt"
ENV = "AURYN_TESTS_FILE"
_NO_TESTS_COLLECTED = 5

_state: dict = {}


def bare(tid: str) -> str:
    """A test id without its parameter case. The case starts at the first `[` after the path, which
    can hold brackets itself (`tests/[one]/test_x.py::test_x[1]`)."""
    if not tid.endswith("]"):
        return tid
    i = tid.find("[", tid.find("::") + 1)
    if i < 0:  # no path: the only `::` is in the parameters
        i = tid.find("[")
    return tid[:i] if i >= 0 else tid


def normalize(tid: str) -> str:
    """`/` in the id's path (a Windows `\\`), without a leading `./`. The rest (the test's name,
    its parameters) is left as it is."""
    path, sep, rest = tid.partition("::")
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path + sep + rest


def read_tests(path: str) -> list[str]:
    """The ids of a selection file."""
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        return [normalize(s) for s in (line.strip() for line in fh) if s and not s.startswith("#")]


def selected_files(ids) -> list[str]:
    """The Python test files of a selection: each id's path, when it is a `.py` file. A
    selection may hold other runners' ids too (`go`, `cargo`): those are left out."""
    files = {normalize(t).split("::", 1)[0] for t in ids}
    return sorted(f for f in files if f.endswith(".py"))


def keeps(whole: set[str], key: str) -> bool:
    """The test, its class, its file or a folder above it is listed (`whole`: the listed ids, as
    they are and without their parameter cases)."""
    parts = bare(key).split("::")
    if any("::".join(parts[:n]) in whole for n in range(len(parts), 0, -1)):
        return True
    folders = parts[0].split("/")
    return any("/".join(folders[:n]) in whole for n in range(1, len(folders)))


def _repo_root(start: str) -> str | None:
    """The nearest folder at or above `start` holding `.git` (a folder, or a worktree's file)."""
    here = os.path.abspath(start)
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return here
        up = os.path.dirname(here)
        if up == here:
            return None
        here = up


def _keys(item, roots: list[str]) -> set[str]:
    """The ids `item` may be listed under: its node id (rootdir-relative), and its file's path
    relative to the repository (or where pytest was started), with the rest of the node id."""
    nodeid = normalize(item.nodeid)
    path = getattr(item, "path", None)
    if path is None:
        return {nodeid}
    _, sep, rest = nodeid.partition("::")
    return {nodeid} | {rel + sep + rest for rel in _rel(path, roots)}


def _rel(path, roots: list[str]):
    """`path` relative to each root it is under, with `/`."""
    for root in roots:
        try:
            rel = os.path.relpath(str(path), root)
        except ValueError:  # another drive (Windows)
            continue
        if rel != ".." and not rel.startswith(".." + os.sep):
            yield rel.replace(os.sep, "/")


def pytest_configure(config):
    path = os.environ.get(ENV) or os.path.join(os.path.dirname(os.path.abspath(__file__)), TESTS_FILE)
    try:
        ids = read_tests(path)
    except OSError as e:
        import pytest

        raise pytest.UsageError(f"auryn_select: can't read the selection {path}: {e}") from e
    # the repository's root, and pytest's rootdir (node ids); outside a git checkout, where
    # pytest was started stands in for the root
    repo = _repo_root(str(config.rootpath)) or _repo_root(str(config.invocation_params.dir))
    roots = [r for r in dict.fromkeys([repo or os.path.abspath(str(config.invocation_params.dir)),
                                       os.path.abspath(str(config.rootpath))])]
    paths = {t.split("::", 1)[0] for t in ids}  # the selected files (or folders)
    folders = {"."}
    for p in paths:
        parts = p.split("/")
        folders.update("/".join(parts[:n]) for n in range(1, len(parts)))
    _state.update(path=path, ids=ids, whole=set(ids) | {bare(t) for t in ids}, roots=roots, paths=paths, folders=folders)


def pytest_ignore_collect(collection_path, config):
    """Leave out a test file the selection doesn't name, and a folder holding none (a folder
    the selection names is collected whole). None: pytest's own rules decide."""
    if "paths" not in _state:
        return None
    rels = list(_rel(collection_path, _state["roots"]))
    if not rels:
        return None  # outside the repository: not ours to judge
    paths = _state["paths"]
    for r in rels:
        parts = r.split("/")
        if any("/".join(parts[:n]) in paths for n in range(1, len(parts) + 1)):
            return None  # selected, or inside a selected folder
    if collection_path.is_dir():
        return None if any(r in _state["folders"] for r in rels) else True
    name = collection_path.name
    if name.endswith(".py") and name not in ("conftest.py", "__init__.py"):
        return True
    return None  # another kind of file: its tests, if any, are deselected item by item


def pytest_report_header(config):
    if "ids" in _state:
        return f"auryn_select: {len(_state['ids'])} selected test ids from {_state['path']}"
    return None


def pytest_collection_modifyitems(session, config, items):
    if "whole" not in _state:
        return
    whole, roots = _state["whole"], _state["roots"]
    kept, dropped = [], []
    for item in items:
        (kept if any(keeps(whole, k) for k in _keys(item, roots)) else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def pytest_sessionfinish(session, exitstatus):
    # 5: nothing ran. With a selection, that's every selected test deselected here or its module
    # skipped in this environment: a pass. A collection error is exit 2 (or 1, counted in
    # testsfailed), never 5, so it still fails.
    if exitstatus == _NO_TESTS_COLLECTED and _state.get("ids") and not session.testsfailed:
        session.exitstatus = 0
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line("auryn_select: none of the selected tests runs in this environment "
                                "(deselected or skipped); exit code 0")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--files":
        sys.exit("usage: python auryn_select.py --files TESTS_FILE")
    for name in selected_files(read_tests(sys.argv[2])):
        print(name)
