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

- a parameter case, that case only (`f.py::test_x[1]`);
- a test without a case, every case of it (`f.py::test_x`);
- every test of a class, a file or a folder (`f.py::TestX`, `f.py`, `tests/unit`).

A test some cases of which are listed also keeps every case of it the recording never measured --
a new one (a model added to the list the test is parametrized by), one skipped when recorded, one
whose id differs from run to run (built from a set or an object's repr) -- as `tests-for` lists
the measured ones in `auryn_cases.txt` beside this file ($AURYN_CASES_FILE): only what those cases
were seen to run can tell which change needs them. Without that file, a listed case keeps itself
only. With $AURYN_SELECT_WHOLE_TESTS=1 (`coverage collect --tests`, which runs the ids a listing
gave, though a case's id may differ in the run), a listed case keeps every case of its test.

Ids are repository-relative (`/` on every platform). pytest's node ids are relative to its rootdir,
which can be a folder below the repository: a test matches by either. When the selection names tests
but none is left to run (their modules skipped in this environment, or pytest given paths that
hold none of them), pytest's exit code 5 ("no tests collected") becomes 0. An error, in collection
or in a test, still fails the run.

Never a pass for a selection that doesn't fit this checkout, though:

- a selected test file or folder doesn't exist here (pytest run where the repository-relative
  ids don't resolve: a container built from a subfolder, no `.git` above it): the plugin selects
  nothing and pytest runs every test it would without it (another runner's ids are not checked);
- a selected test file is collected but none of its tests matches the selection (an id written
  for another layout): every test of that file runs;
- a selected test file imports fine but holds no test at all: exit code 5 stays.

The selection is read from $AURYN_TESTS_FILE, else from `auryn_tests.txt` beside this file. One id
per line (an id may start with `#`); blank lines are ignored. A missing file is an error (exit 4),
never a run of everything or nothing. `python auryn_select.py --files TESTS_FILE` prints the test
files of a selection, one per line."""

from __future__ import annotations

import os
import sys

TESTS_FILE = "auryn_tests.txt"
TEST_FILES_FILE = "auryn_test_files.txt"
CASES_FILE = "auryn_cases.txt"
ENV = "AURYN_TESTS_FILE"
CASES_ENV = "AURYN_CASES_FILE"
WHOLE_ENV = "AURYN_SELECT_WHOLE_TESTS"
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
        return [normalize(s) for s in (line.strip() for line in fh) if s]


def selected_files(ids) -> list[str]:
    """The Python test files of a selection: each id's path, when it is a `.py` file. A
    selection may hold other runners' ids too (`go`, `cargo`): those are left out."""
    files = {normalize(t).split("::", 1)[0] for t in ids}
    return sorted(f for f in files if f.endswith(".py"))


def keeps(whole: set[str], key: str) -> bool:
    """The test, its class, its file or a folder above it is listed (`whole`: the listed ids that
    keep every case of a test: those without a case)."""
    parts = bare(key).split("::")
    if any("::".join(parts[:n]) in whole for n in range(len(parts), 0, -1)):
        return True
    folders = parts[0].split("/")
    return any("/".join(folders[:n]) in whole for n in range(1, len(folders)))


def matcher(ids, measured=(), whole_tests: bool = False):
    """Whether a test, by the ids it may be listed under (`keys`), is selected by `ids`: the rules
    of the module docstring. `measured`: the cases the recording measured of the tests some cases
    of which are listed (CASES_FILE); `whole_tests`: a listed case keeps every case of its test."""
    ids = [normalize(t) for t in ids]
    if whole_tests:
        whole = set(ids) | {bare(t) for t in ids}
        exact: set[str] = set()
    else:  # (a path alone is a file or a folder, `tests/[one]` too: a case comes after a test's name)
        exact = {t for t in ids if "::" in t and bare(t) != t}
        whole = set(ids) - exact
    some = {bare(t) for t in exact}  # tests some cases of which are listed
    measured = {normalize(t) for t in measured}
    known = {bare(t) for t in measured} & some  # ...whose measured cases are known

    def match(keys) -> bool:
        for k in keys:
            if k in exact or keeps(whole, k):
                return True
            b = bare(k)
            if b != k and b in known and k not in measured:
                return True  # a case of such a test the recording never measured
        return False
    return match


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
    _state.clear()  # (pytest.main() run again in one process: not the last session's selection)
    pm = config.pluginmanager
    if (pm.hasplugin("xdist") or pm.hasplugin("xdist.plugin")) and not pm.has_plugin("auryn_select_xdist"):
        # (registered here, not defined at import: xdist's hook is unknown without xdist, and Auryn
        # itself imports this module, where pytest isn't loaded)
        pm.register(_XdistRelay(), "auryn_select_xdist")
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.environ.get(ENV) or os.path.join(here, TESTS_FILE)
    cases = os.environ.get(CASES_ENV) or os.path.join(here, CASES_FILE)
    try:
        ids = read_tests(path)
        measured = read_tests(cases) if os.path.exists(cases) or os.environ.get(CASES_ENV) else []
    except OSError as e:
        import pytest

        raise pytest.UsageError(f"auryn_select: can't read the selection {e.filename or path}: {e}") from e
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
    # a selected test file that isn't here: the ids don't resolve in this checkout, and whatever
    # they meant, matching nothing must not pass as "no test needed". Every test runs, as pytest
    # would without the plugin. (Python files only: another runner's ids, `crate::tests::t` or a Go
    # package, are no paths of this checkout's to check.)
    missing = [p for p in _own_paths(ids) if not any(os.path.exists(os.path.join(r, p)) for r in roots)]
    if missing:
        _state.update(path=path, fallback=(
            f"auryn_select: {len(missing)} selected test file(s) don't exist here (e.g. {missing[0]}, looked for "
            f"under {', '.join(roots)}): the selection's repository-relative ids don't match this checkout. "
            "Running every test. Run pytest from the repository's root (or a folder below it with `.git` above)."))
        return
    match = matcher(ids, measured, os.environ.get(WHOLE_ENV) == "1")
    _state.update(path=path, ids=ids, match=match, roots=roots, paths=paths, folders=folders,
                  rootdir=os.path.abspath(str(config.rootpath)))


# test files of other runners a selection may hold (Jest, Vitest, Go, Rust, JVM, .NET...): a Python
# job's checkout may lack them. Any other bare path is a Python file or a folder (`tests/unit.v2`).
_OTHER_TESTS = frozenset((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte",
                          ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".groovy", ".cs", ".fs", ".vb",
                          ".rb", ".php", ".swift", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".m", ".mm",
                          ".jl", ".ex", ".exs", ".erl", ".dart", ".lua", ".pl", ".sh", ".bats", ".tcl", ".r"))


def _own_paths(ids) -> list[str]:
    """The paths of the selection's ids that must exist in this checkout: a Python test file's
    (`f.py::test_x`, `f.py`) and a folder's (`tests/unit`: no extension). Not another runner's
    ids: `name::name` (`crate::tests::t`, `pkg/dir::TestX`), whose first part is no path, nor a
    file of another language (`web/a.test.ts`), which a Python job's checkout may lack."""
    out = set()
    for t in ids:
        path, sep, _ = normalize(t).partition("::")
        ext = os.path.splitext(path.rsplit("/", 1)[-1])[1].lower()
        if path.endswith(".py") or (path and not sep and ext not in _OTHER_TESTS):
            out.add(path)
    return sorted(out)


def pytest_collectreport(report):
    """A selected test file pytest imported without error or skip: if it yields no test at all, a
    stale selection named it, which is never a pass (pytest_sessionfinish)."""
    if "paths" not in _state or report.outcome != "passed" or not report.nodeid.endswith(".py"):
        return
    rootdir = _state.get("rootdir")
    if rootdir is None:
        return
    rels = set(_rel(os.path.join(rootdir, report.nodeid), _state["roots"]))
    if rels & _state["paths"]:
        _state.setdefault("imported", set()).update(rels & _state["paths"])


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
    if "fallback" in _state:
        return _state["fallback"]
    if "ids" in _state:
        return f"auryn_select: {len(_state['ids'])} selected test ids from {_state['path']}"
    return None


def pytest_collection_modifyitems(session, config, items):
    if "match" not in _state:
        return
    match, roots, paths = _state["match"], _state["roots"], _state["paths"]
    kept, dropped = [], []
    by_file: dict[str, list] = {}  # a selected file -> its collected tests
    matched: set[str] = set()  # the selected files a collected test of which is selected
    for item in items:
        keys = _keys(item, roots)
        files = {k.split("::", 1)[0] for k in keys} & paths
        _state.setdefault("with_tests", set()).update(files)
        if match(keys):
            kept.append(item)
            matched |= files
        else:
            dropped.append(item)
            for f in files:
                by_file.setdefault(f, []).append(item)
    # a selected file none of whose tests the selection matches: its ids were written for another
    # layout (or name tests this file no longer has). Never "nothing to run": all of it runs.
    whole = sorted(f for f in by_file if f not in matched)
    if whole:
        rescued = {id(i) for f in whole for i in by_file[f]} | {id(i) for i in kept}
        kept = [i for i in items if id(i) in rescued]
        dropped = [i for i in dropped if id(i) not in rescued]
        _state["whole_files"] = whole
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"auryn_select: no test of {len(whole)} selected file(s) matches the selection "
                                f"(e.g. {whole[0]}): every test of them runs")
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def _empty_files() -> list[str]:
    """The selected test files imported here without a skip or error that hold no test."""
    return sorted(_state.get("imported", set()) - _state.get("with_tests", set()))


class _XdistRelay:
    """pytest-xdist's controller: a worker's collection is its own, and it tells the controller
    the selected files it found holding no test (pytest_sessionfinish's workeroutput)."""

    def pytest_testnodedown(self, node, error):
        _state.setdefault("worker_empty", set()).update(getattr(node, "workeroutput", {}).get("auryn_empty", ()))


def pytest_sessionfinish(session, exitstatus):
    # 5: nothing ran. With a selection (that fits this checkout: see pytest_configure and
    # pytest_collection_modifyitems), that's every selected module skipped in this environment, or
    # pytest given paths that hold none of them: a pass. A collection error is exit 2 (or 1, counted in
    # testsfailed), never 5, so it still fails.
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:  # an xdist worker
        workeroutput["auryn_empty"] = _empty_files()
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if "fallback" in _state and reporter is not None:
        reporter.write_line(_state["fallback"])
    empty = sorted(set(_empty_files()) | _state.get("worker_empty", set()))
    if exitstatus == _NO_TESTS_COLLECTED and empty:
        # a selected file, imported here (not skipped), that holds no test: the selection is stale
        if reporter is not None:
            reporter.write_line(f"auryn_select: {len(empty)} selected test file(s) hold no test (e.g. {empty[0]}): "
                                "the selection doesn't match this checkout; exit code 5")
        return
    if exitstatus == _NO_TESTS_COLLECTED and _state.get("ids") and not session.testsfailed:
        session.exitstatus = 0
        if reporter is not None:
            reporter.write_line("auryn_select: none of the selected tests runs in this environment "
                                "(skipped, or outside the paths pytest was given); exit code 0")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--files":
        sys.exit("usage: python auryn_select.py --files TESTS_FILE")
    for name in selected_files(read_tests(sys.argv[2])):
        print(name)
