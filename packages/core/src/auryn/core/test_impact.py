"""Test impact: which tests a change needs, from per-test coverage recorded in the graph.

A coverage run records, for each test, the lines it executed. `ingest_coverage` maps those lines
to the graph's functions and methods (by the line spans the ingestors store) and records:

  * on the test's own Function/Method node: `is_test = true` and `test_ids`, the ids the test
    runner knows it by (`path::Class::test_x` for pytest, `dir::TestX` for Go), and `test_secs`,
    the time each took when last measured (see `_secs_entries`);
  * one `COVERS` edge from the test to every function or method its run executed -- for a pytest
    test run under parameter cases, with which cases ran it when not all of them (`_case_of`).

`COVERS` is not `CALLS`: it says "ran while this test ran", observed, not "calls". A test's edges
are replaced whenever its coverage is ingested again, so re-running the tests a change selects,
with coverage, keeps the map fresh.

`select_tests` turns a diff into the tests to run:

  * tests that COVER a changed function or method;
  * changed tests themselves, and new ones (a test-shaped function no coverage has seen yet);
  * a changed function no test covers yet (new, renamed, or never run): the tests known to run its
    nearest callers in the graph -- a new call path (`f` now calls new `g`) is found the same way;
  * a change outside any function (module-level code, a Go `var` initializer), or to what a
    Python function's header evaluates at import (a non-literal default, an annotation): the tests that
    cover any function of that file;
  * a change to setup shared by a class's or module's tests (see `mark_order_dependent`): every
    test of the files it is credited to, the ones no coverage run saw (skipped, or whose body ran
    no project code) included;
  * a changed file the graph does not index and that is not documentation, licensing, git or
    lint/format configuration (so config, build, data):
    the tests under its folder, or every test (`run_all`) for one at the top of the repository;
  * a submodule moved to another commit (a dependency): every test (`run_all`).

A hunk that only touches comments, blank lines or docstrings changes no test's outcome:
`code_changes` drops those hunks from a diff before selection.

It also reports `uncovered`: changed functions no test runs, for a missing-tests alert.
"""

from __future__ import annotations

import bisect
import contextvars
import itertools
import json
import ntpath
import os
import posixpath
import queue
import re
import subprocess
import threading
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache

from auryn.core import auryn_select, lockfiles
# the coverage data and its snapshot/restore around a resync live there (an ingest imports only that);
# every name is re-exported here, as before
from auryn.core.coverage_graph import (  # noqa: F401
    _COVERED_BY,
    _COVERS_OF,
    _WRITE_BATCH,
    _WRITE_TIMEOUT_MS,
    COVERS,
    GONE_SEP,
    SET_INNER,
    CoverageSnapshot,
    Span,
    _chunks,
    _file_node_rows,
    _project_of,
    _rename_ids,
    _rows,
    _secs_entries,
    _secs_list,
    _stamp_body_hashes,
    _write,
    body_hash,
    callable_spans,
    in_project,
    restore_coverage,
    snapshot_coverage,
    failing_ids,
    process_cached,
    test_seconds,
)
from auryn.core.impact import symbols_in_ranges
from auryn.core.source_filter import is_storable_path

_FULL = (1, 10**9)
_STATIC_DEPTH = 8  # CALLS hops searched back from a changed function no test covers

# Paths whose change cannot change a test's outcome: prose, by its suffix (not `.txt`: a
# `requirements.txt`, a `CMakeLists.txt`, test data) or its name, and anything in the top-level
# documentation folder -- never in a folder of tests or test data, which a test may read whatever
# its suffix.
_DOC_SUFFIXES = (".md", ".rst", ".adoc")
_DOC_DIRS = ("doc", "docs")
_DOC_NAME = re.compile(r"^(README|CHANGELOG|CHANGES|HISTORY|NEWS|CONTRIBUTING|CODE_OF_CONDUCT|SECURITY"
                       r"|SUPPORT|MAINTAINERS)([.-].*)?$", re.IGNORECASE)
_DATA_DIRS = frozenset({"test", "tests", "__tests__", "testing", "testdata", "test_data", "fixtures",
                        "__fixtures__", "data", "snapshots", "__snapshots__", "golden", "goldens", "resources", "samples"})
# A dependency lock or spec, wherever it is: the environment the tests run in is installed from it
# (scikit-learn's build_tools/github/*_conda.lock, a CI job's requirements file), so a change may
# break any test -- not only those of its folder, the rule for other non-code files.
_DEPENDENCY_NAME = re.compile(
    r"\.lock$|[._-]lock\.(txt|ya?ml|toml|json)$"             # poetry.lock, x_conda.lock, x_lock.txt, conda-lock.yml
    r"|(^|[._-])(requirements|constraints)[^/]*\.(txt|in)$"  # requirements3.txt, test_requirements.txt
    r"|(^|[._-])environment[^/]*\.ya?ml$|^Pipfile(\.lock)?$",  # environment312.yml, ci_environment.yml
    re.IGNORECASE)
# A CI pipeline's definition: the jobs that run the tests (a workflow, a local action, a GitLab,
# CircleCI, Azure or Jenkins pipeline). It can change the environment every test runs in (the
# Python version, environment variables, install steps): a change to it runs every test.
_CI_PIPELINE = re.compile(
    r"^\.github/(workflows|actions)/"
    r"|^\.gitlab-ci\.ya?ml$|^\.gitlab/ci/|^\.circleci/|^\.buildkite/|^\.tekton/|^\.woodpecker(/|\.ya?ml$)"
    r"|^\.travis\.ya?ml$|^\.?appveyor\.ya?ml$|^azure-pipelines[^/]*\.ya?ml$|^\.azure-pipelines/"
    r"|^bitbucket-pipelines\.ya?ml$|^\.drone\.ya?ml$|^\.cirrus\.ya?ml$|(^|/)Jenkinsfile[^/]*$",
    re.IGNORECASE)


def diff_paths(diff: str) -> set[str]:
    """Every path a `git diff` names in a `diff --git` header, on either side: a file whose mode
    alone changed, or renamed unchanged, too."""
    out: set[str] = set()
    for m in re.finditer(r"^diff --git a/(.*) b/(.*)$", diff or "", re.MULTILINE):
        out.update(m.groups())
    return out


def is_ci_workflow(path: str) -> bool:
    """A CI pipeline's definition (`.github/workflows/ci.yml`, a local action, `.gitlab-ci.yml`,
    `Jenkinsfile`...): a change to it runs every test."""
    return bool(_CI_PIPELINE.search(path))


# A CI service's other config, at the repository's root: read by the service (Dependabot's,
# Codecov's, a labeler's), never by a test run -- unless a test reads it as data, by its name.
_CI_CONFIG = re.compile(
    r"^\.github/(workflows|actions)/.+\.ya?ml$|^\.github/[^/]+\.ya?ml$"  # dependabot.yml, labeler.yml
    r"|^\.gitlab-ci\.ya?ml$|^\.gitlab/ci/.+\.ya?ml$|^\.circleci/.+\.ya?ml$|^\.buildkite/.+\.ya?ml$"
    r"|^\.travis\.ya?ml$|^appveyor\.ya?ml$|^azure-pipelines[^/]*\.ya?ml$|^bitbucket-pipelines\.ya?ml$"
    r"|^\.?codecov\.ya?ml$",
    re.IGNORECASE)
# Files read by git, licensing and linters/formatters, never by a test run.
_NON_CODE_NAME = re.compile(
    r"^(LICEN[CS]E|COPYING|NOTICE|AUTHORS|CODEOWNERS)([.-].*)?$"
    r"|^\.git(ignore|attributes|-blame-ignore-revs)$|^\.mailmap$|^\.editorconfig$"
    r"|^\.golangci\.(ya?ml|toml|json)$|^\.pre-commit-config\.ya?ml$|^\.flake8$|^\.?pylintrc$"
    r"|^\.?ruff\.toml$|^\.(eslint|prettier|stylelint|markdownlint|yamllint)(rc)?(\..*)?$"
    r"|^\.codespellrc$|^\.clang-(format|tidy)$|^\.rubocop\.ya?ml$|^\.swiftlint\.ya?ml$|^\.?rustfmt\.toml$|^clippy\.toml$",
    re.IGNORECASE)


# -- the graph's callables, by file ------------------------------------------------------------
def module_nodes(graph, project: str | None = None) -> dict[str, str]:
    """{repo-relative path: id} of the files the graph has a Module node for. A Module is a test of
    its own for a runner that runs a test file as a whole (Jest, Vitest: `it(...)` callbacks are no
    named functions), and stands for the code outside any function of its file: what runs when the
    file is loaded."""
    return {path: mid for mid, path in _file_node_rows(graph) if in_project(mid, project)}


def _innermost(spans: list[Span], line: int) -> Span | None:
    """The innermost callable executing `line`. A def's own first line runs in its enclosing scope
    (Python defines a nested function there), so a span whose body holds the line wins over one
    that merely starts on it; a Go function's first block starts on its declaration line.

    In Python a top-level function's or method's `def` line runs when its module is imported, not
    when it is called: alone it says nothing about a test (a coverage file from a test run on its
    own holds every `def` its imports ran). A one-line function's body is on that line, so it keeps
    it. In Rust a function defined inside another runs nothing there: its first line is its own."""
    body = [s for s in spans if s.lo < line <= s.hi]
    pool = body or [s for s in spans if s.lo <= line <= s.hi and (s.lo == s.hi or not s.path.endswith(".py"))]
    if not pool:
        return None
    found = min(pool, key=lambda s: s.hi - s.lo)
    if found.path.endswith(".rs"):
        held = [s for s in spans if s.lo == line and _nested(s, (found,))]
        return min(held, key=lambda s: s.hi - s.lo) if held else found
    return found


class _Owners:
    """`_innermost` for the lines of many tests in the same files: each (file, line) worked out once
    (a suite's tests run the same lines over and over; each lookup scans the file's callables)."""

    def __init__(self, spans: dict[str, list[Span]], modules: dict[str, str] | None = None):
        self.spans = spans
        self.modules = modules or {}
        self.memo: dict[str, dict[int, str | None]] = {}

    def ids(self, path: str, lines: Iterable[int]) -> set[str]:
        """The ids of the innermost callables running these lines of `path`; for a line outside any
        callable, the file's Module node, when it has one (code run as the file loads)."""
        file_spans = self.spans.get(path) or []
        module = self.modules.get(path)
        if not file_spans:
            return {module} if module and any(True for _ in lines) else set()
        memo = self.memo.setdefault(path, {})
        out = set()
        for line in lines:
            try:
                sid = memo[line]
            except KeyError:
                s = _innermost(file_spans, line)
                sid = memo[line] = s.id if s is not None else module
            if sid is not None:
                out.add(sid)
        return out


# -- runner ids <-> test nodes -----------------------------------------------------------------
class _Params:
    """`_PARAMS.sub("", runner_id)`: a test id without its parameter case. The case is the `[...]`
    ending the id after its path: a folder or file name holding brackets (`tests/[one]/test_x.py`,
    a `/` before its first `[`, or a `.py` file) is no case, while a bare name's case may hold `::`
    and brackets itself (`test_ip[ff::1]`, `test_x[a]::b]`)."""
    _CASE = re.compile(r"\[.*\]$")

    def sub(self, repl: str, runner_id: str) -> str:
        head, sep, tail = runner_id.partition("::")
        if sep and "[" in head and ("/" in head.split("[", 1)[0] or head.endswith(".py")):
            return head + sep + self._CASE.sub(repl, tail)
        return self._CASE.sub(repl, runner_id)


_PARAMS = _Params()


def _split_runner_id(runner_id: str) -> tuple[str, list[str]]:
    """`path::Class::test_x[param]` -> ("path", ["Class", "test_x"]). The parameters come off first:
    they can hold `::` themselves (`test_ip[ff::aa:1::2]`, `test_ansi[\\x1b[1;38:2::255m]`)."""
    if runner_id.endswith("]") and "::" in runner_id:
        i = runner_id.find("[", runner_id.index("::") + 2)
        if i > 0:
            runner_id = runner_id[:i]
    where, *names = runner_id.split("::")
    return where, [_PARAMS.sub("", n) for n in names]


# -- parameter cases ---------------------------------------------------------------------------
# A pytest test parametrized over many values runs once per case, and the recording measures each
# case apart (`path::test_x[resnet50]`). The test keeps one node; which of its cases ran a function
# is kept only where it isn't all of them:
#
#   * `_cases` on the test node: the cases the recording measured, sorted -- only on a node standing
#     for a single pytest test id (an inherited test run under several subclasses has no case list);
#   * `_only` on a COVERS edge from it: the cases (indices into `_cases`) that ran that function,
#     only when that's not every one of them. An edge without it: every case, as before cases were
#     kept. A non-parametrized suite, and code every case runs, carry neither.
#   * `_failed_cases` on the test node: the cases whose last run failed, when `last_failed` is set
#     by cases only.
#   * `_failed_ids` on the test node: its runner ids whose last run failed, when `last_failed` is
#     set. A test method inherited by several classes is one node with an id per class: each id's
#     outcome is its own (`failing_ids`).
#   * `_skipped_ids` on the test node: of an inherited test marked `last_skipped`, the ids that were
#     skipped, when a whole recording saw the outcome of each. Without it: every id.
#   * `_skipped_cases` on the test node: the cases of `_cases` the recording saw skip after running
#     code. Each is credited with what it ran, and runs on every selection until a run sees it run.
#
# `_only` is one short string (see `_encode_cases`): a range list, its complement, or a bitmap,
# whichever is shortest -- never more than about a quarter of a character per case.

def _case_of(runner_id: str) -> str | None:
    """The parameter case of a pytest test id (`t.py::test_x[a-1]` -> "a-1"); None for an id without
    one, of another runner, or whose case `_PARAMS` and the selection plugin would split apart
    differently (a bracket in the path), which is kept whole."""
    if not runner_id.endswith("]") or "::" not in runner_id or not runner_id.split("::", 1)[0].endswith(".py"):
        return None
    bare = auryn_select.bare(runner_id)
    if bare == runner_id or _PARAMS.sub("", runner_id) != bare:
        return None
    return runner_id[len(bare) + 1:-1]


def _ranges(idx: list[int]) -> str:
    out, i = [], 0
    while i < len(idx):
        j = i
        while j + 1 < len(idx) and idx[j + 1] == idx[j] + 1:
            j += 1
        out.append(str(idx[i]) if i == j else f"{idx[i]}-{idx[j]}")
        i = j + 1
    return ",".join(out)


def _encode_cases(idx: Iterable[int], n: int) -> str | None:
    """Which of a test's `n` cases (indices) ran a function, as one string: None for all of them;
    else the shortest of "0-3,7" (those), "!4-6" (all but those) and "x8f" (a bitmap in hex, bit i
    for case i). A model zoo's cases sort by name, so a family of models is one range."""
    idx = sorted({i for i in idx if 0 <= i < n})
    if len(idx) == n:
        return None
    gaps, prev = [], -1  # the complement's ranges, from the gaps between the indices
    for i in [*idx, n]:
        if i > prev + 1:
            gaps.append(str(prev + 1) if i == prev + 2 else f"{prev + 1}-{i - 1}")
        prev = i
    mask = 0
    for i in idx:
        mask |= 1 << i
    return min((_ranges(idx), "!" + ",".join(gaps), "x" + format(mask, "x")), key=len)


def _decode_cases(text: str | None, n: int) -> set[int]:
    """`_encode_cases`'s indices back (an absent `_only`: all `n`); out-of-range ones are dropped."""
    if text is None:
        return set(range(n))
    if text.startswith("x"):
        mask = int(text[1:] or "0", 16)
        return {i for i in range(n) if mask >> i & 1}
    neg = text.startswith("!")
    out: set[int] = set()
    for part in filter(None, text.lstrip("!").split(",")):
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    out &= set(range(n))
    return set(range(n)) - out if neg else out


def _python_module_of(span: Span) -> str | None:
    """The dotted module of a Python function's file: _python_module."""
    return _python_module(span.path, span.id)


def _python_module(path: str, node_id: str) -> str | None:
    """The dotted module a Python file is, as the id of a node in it names it: from the top of its
    package, which may be below the root (tests/ with no __init__.py names tests/sync/test_x.py
    `sync.test_x`). Of the path's dotted suffixes, the one the id spells before a `.class.`,
    `.func.` or `.method.` (python ids.py). The whole path when it fits (the root is the package
    root); else None when more than one fits -- a wrong id is worse than none (the caller runs the
    file). An id of another shape: the whole path, as before. An `__init__.py` is its package
    (`.../package/pkg`): the module is the folder's."""
    parts = path[:-3].split("/")
    marker = "/module/"
    if parts[-1] == "__init__" and len(parts) > 1 and "/package/" in node_id:
        parts, marker = parts[:-1], "/package/"
    if marker not in node_id:
        return ".".join(parts)
    rest = node_id.rsplit(marker, 1)[1]  # (a module, class or function name holds no "/")
    fits = [m for m in (".".join(parts[i:]) for i in range(len(parts)))
            if rest.startswith(tuple(f"{m}.{kind}." for kind in ("class", "func", "method")))]
    if ".".join(parts) in fits:
        return ".".join(parts)
    return fits[0] if len(fits) == 1 else None


def _nested(span: Span, file_spans: Iterable[Span]) -> bool:
    """Defined inside another function or method (a closure, a class within a function): no
    runner collects it as a test of its own -- it is code the enclosing function runs."""
    return any(o.id != span.id and o.lo <= span.lo and span.hi <= o.hi and (o.lo, o.hi) != (span.lo, span.hi)
               for o in file_spans)


def _holders(spans: dict[str, list[Span]]) -> dict[str, list[str]]:
    """{id: the names of the functions defined inside it}, for the Rust functions that hold any.

    A COVERS edge to such a function keeps them (`_inner`): when the test was recorded, their lines were
    credited to them. An edge without a name is from before that function had a node, and may stand for
    a run of it: an edit to it still selects the edge's test (`_changed_inside`)."""
    out: dict[str, list[str]] = {}
    for path, file_spans in spans.items():
        if not path.endswith(".rs"):
            continue
        around: list[Span] = []
        for s in sorted(file_spans, key=lambda s: (s.lo, -s.hi)):
            around = [o for o in around if o.hi >= s.hi]
            for o in around:
                if (o.lo, o.hi) != (s.lo, s.hi):
                    out.setdefault(o.id, []).append(s.name)
            around.append(s)
    return out


# Rust's comments, strings and characters. One left open runs to the end of the file, so that no text
# makes the search start over at each of its quotes.
_RUST_TEXT = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)"""
    r"""|\b(?:b|c)?r(?P<h>\#*)".*?(?:"(?P=h)|\Z)"""
    r"""|"(?:\\.|[^"\\])*"?|'(?:\\.[^'\n]*|[^\\'\n])'""", re.S)


def _rust_function(masked: str, name: str, lo: int = 0, hi: int | None = None) -> tuple[int, int] | None:
    """Where `masked` (Rust, its comments and strings blanked) defines the function `name`: from its
    `fn` to the end of its body. None unless it does so exactly once."""
    at = [m.start() for m in re.finditer(rf"\bfn\s+(?:r#)?{re.escape(name.removeprefix('r#'))}(?!\w)", masked[lo:hi])]
    if len(at) != 1:
        return None
    start, depth, body = lo + at[0], 0, False
    for m in re.compile(r"[][(){};]").finditer(masked, start, len(masked) if hi is None else hi):
        c = m.group()
        if c == ";":
            if not depth:
                return None  # a declaration with no body
        elif c in "([{":
            body = body or (c == "{" and not depth)
            depth += 1
        else:
            depth -= 1
            if depth < 0:
                return None
            if body and not depth:
                return start, m.end()
    return None


def _rust_parts(text: str, outer: str, inner: Iterable[str]) -> tuple[str, dict[str, tuple[str, int, int]]] | None:
    """The function `outer` of a Rust file: its text (from the end of what precedes it, so with its
    attributes and `pub`, and with what else its first and last lines hold) with the functions `inner`
    cut out, each one's name left in its place (two that swap places change `outer`), and each one's
    text, first and last line.
    None when one of them isn't found exactly once."""
    comments = [m.group() for m in _RUST_TEXT.finditer(text) if m.group().startswith("/*")]
    if any("/*" in c[2:] for c in comments):
        return None  # nested comments: their end isn't found here
    masked = _RUST_TEXT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
    where = _rust_function(masked, outer)
    if where is None:
        return None
    cuts, parts = [], {}
    for name in inner:
        cut = _rust_function(masked, name, *where)
        if cut is None:
            return None
        cuts.append((*cut, name))
        parts[name] = (text[slice(*cut)], text.count("\n", 0, cut[0]) + 1, text.count("\n", 0, cut[1]) + 1)
    begin, depth = where[0], 0
    while begin and (depth or masked[begin - 1] not in "{};"):  # a brace in an attribute ends no item
        begin -= 1
        depth += {"]": 1, "[": -1}.get(masked[begin], 0)
    first = begin + len(text[begin:]) - len(text[begin:].lstrip())
    begin = min(begin, text.rfind("\n", 0, first) + 1)
    end = text.find("\n", where[1])
    rest, at = [], begin
    for lo, hi, name in sorted(cuts):
        if lo < at:
            return None
        rest += [text[at:lo], name]
        at = hi
    return "\0".join([*rest, text[at:] if end < 0 else text[at:end]]), parts


def _changed_inside(graph, hits: dict[tuple[int, int], list[Span]], file_spans: list[Span],
                    new: str | None, old: str | None, dropped: set[tuple[Span, Span]]) -> dict[tuple[int, int], list[Span]]:
    """`hits` (changed lines -> the functions they touch) without each Rust function that only holds the
    one they are in: a registration function every test runs is not changed by an edit to a function
    written inside it (`cypher_fn!(.., fn labels(..) { .. })`).

    The graph's lines may be either side's, and the changed lines are the new side's only, so neither
    says which function an edit is in. The two texts do: the enclosing function is left out when its
    text is the same on both sides with its inner functions cut out, and the changed lines are, in the
    new text, within one inner function whose text changed: that one is what they touch. An inner
    function no recorded test ran is not cut out: the coverage may be older than its node, and then the
    tests that ran it are credited to the enclosing function. So may some tests' coverage only: each
    enclosing function left out goes in `dropped`, with the inner one, for those tests to be selected.

    One flagged as run once per process, or as setup tests share, is never left out: the flag may be
    from before the inner function had a node, and its own."""
    if new is None or old is None:
        return hits
    out = dict(hits)
    for outer in {s.id: s for hit in hits.values() for s in hit}.values():
        inside = [s for s in file_spans if _nested(s, (outer,))]
        inside = [s for s in inside if not _nested(s, inside)]
        if not inside or graph.ro_query(
                "MATCH (f:Entity {id: $id}) WHERE f._order_dependent = true OR f._order_scope IS NOT NULL RETURN 1",
                {"id": outer.id}).result_set:
            continue
        ran = {r[0] for r in graph.ro_query(f"UNWIND $ids AS id MATCH ()-[:{COVERS}]->(f:Entity {{id: id}}) "
                                            "RETURN DISTINCT f.id", {"ids": [s.id for s in inside]}).result_set}
        by_name = {s.name: s for s in inside if s.id in ran}
        was, now = (_rust_parts(text, outer.name, by_name) for text in (old, new))
        if was is None or now is None or was[0] != now[0]:
            continue
        for (lo, hi), hit in out.items():
            found = [by_name[name] for name, (text, first, last) in now[1].items()
                     if first <= lo and hi <= last and text != was[1][name][0]]
            if len(found) == 1 and any(s.id == outer.id for s in hit):
                out[(lo, hi)] = [s for s in hit if s.id not in (outer.id, found[0].id)] + found
                dropped.add((outer, found[0]))
    return out


def _guessed_test_ids(span: Span, file_spans: Iterable[Span]) -> list[str]:
    """The runner id of a test the coverage map has not seen yet, by its name; a Python test whose
    id is unclear (two module names fit its node) runs by its file, rather than not at all. And
    for a function defined inside another, which is no test of its own: none."""
    if _nested(span, file_spans):
        return []
    rid = runner_id_for(span)
    return [rid] if rid else [span.path] if span.path.endswith(".py") else []


def runner_id_for(span: Span) -> str | None:
    """The id a test runner would give a test function or method, from its node."""
    if span.path.endswith(".py") and span.qualified_name:
        module = _python_module_of(span)
        if module is not None and span.qualified_name.startswith(module + "."):
            return "::".join([span.path, *span.qualified_name[len(module) + 1:].split(".")])
    if span.path.endswith(".go"):
        return f"{os.path.dirname(span.path) or '.'}::{span.name}"
    return None


# JVM sources (Java, Kotlin, Groovy, Scala): a test is a method a JUnit Platform engine runs, known
# by `path::Class::method` (`path::Outer::Inner::method` for a nested class), the class chain read
# from the graph (HAS_NESTED_TYPE), as test_collect's JUnit runner names it.
JVM_SOURCES = (".java", ".kt", ".groovy", ".scala")
# Languages whose tests are methods of classes, found by an attribute or annotation, and inherited by
# subclasses: the JVM's, and C#. A C# test is recorded per class (test_collect's dotnet runner): its
# runner id names the class, `path/File.cs::Class`, and a test method stands for its class's id.
CLASS_SOURCES = JVM_SOURCES + (".cs",)
_CLASS_LEVEL = (".cs",)
_JVM_TEST_ANNOTATIONS = {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate",
                         "Property", "Example",  # JUnit 5, and jqwik's
                         "Fact", "Theory", "TestMethod", "DataTestMethod", "TestCase", "TestCaseSource"}  # .NET


_JVM_TYPE = "(k:Class OR k:Interface OR k:Record)"
# the File a top-level type is in: `File -DEFINES-> type` (Java), `type -DEFINED_IN-> File` (C#)
_FILE_OF_TOP = "(f:File)-[:DEFINES|DEFINED_IN]-(top)"


_JVM_LIFECYCLE = {"BeforeEach", "AfterEach", "BeforeAll", "AfterAll", "Before", "After", "BeforeClass", "AfterClass",
                  # NUnit, MSTest
                  "SetUp", "TearDown", "OneTimeSetUp", "OneTimeTearDown", "TestInitialize", "TestCleanup",
                  "ClassInitialize", "ClassCleanup"}
# xUnit sets a test up in its class's constructor and tears it down in Dispose / IAsyncLifetime
_XUNIT_LIFECYCLE = {"InitializeAsync", "DisposeAsync", "Dispose"}


def _simple(annotation) -> str:
    """An annotation's or attribute's simple name: `@org.junit.jupiter.api.Test` -> Test,
    `Xunit.FactAttribute` -> Fact."""
    name = str(annotation).lstrip("@").rsplit(".", 1)[-1]
    return name[:-len("Attribute")] if name.endswith("Attribute") and len(name) > len("Attribute") else name


def _jvm_lifecycle(annotations) -> bool:
    return any(_simple(a) in _JVM_LIFECYCLE for a in annotations or ())


def _jvm_test_annotated(annotations) -> bool:
    """Whether one of a method's annotations is a test annotation, by its simple name or fully
    qualified (`@org.junit.jupiter.api.Test`). xUnit's own kinds of fact derive from FactAttribute
    and are named after it (`ConditionalFact`, `SkippableTheory`)."""
    return any((n := _simple(a)) in _JVM_TEST_ANNOTATIONS or n.endswith(("Fact", "Theory")) for a in annotations or ())


def _test_id(path: str, chain: list[str], method: str) -> str:
    """A class-based test's runner id: the method's, or (C#, recorded per class) its class's."""
    return "::".join([path, *chain] if path.endswith(_CLASS_LEVEL) else [path, *chain, method])


def jvm_test_ids(graph, node_ids: list[str], project: str | None = None) -> dict[str, list[str]]:
    """{node id: runner ids} for the JVM methods among `node_ids` that are tests: annotated `@Test`
    (or another JUnit Platform test annotation), in a class or interface defined in a file. JUnit runs
    such a method under its own class and under every class that extends or implements it (an
    abstract base's test, an interface's default test): one id each. One of them may override it --
    or define a same-named helper of another signature: its id then selects more than the change
    needs, never less."""
    out: dict[str, list[str]] = {}
    tests = {}
    for mid, ann, name in _rows(graph, "UNWIND $ids AS id MATCH (m:Entity {id: id}) RETURN m.id, m.annotations, m.name",
                                node_ids):
        if _jvm_test_annotated(ann) and in_project(mid, project):
            tests[mid] = name
    if not tests:
        return out
    chain_of = ("MATCH p = (top)-[:HAS_NESTED_TYPE*0..6]->(k) WHERE NOT ()-[:HAS_NESTED_TYPE]->(top) "
                "MATCH " + _FILE_OF_TOP + " ")
    for mid, path, chain, abstract in _rows(
            graph, "UNWIND $ids AS id MATCH (k)-[:HAS_METHOD]->(m:Entity {id: id}) WHERE " + _JVM_TYPE + " WITH k, m "
                   + chain_of + "RETURN DISTINCT m.id, coalesce(f.path, f.file_path), [n IN nodes(p) | n.name], "
                   "coalesce(k.is_abstract, false)", list(tests)):
        # an abstract C# class runs no test of its own: its subclasses (below) run them
        if path and path.endswith(CLASS_SOURCES) and not (abstract and path.endswith(_CLASS_LEVEL)):
            out.setdefault(mid, []).append(_test_id(path, chain, tests[mid]))
    for mid, path, chain, sid, abstract in _rows(
            graph, "UNWIND $ids AS id MATCH (b)-[:HAS_METHOD]->(m:Entity {id: id}) "
                   "MATCH (k)-[:EXTENDS|IMPLEMENTS*1..8]->(b) WHERE (k:Class OR k:Record) WITH DISTINCT k, m " + chain_of
                   + "RETURN DISTINCT m.id, coalesce(f.path, f.file_path), [n IN nodes(p) | n.name], k.id, "
                   "coalesce(k.is_abstract, false)", list(tests)):
        if (path and path.endswith(CLASS_SOURCES) and in_project(sid, project)
                and not (abstract and path.endswith(_CLASS_LEVEL))):
            out.setdefault(mid, []).append(_test_id(path, chain, tests[mid]))
    return {mid: sorted(set(ids)) for mid, ids in out.items()}


def _supertypes(graph, ids: list[str], depth: int = 8) -> dict[str, set[str]]:
    """{type id: the types it extends or implements, up to `depth` levels}: walked a level at a time,
    each type once. A variable-length match enumerates every path instead, which a hierarchy of
    interfaces (diamonds, generic bases) multiplies into the millions."""
    up: dict[str, set[str]] = {}
    frontier = set(ids)
    for _ in range(depth):
        todo = [i for i in frontier if i not in up]
        if not todo:
            break
        for i in todo:
            up[i] = set()
        for i, sup in _rows(graph, "UNWIND $ids AS id MATCH (:Entity {id: id})-[:EXTENDS|IMPLEMENTS]->(s) "
                                   "RETURN DISTINCT id, s.id", todo):
            if sup:
                up[i].add(sup)
        frontier = {s for i in todo for s in up[i]}
    out: dict[str, set[str]] = {}
    for start in ids:
        seen: set[str] = set()
        level = up.get(start, set())
        for _ in range(depth):
            level = level - seen
            if not level:
                break
            seen |= level
            level = {s for x in level for s in up.get(x, ())}
        out[start] = seen
    return out


def jvm_inherited_test_ids(graph, files: list[str], project: str | None = None) -> list[str]:
    """Runner ids of the tests the classes defined in `files` inherit (`class ExtraTest extends
    BaseTest {}` runs every test of BaseTest, and of the interfaces it implements, under its name)."""
    files = [f for f in files if is_storable_path(f)]  # one no graph can hold: no class there
    classes: dict[str, list[tuple[str, list[str], bool]]] = defaultdict(list)
    for path, chain, kid, abstract in _rows(
            graph, "UNWIND $ids AS path MATCH " + _FILE_OF_TOP + " WHERE coalesce(f.path, f.file_path) = path "
                   "AND NOT ()-[:HAS_NESTED_TYPE]->(top) MATCH p = (top)-[:HAS_NESTED_TYPE*0..6]->(k) "
                   "WHERE k:Class OR k:Record RETURN DISTINCT path, [n IN nodes(p) | n.name], k.id, "
                   "coalesce(k.is_abstract, false)", files):
        if in_project(kid, project) and not (abstract and path.endswith(_CLASS_LEVEL)):
            classes[kid].append((path, chain, abstract))
    if not classes:
        return []
    supers = _supertypes(graph, list(classes))
    tests: dict[str, set[str]] = defaultdict(set)  # supertype -> the names of its test methods
    for sid, name, ann in _rows(graph, "UNWIND $ids AS id MATCH (:Entity {id: id})-[:HAS_METHOD]->(m) "
                                       "WHERE m.annotations IS NOT NULL RETURN id, m.name, m.annotations",
                                sorted(set().union(*supers.values()))):
        if _jvm_test_annotated(ann):
            tests[sid].add(name)
    out = {_test_id(path, chain, name) for kid, places in classes.items() for path, chain, _ in places
           for sid in supers[kid] for name in tests.get(sid, ())}
    return sorted(out)


# A Rust test function: `#[test]`, `#[tokio::test]` and the like, `#[rstest]`, `#[test_case(..)]`.
_RUST_TEST_ATTR = re.compile(r"\s*#\[\s*((\w+::)*test|rstest|test_case)\b")
_RUST_MOD = re.compile(r"\s*(pub(\([^)]*\))?\s+)?mod\s+(\w+)\s*\{")


def rust_test_id(path: str, text: str | None, lo: int, name: str) -> str | None:
    """`path::mods::name` -- the file and the inline modules enclosing it, the way cargo names the
    test after its file's module path -- if the function at line `lo` carries a test attribute."""
    if text is None:
        return None
    lines = text.split("\n")
    k = lo - 1
    found = False
    while k >= 0 and k < len(lines):   # the function's own line, then the attributes above it
        ln = lines[k].strip()
        if _RUST_TEST_ATTR.match(lines[k]):
            found = True
        elif k != lo - 1 and not (ln.startswith("#[") or ln.startswith("//") or ln.startswith("]") or not ln
                                  or ln.endswith(")]") or ln.endswith(",")):
            break
        k -= 1
    if not found:
        return None
    code = _code_lines(text, "slash", True)
    stack: list[tuple[str, int]] = []
    depth = 0
    for i, ln in enumerate(lines[:lo - 1], start=1):
        if i not in code:
            continue
        m = _RUST_MOD.match(ln)
        bare = re.sub(r'"([^"\\]|\\.)*"|\'([^\'\\]|\\.)\'', "", ln.split("//")[0])
        for ch in bare:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                while stack and stack[-1][1] > depth:
                    stack.pop()
        if m:
            stack.append((m.group(3), depth))
    return "::".join([path, *[m for m, _ in stack], name])


_TEST_NAME = re.compile(r"^(test_|Test[A-Z_0-9]|Example|Fuzz[A-Z_0-9]|test[A-Z])")
# pytest, unittest and RLTest collect every function or method whose name starts with `test`
# (`test25_long_list`, `testing_x`), not only `test_*`
_PY_TEST_NAME = re.compile(r"^test")
_TEST_FILE = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$")


# A JavaScript/TypeScript test file, as Jest's and Vitest's default patterns find them: its runner
# id is its path (the runner runs the file as a whole).
# a test file by its own name (test_x.py, x_test.py, x_test.go): unlike _TEST_FILE, not every file
# under tests/, which also holds fixtures and data
_TEST_FILE_NAME = re.compile(r"(^|/)test_[^/]*\.py$|_test\.(py|go)$")
_JS_TEST_FILE = re.compile(r"(^|/)__tests__/.*\.[cm]?[jt]sx?$|(^|[./])(test|spec)\.[cm]?[jt]sx?$")


def looks_like_test_file(path: str) -> bool:
    return bool(_JS_TEST_FILE.search(path))


# pytest's own fixture decorators, by their full names: pytest never collects a function one of them
# decorates as a test, whatever its name (#1444). Another library's `fixture` may leave a test a test
_PYTEST_FIXTURES = frozenset({"pytest.fixture", "pytest.yield_fixture", "pytest_asyncio.fixture",
                              "_pytest.fixtures.fixture"})
_PYTEST_MODULES = ("pytest", "pytest_asyncio", "_pytest")
# the diff's new side while select_tests runs (see _read), and the fixtures found in each of its
# files: the graph may not hold the new side yet (a decorator added or removed since its sync)
_HEAD_FIXTURES: contextvars.ContextVar[tuple[object, dict[str, set[str] | None]] | None] = \
    contextvars.ContextVar("_HEAD_FIXTURES", default=None)


def _pytest_fixture_names(tree) -> set[str]:
    """The qualified names (`f`, `Class.f`) of a module's module- and class-level functions that a
    pytest fixture decorator decorates, its name resolved through the module's imports
    (`from pytest import fixture`, `import pytest as pt`). A name also bound to anything else outside
    a function is not pytest's, nor is a function the module also defines undecorated."""
    import ast

    bound: dict[str, str] = {}  # a name -> the pytest name it is bound to
    # ... or bound to something else, anywhere but in a function: at module level, in a class body (a
    # method's decorator may name the class's), by `global` in a function
    other: set[str] = {n for g in ast.walk(tree) if isinstance(g, (ast.Global, ast.Nonlocal)) for n in g.names}

    def stores(expr) -> None:
        """The names an expression assigns (`:=`), or whose attribute it does (`pytest.fixture = ...`)."""
        for e in ast.walk(expr) if expr is not None else ():
            if isinstance(e, ast.Attribute) and isinstance(e.ctx, ast.Store):
                while isinstance(e, ast.Attribute):
                    e = e.value
                other.update([e.id] if isinstance(e, ast.Name) else [])
            elif isinstance(e, ast.Name) and isinstance(e.ctx, ast.Store):
                other.add(e.id)

    def bind(name: str, target: str) -> None:
        if bound.setdefault(name, target) != target:  # two of pytest's: which one depends on the order
            other.add(name)

    todo = list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                name, target = (a.asname, a.name) if a.asname else (top, top)
                if top in _PYTEST_MODULES:
                    bind(name, target)
                else:
                    other.add(name)
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                name = a.asname or a.name
                if name == "*":  # any name may be rebound
                    return set()
                if not node.level and (node.module or "").split(".")[0] in _PYTEST_MODULES:
                    bind(name, f"{node.module}.{a.name}")
                else:
                    other.add(name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            other.add(node.name)
            a = node.args  # its header runs here (`def f(x=(fixture := ...))`), its body doesn't
            for e in (*node.decorator_list, *a.defaults, *a.kw_defaults, node.returns,
                      *(p.annotation for p in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if p)):
                stores(e)
        else:
            other |= {node.name} if isinstance(node, ast.ClassDef) else set()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    todo.append(child)
                elif isinstance(child, (ast.excepthandler, ast.match_case)):
                    todo += child.body
                    other |= {child.name} if getattr(child, "name", None) else set()
                    stores(getattr(child, "type", None) or getattr(child, "guard", None))
                    other |= ({n for e in ast.walk(child.pattern) for n in (getattr(e, "name", None), getattr(e, "rest", None)) if n}
                              if isinstance(child, ast.match_case) else set())
                else:
                    stores(child)

    def resolved(d) -> str | None:
        d = d.func if isinstance(d, ast.Call) else d
        parts = []
        while isinstance(d, ast.Attribute):
            parts.append(d.attr)
            d = d.value
        if not isinstance(d, ast.Name) or d.id not in bound or d.id in other:
            return None
        return ".".join([bound[d.id], *reversed(parts)])

    fixture, plain = set(), set()  # (two branches of an `if` may define one name, one a fixture: a test)
    for q, fn in _import_time_functions(tree, qualified=True):
        (fixture if any(resolved(d) in _PYTEST_FIXTURES for d in fn.decorator_list) else plain).add(q)
    return fixture - plain


def _head_fixtures(root, cache: dict[str, set[str] | None], path: str) -> set[str] | None:
    """The pytest fixtures of a file of the new side, by qualified name; None when it can't be read."""
    if path not in cache:
        import ast

        text = _read(root, path)
        try:
            cache[path] = None if text is None else _pytest_fixture_names(ast.parse(text))
        except (SyntaxError, ValueError):
            cache[path] = None
    return cache[path]


def _pytest_fixture_ids(graph, spans: Iterable[Span]) -> set[str]:
    """Ids of the Python functions among spans that are pytest fixtures. While select_tests runs,
    from the new side's files (the graph may not have synced them); a function whose file can't be
    read, or whose runner id is unclear, is none: selected as a test, as before. Without the new
    side, from the graph's decorators, by pytest's full names only (`@fixture` may be another
    library's)."""
    spans = [s for s in spans if s.path.endswith(".py")]
    if not spans:
        return set()
    head = _HEAD_FIXTURES.get()
    if head is not None and head[0] is not None:
        root, cache = head
        out = set()
        for s in spans:
            rid, names = runner_id_for(s), _head_fixtures(root, cache, s.path)
            if rid and names and rid.split("::", 1)[1].replace("::", ".") in names:
                out.add(s.id)
        return out
    ids = list(dict.fromkeys(s.id for s in spans))
    return {nid for nid, decs in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id, n.decorators", ids)
            if any(str(d).split("(", 1)[0].replace(" ", "") in _PYTEST_FIXTURES for d in decs or ())}


def looks_like_test(span: Span) -> bool:
    """A test the coverage map has not seen yet: a test-named function in a test file."""
    name = _PY_TEST_NAME if span.path.endswith(".py") else _TEST_NAME
    return bool(name.match(span.name or "") and _TEST_FILE.search(span.path))


class _TestResolver:
    def __init__(self, graph, spans: dict[str, list[Span]], root: str | None = None, project: str | None = None,
                 modules: dict[str, str] | None = None):
        self.graph = graph
        self.spans = spans
        self.root = root
        self.project = project
        self.modules = module_nodes(graph, project) if modules is None else modules
        self.by_dir: dict[str, list[str]] = defaultdict(list)
        for path in spans:
            self.by_dir[os.path.dirname(path) or "."].append(path)

    def resolve(self, runner_id: str) -> str | None:
        where, names = _split_runner_id(runner_id)
        if not names:  # a test file as a whole (Jest, Vitest): its Module node
            return self.modules.get(where)
        if where.endswith(CLASS_SOURCES):
            return self._jvm(where, names)
        files = [where] if where in self.spans else self.by_dir.get(where, [])
        cands = [s for f in files for s in self.spans[f] if s.name == names[-1]]
        if len(names) > 1 and not where.endswith(".rs"):
            tail = "." + ".".join(names)
            cands = [s for s in cands if (s.qualified_name or "").endswith(tail) or s.receiver == names[-2]]
        elif len(names) > 1 and len(cands) > 1 and where in self.spans:
            # Rust `file.rs::tests::name`: the inline modules tell same-named functions apart
            cands = [s for s in cands if rust_test_id(where, _read(self.root, where), s.lo, s.name) == runner_id]
        if len(cands) > 1 and not where.endswith(".rs"):
            # `file::test_x` names the module-level test, not a same-named method of a test class
            want = "::".join([where, *names])
            exact = [s for s in cands if runner_id_for(s) == want]
            if len(exact) == 1:
                cands = exact
        if len(cands) == 1:
            return cands[0].id
        if not cands and where.endswith(".rs"):
            # two files' `mod tests` holding a same-named fn can share one node (ids not scoped to the
            # file); that node stands for both tests -- selecting it runs both
            suffix = "::" + "::".join(names)
            ids = {s.id for path, spans in self.spans.items() for s in spans if s.name == names[-1]
                   and (rust_test_id(path, _read(self.root, path), s.lo, s.name) or "").endswith(suffix)}
            return ids.pop() if len(ids) == 1 else None
        if not cands and len(names) > 1:
            return self._inherited(files, names[-2], names[-1])
        if not cands and len(names) == 1:
            return self._class(files, names[0])
        return None

    def _jvm(self, path: str, names: list[str]) -> str | None:
        """`path::Outer::Inner::method`: the class defined in `path`, its nested classes by name, then
        the method -- its own, else the nearest one it inherits (an abstract base's test, which JUnit
        runs under each subclass). `path::Class` alone is the class (an engine running it as one test).
        Overloads share the id: the one carrying a test annotation stands for them."""
        rows = [r for r in self.graph.ro_query(
            "MATCH (f:File)-[:DEFINES|DEFINED_IN]-(c {name: $top}) WHERE (c:Class OR c:Record) "
            "AND coalesce(f.path, f.file_path) = $path AND NOT ()-[:HAS_NESTED_TYPE]->(c) RETURN DISTINCT c.id",
            {"top": names[0], "path": path}).result_set if in_project(r[0], self.project)]
        if len(rows) != 1:
            return None
        cls = rows[0][0]
        level = path.endswith(_CLASS_LEVEL)  # C#: every name is a type, the last the test class
        for inner in (names[1:] if level else names[1:-1] if len(names) > 1 else ()):
            rows = self.graph.ro_query("MATCH ({id: $id})-[:HAS_NESTED_TYPE]->(k {name: $name}) "
                                       "WHERE k:Class OR k:Record RETURN k.id",
                                       {"id": cls, "name": inner}).result_set
            if len(rows) != 1:
                return None
            cls = rows[0][0]
        if len(names) == 1 or level:
            return cls
        # its own, then a superclass's (the nearest), then an interface's default method: a class's
        # method wins over an interface's whatever their depth, and a test over a same-named helper
        fallback = None
        for q in ("MATCH ({id: $id})-[:HAS_METHOD]->(m {name: $name}) RETURN m.id, m.annotations, 0",
                  "MATCH p = ({id: $id})-[:EXTENDS*1..8]->(:Class)-[:HAS_METHOD]->(m {name: $name}) "
                  "RETURN m.id, m.annotations, length(p)",
                  "MATCH p = ({id: $id})-[:EXTENDS|IMPLEMENTS*1..8]->(:Interface)-[:HAS_METHOD]->(m {name: $name}) "
                  "RETURN m.id, m.annotations, length(p)"):
            rows = self.graph.ro_query(q, {"id": cls, "name": names[-1]}).result_set
            if rows:
                # a test at any depth over a nearer same-named helper (`Middle.inherited(int)`), then nearest
                rows = sorted(rows, key=lambda r: (not _jvm_test_annotated(r[1]), r[2], r[0]))
                if _jvm_test_annotated(rows[0][1]):
                    return rows[0][0]
                fallback = fallback or rows[0][0]  # a same-named helper: an inherited test wins over it
        return fallback

    def _class(self, files: list[str], cls: str) -> str | None:
        """A whole test class, for a runner that measures coverage per class (one server or fixture
        per class): its coverage belongs to the class node, not spread over methods that may not
        each have run all of it."""
        rows = [r for r in self.graph.ro_query(
            "MATCH (c:Class {name: $cls}) WHERE c.file_path IN $files RETURN DISTINCT c.id",
            {"cls": cls, "files": files}).result_set if in_project(r[0], self.project)]
        return rows[0][0] if len(rows) == 1 else None

    def _inherited(self, files: list[str], cls: str, method: str) -> str | None:
        """A test method the class inherits: pytest runs it as `Sub::test_x`, its node is on a base.
        Several bases defining `test_x` (an override, a diamond) are told apart by the class's
        method resolution order, the Python ingestor's `mro`: the first class in it that defines
        the method is the one the runner ran."""
        found = self._by_mro(files, cls, method)
        if found:
            return found
        rows = [r for r in self.graph.ro_query(
            "MATCH (c:Class {name: $cls})-[:EXTENDS*1..10]->(b)-[:HAS_METHOD]->(m {name: $m}) "
            "WHERE c.file_path IN $files RETURN DISTINCT m.id",
            {"cls": cls, "m": method, "files": files}).result_set if in_project(r[0], self.project)]
        return rows[0][0] if len(rows) == 1 else None


    def _by_mro(self, files: list[str], cls: str, method: str) -> str | None:
        rows = [r[1:] for r in self.graph.ro_query(
            "MATCH (c:Class {name: $cls}) WHERE c.file_path IN $files RETURN c.id, c.mro",
            {"cls": cls, "files": files}).result_set if in_project(r[0], self.project)]
        if len(rows) != 1 or not rows[0][0]:
            return None
        order = self._mro(list(rows[0][0]))
        hits = {qn: mid for qn, mid in self.graph.ro_query(
            "MATCH (k:Class)-[:HAS_METHOD]->(m {name: $m}) WHERE k.qualified_name IN $order "
            "RETURN k.qualified_name, m.id", {"m": method, "order": order}).result_set if in_project(mid, self.project)}
        return next((hits[k] for k in order if k in hits), None)

    def _mro(self, mro: list[str]) -> list[str]:
        """A class's `mro`, followed past its end: a base resolved in another file may carry the rest
        of the chain in its own `mro` only. Each class's own order is kept; classes already listed
        are not repeated."""
        out = list(dict.fromkeys(mro))
        seen, frontier = set(out), out[1:]
        while frontier:
            more = []
            for qn, sub in self.graph.ro_query(
                    "MATCH (k:Class) WHERE k.qualified_name IN $qns RETURN k.qualified_name, k.mro",
                    {"qns": frontier}).result_set:
                for x in sub or ():
                    if x not in seen:
                        seen.add(x)
                        out.append(x)
                        more.append(x)
            frontier = more
        return out


# -- ingest ------------------------------------------------------------------------------------
@dataclass
class IngestReport:
    tests: int = 0
    unresolved: list[str] = field(default_factory=list)
    nodes: int = 0
    edges: int = 0
    everywhere: int = 0  # functions every test depends on, flagged to run them all when changed


# A node that is no test but carries something a resync must carry over (`_lost_tests`, an order
# flag) has `is_test = false`: the snapshot's one indexed `is_test IN [true, false]` read finds it,
# also when no test is marked. The expression below recomputes it when one of them is removed.
_KEEP_IN_SNAPSHOT = ("CASE WHEN n.is_test = true THEN true WHEN n._lost_tests IS NOT NULL OR n._order_dependent = true "
                     "OR n._order_scope IS NOT NULL THEN false END")


_COVERS_BATCH = 5000  # COVERS edges per write: 2,000 -> 5,000 -> 10,000 took 5.2 -> 4.6 -> 4.4 s on 203k (Auryn)
_ADD_COVERS = {  # True: the test's edges were just deleted -- no edge to find first
    True: f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) CREATE (t)-[:{COVERS}]->(f)",
    False: f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) MERGE (t)-[:{COVERS}]->(f)",
}
# an edge only some of a test's parameter cases ran (`_only`, see `_case_of`): its test's edges are
# always rebuilt whole, so CREATE
_ADD_CASE_COVERS = (f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) "
                    f"CREATE (t)-[:{COVERS} {{_only: p[2]}}]->(f)")


class _Writer:
    """Writes run on a thread of their own, one at a time and in the order given (`_write`, with its
    timeout), while the caller goes on preparing the next. The first error stops the writing and is
    raised when the block ends; a bounded queue keeps the caller from running far ahead."""

    def __init__(self, graph, depth: int = 8):
        self.graph, self.error = graph, None
        self.queue: queue.Queue = queue.Queue(depth)
        self.thread = threading.Thread(target=self._run, name="auryn-covers-writer", daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def put(self, cypher: str, params: dict) -> None:
        if self.error is not None:
            raise self.error
        self.queue.put((cypher, params))

    def _run(self) -> None:
        while (job := self.queue.get()) is not None:
            if self.error is None:
                try:
                    _write(self.graph, *job)
                except Exception as e:  # noqa: BLE001 -- handed to the caller
                    self.error = e

    def __exit__(self, *exc) -> None:
        self.queue.put(None)
        self.thread.join()
        if self.error is not None and exc[0] is None:
            raise self.error


def ingest_coverage(graph, coverage: dict[str, dict[str, Iterable[int]]],
                    source_root: str | None = None, failed: Iterable[str] = (),
                    everywhere: dict[str, Iterable[int]] | None = None, complete: bool = False,
                    project: str | None = None, durations: dict[str, float] | None = None,
                    unmeasured: Iterable[str] = (), measured: Iterable[str] = (),
                    unrecorded: Iterable[str] | None = None, skipped_cases: Iterable[str] = (),
                    keep_cases: bool = True, untested_files: Iterable[str] | None = None,
                    ran_files: Iterable[str] = (),
                    per_object: dict[tuple[str, int], set[tuple[str, int]] | None] | None = None) -> IngestReport:
    """Record per-test coverage: {runner_id: {repo-relative path: executed lines}}. Each test node
    gets `is_test` and its runner ids, and its COVERS edges are replaced by what this coverage
    shows -- unless the node also stands for runner ids absent here (an inherited test method
    pytest runs once per subclass), whose edges are kept and added to.

    `everywhere` ({path: lines}): code every test depends on (run at import, outside any test).
    Its functions are flagged like code that runs once per process: a change to one runs every test.

    `complete`: this is the whole suite's coverage. Then no function is left waiting for the tests a
    resync removed (`_lost_tests`): what runs it now is all there is. Otherwise only the functions
    some test here ran stop waiting; the others still have no test of this run to show for it.

    `project`: the project the coverage is of, in a graph shared by several repositories.

    `durations` ({runner id without a parameter case: seconds}): how long each test took, all its
    cases (`test_collect.Collected.durations`), kept in `test_secs`. A failed test's time is not
    kept (it stopped early); an id with no new time keeps its last one.

    `unmeasured` (runner ids, without a parameter case): tests every case of which was skipped. What
    they test never ran here, so their coverage can't tell which changes need them: each is marked
    (`last_skipped`) to run on every selection until a run sees it run -- as a failed test is.
    `measured` (the same ids): tests a case of which ran, coverage context or not. A node standing
    for several runner ids (an inherited test, run under each subclass) loses the mark only once
    every one of them was seen to run: a partial run of one subclass's says nothing of the other's.

    `unrecorded` (runner ids, a parameter case's own): tests seen to start a process whose coverage
    wasn't recorded (`unrecorded_children`). A test (case) this coverage has lose its mark; one it
    hasn't, or ran skipped, keeps it. None: the coverage doesn't tell (a report read, not recorded
    by `coverage collect`): the marks stay as they are.

    `skipped_cases` (runner ids, a parameter case's own): cases skipped at run time. One that ran code
    before it skipped (it has coverage) is a case like the others, credited with the lines it ran
    (`_only`), and also listed in `_skipped_cases`: what it tests never ran, and its skip may hang on
    the environment (a platform, a device, a limit) rather than on code, so it runs on every
    selection until a run sees it run -- `last_skipped` for one case, as a test skipped after
    running code is marked whole. The test's other cases keep their own selection. One skipped
    before running any is unmeasured: the plugin runs it whenever its test is selected by case.

    `keep_cases`: keep parameter cases (`coverage collect`, which has every case's outcome). False for a
    report imported without outcomes: a case skipped in a fixture would look measured there.

    `untested_files`: the files every runner of the repository measured and ran no line of in the
    whole suite (`test_collect.untested_everywhere`), kept on the project's Project nodes in place of
    those before: a change to one is code no test runs, not a file outside what the coverage saw
    (`untested_files`, #1240). None: the recording doesn't tell (a part of the suite or of its runners
    ran): kept as is.

    `ran_files`: files the recording saw a line of run, raw (a child's function header too): taken off
    the untested ones, as is every file this coverage has a line of.

    `per_object` (`object_cache.read`): the functions seen to keep their result on the object they are
    read from. Those of which no object outlived its test are marked `_per_object`: their coverage is
    trusted, though they are `memoized` (`process_cached`). None: the recording doesn't tell, and no
    function keeps the mark. A part of the suite only takes marks away: the tests it left out may
    share an object."""
    spans = callable_spans(graph, project)
    # taken off before the coverage changes, put back after: a recording cut short leaves none wrongly
    trusted = {i for (i,) in graph.ro_query("MATCH (n:Entity) WHERE n._per_object = true RETURN n.id").result_set
               if in_project(i, project)}
    for chunk in _chunks(sorted(trusted)):
        _write(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) REMOVE n._per_object", {"ids": chunk})
    modules = module_nodes(graph, project)
    # code run at import (pytest collects every test module first): which test depends on it
    # coverage can't tell. A function there runs every test when it changes; so does a file's own
    # load-time code (a constant) when no test is known to run any of the file's code
    owners = _Owners(spans, modules)
    shared = sorted({i for path, lines in (everywhere or {}).items() for i in owners.ids(path, lines)})
    resolver = _TestResolver(graph, spans, source_root, project, modules)
    report = IngestReport(tests=len(coverage))
    runs: dict[str, list[tuple[str | None, dict[str, Iterable[int]]]]] = defaultdict(list)  # test node -> (case, files)
    ids_of: dict[str, set[str]] = defaultdict(set)
    cases: set[str] = set()  # nodes run under parameter cases: which of them were recorded before is not kept
    failed = set(failed)
    for runner_id, files in coverage.items():
        node_id = resolver.resolve(runner_id)
        if node_id is None:
            report.unresolved.append(runner_id)
            continue
        ids_of[node_id].add(_PARAMS.sub("", runner_id))
        if _PARAMS.sub("", runner_id) != runner_id:
            cases.add(node_id)
        runs[node_id].append((_case_of(runner_id), files))
    # an id one runner skipped and another ran (two environments) ran: its run is the measured one
    ran_ids = {_PARAMS.sub("", r) for r in measured}
    skipped_ids = {_PARAMS.sub("", r) for r in unmeasured} - ran_ids
    # tests seen to run with no coverage context of their own (none of the project's code ran in
    # them): not ingested, but a skipped mark of theirs may go
    ran_only: dict[str, set[str]] = defaultdict(set)
    unknown = {_PARAMS.sub("", r) for r in report.unresolved}  # tests the recording saw, with no node
    for rid in ran_ids:
        if rid in coverage:
            continue
        node_id = resolver.resolve(rid)
        if node_id is None:
            unknown.add(rid)
        elif node_id not in ids_of:
            ran_only[node_id].add(rid)
    unknown.update(r for r in skipped_ids if resolver.resolve(r) is None)
    unknown -= {r for rids in ids_of.values() for r in rids} | {r for rids in ran_only.values() for r in rids}
    # a test seen to leave the suite is dropped by the runner's whole list (mark_tests), not here:
    # a listed test this coverage has no outcome for is still one
    seen = {_PARAMS.sub("", r) for r in coverage} | ran_ids | skipped_ids
    _update_unknown_tests(graph, project, unknown, seen)
    # by case: a case run measured whole says nothing of another, run or not
    if unrecorded is not None:
        skipped_all = {_PARAMS.sub("", r) for r in unmeasured}  # every case skipped: none measured
        _update_project_tests(graph, project, "_unrecorded_children", unrecorded,
                              {r for r in coverage if _PARAMS.sub("", r) not in skipped_all})
    known, known_secs, was_skipped, old_cases, old_failed, old_late = {}, {}, set(), {}, {}, {}
    old_failed_ids: dict[str, set[str]] = {}
    for n, tids, secs, skip, kept, was_failed, fcases, late, fids in graph.ro_query(
            "UNWIND $ids AS id MATCH (t:Entity {id: id}) RETURN t.id, t.test_ids, t.test_secs, t.last_skipped, t._cases, "
            "t.last_failed, t._failed_cases, t._skipped_cases, t._failed_ids",
            {"ids": list(ids_of) + list(ran_only)}).result_set:
        known[n], known_secs[n] = tids, secs
        if skip:
            was_skipped.add(n)
        if kept:
            old_cases[n] = list(kept)
        if late:
            old_late[n] = set(late)
        if was_failed:  # the cases that failed (all of them when the test failed whole)
            old_failed[n] = set(fcases or kept or ())
            old_failed_ids[n] = set(failing_ids(tids, fids))

    disabled = _disabled_tests(graph, [n for n, rids in ids_of.items() if rids & skipped_ids])

    def still_skipped(n: str, this_run: set[str]) -> bool:
        """`n`'s skipped mark after this run: one of its ids skipped now, or marked before and an
        id of it not seen to run now. Never a test disabled outright: it runs nowhere."""
        if n in disabled:
            return False
        if this_run & skipped_ids:
            return True
        return n in was_skipped and not set(known.get(n) or ()) <= (this_run | ran_ids) - skipped_ids
    # a failed run's coverage is partial (it stopped early): it adds to what the test covered and
    # replaces nothing, and the test is marked so the next selection runs it again
    failed_ids = {_PARAMS.sub("", r) for r in failed}
    failing = {n for n, rids in ids_of.items() if rids & failed_ids}
    # part of the suite only: a test run under parameter cases may have had others, whose edges stay
    # nor does a run in which an id of the test was skipped (none of its cases ran here): the
    # coverage an earlier run, or another environment, recorded of it stays, and this run's adds
    replace = [n for n in ids_of if set(known.get(n) or ()) <= ids_of[n] and n not in failing
               and (complete or n not in cases) and not ids_of[n] & skipped_ids]
    replaced = set(replace)
    # Parameter cases (see `_case_of`): a node standing for one pytest test id, every run of it a
    # case's, keeps its cases. A test whose edges stay (a part of its cases ran, or it failed) has
    # them rebuilt whole: what each case ran before, and what this run adds -- an edge from before
    # without `_only` was every case of its time; one recorded before cases were kept, every case.
    case_list: dict[str, list[str]] = {}
    skipped_cases = list(skipped_cases)
    by_cases = {n for n, node_runs in runs.items()  # run by its cases: their outcomes are kept by case
                if len(ids_of[n] | set(known.get(n) or ())) == 1 and all(c is not None for c, _ in node_runs)}
    for n in by_cases if keep_cases else ():
        this = {c for c, _ in runs[n]}
        case_list[n] = sorted(this | (set() if n in replaced else set(old_cases.get(n) or ())))
    rebuilt = sorted(n for n in case_list if n not in replaced)
    before: dict[str, dict[str, set[str] | None]] = defaultdict(dict)  # node -> function -> its cases (None: all)
    for n, f, only in _rows(graph, f"UNWIND $ids AS id MATCH (t:Entity {{id: id}})-[c:{COVERS}]->(f:Entity) "
                                   "RETURN t.id, f.id, c._only", rebuilt, 100):
        kept = old_cases.get(n)
        before[n][f] = None if kept is None else {kept[i] for i in _decode_cases(only, len(kept))}
    # a node that had cases and now has none (no longer parametrized, or now run whole): every
    # edge it keeps is every case's
    uncased = sorted(n for n in old_cases if n in ids_of and n not in case_list and n not in replaced)
    failed_cases: dict[str, set[str] | None] = {}  # node -> the cases that failed (None: the test whole)
    node_of = {b: n for n, bs in ids_of.items() for b in bs}
    for r in failed:
        n = node_of.get(_PARAMS.sub("", r))
        if n in by_cases:
            c = _case_of(r)
            failed_cases[n] = None if c is None or (n in failed_cases and failed_cases[n] is None) \
                else (failed_cases.get(n) or set()) | {c}
    # a case that failed before and didn't run now (a part of the cases rerun, or it was skipped)
    # still failed: it runs again until a run of it passes -- a case since removed then names no
    # test the runner has, which the plugin and the runner's list leave out
    # -- and a case skipped now passed nothing; so too for a test whose cases aren't kept now: its
    # failed cases are, the test then selected whole
    skipped_now: dict[str, set[str]] = defaultdict(set)
    late_now: dict[str, set[str]] = defaultdict(set)  # ... of them, those that ran code first (a context)
    for r in skipped_cases:
        if (n := node_of.get(_PARAMS.sub("", r))) is not None and (c := _case_of(r)) is not None:
            skipped_now[n].add(c)
            if r in coverage:
                late_now[n].add(c)
    # a case skipped after running code runs on every selection (`_skipped_cases`) until a run sees it
    # run; one from before that this run didn't run stays so -- through a full recording, one it
    # skipped at setup (no longer among the measured cases, it is still selected by its id). A test
    # whose cases aren't kept is also marked whole (`last_skipped`), its cases still listed.
    late_cases: dict[str, list[str]] = {}
    late_whole: set[str] = set()
    for n in ids_of:
        ran_now = {c for c, _ in runs[n]} - skipped_now[n]
        still = old_late.get(n, set()) & skipped_now[n] if n in replaced else old_late.get(n, set()) - ran_now
        late = set() if n in disabled else late_now[n] | still  # (a test disabled outright runs nowhere)
        if n in case_list and n in replaced:
            late &= set(case_list[n]) | skipped_now[n]  # (one the full run doesn't have is gone)
        if late:
            late_cases[n] = sorted(late)
            if n not in case_list:
                late_whole.add(n)

    def whole_skipped(n: str) -> bool:
        """`n`'s `last_skipped`: as `still_skipped`, but not for a run whose skipped cases are each
        marked by case (a part of the cases rerun, all of them skipping after running code)."""
        if n in late_whole:
            return True
        if n in late_cases and n not in was_skipped and skipped_now[n] and skipped_now[n] <= set(late_cases[n]):
            return False
        return still_skipped(n, ids_of[n])
    for n in old_failed:
        if n not in ids_of:
            continue
        left = old_failed[n] - ({c for c, _ in runs.get(n, ())} - skipped_now[n])
        if not left:
            continue
        if failed_cases.get(n, set()) is not None:
            failed_cases[n] = (failed_cases.get(n) or set()) | left
            failing.add(n)
    # Each runner id keeps its own outcome: one that ran now failed or passed now; one that didn't
    # run (a sibling class of an inherited test not in this run, or skipped) failed if it last did --
    # not a test now disabled outright, which runs nowhere.
    failed_by_id: dict[str, list[str] | None] = {}
    for n in ids_of:
        ids_now = ids_of[n] | set(known.get(n) or ())  # (a sibling that failed before its coverage began has none)
        ran_now = (ids_of[n] | (ran_ids & ids_now)) - skipped_ids
        fids = (ids_now & failed_ids) | (set() if n in disabled else old_failed_ids.get(n, set()) - ran_now)
        if fids:
            failing.add(n)
        elif n in failing:  # a case that failed before, of its one id -- if the runner still lists that id
            fids = old_failed_ids.get(n, set()) & ids_now
            if not fids:
                failing.discard(n)
        failed_by_id[n] = sorted(fids) if n in failing else None
    rows = [{"id": n, "test_ids": sorted(ids_of[n] | set(known.get(n) or ())), "failed": n in failing,
             "failed_ids": failed_by_id[n],
             "skipped": whole_skipped(n), "cases": case_list.get(n),
             "failed_cases": sorted(failed_cases[n]) if n in failing and failed_cases.get(n) else None,
             "late": late_cases.get(n)}
            for n in ids_of]
    for row in rows:  # each id's new time, else its last one
        # which ids were skipped: only when nothing about the test's other ids is unknown (a part of the
        # suite, an id not seen) or kept by case name for all of them (a case skipped after running code)
        n, ids = row["id"], set(row["test_ids"])
        row["skipped_ids"] = sorted(ids & skipped_ids) or None if (
            complete and row["skipped"] and ids <= ran_ids | skipped_ids and n not in late_cases and n not in old_late) else None
        times = test_seconds(row["test_ids"], known_secs.get(row["id"]))
        times.update({i: (durations or {})[i] for i in ids_of[row["id"]]
                      if i not in failed_ids and (durations or {}).get(i, -1) >= 0})
        row["secs"] = _secs_list(times)
    # The writes go out from a thread of their own, in order, while the lines are mapped to functions
    # here: the server writes one graph serially, but it needn't wait for the mapping, nor it for them.
    covered: set[str] = set()
    pairs = 0
    # The whole suite saw all the code that runs at import: the flags it set for that before
    # (`_import_time`) are recomputed, not kept. One that two runs in different orders also set
    # (`_order_check`) stays: one run cannot disprove it. So does one an older version set, whose
    # origin is not recorded.
    stale = []
    if complete and everywhere is not None:
        keep = set(shared)
        stale = [i for (i,) in graph.ro_query(
            "MATCH (n:Entity) WHERE n._import_time = true RETURN n.id").result_set
            if in_project(i, project) and i not in keep]
    holders = _holders(spans)
    # an edge that stays, or is rebuilt from what it was, says what it said before (read here: the writer
    # deletes the ones to rebuild)
    kept_inner = {(t, f): inner for t, f, inner in _rows(
        graph, f"UNWIND $ids AS id MATCH (t:Entity)-[c:{COVERS}]->(f:Entity {{id: id}}) RETURN t.id, f.id, c._inner",
        sorted(holders) if len(replaced) < len(ids_of) else [], 100) if t in ids_of and t not in replaced}
    with _Writer(graph) as writer:
        for chunk in _chunks(stale):  # two runs in different orders flagged it too: the flag stays
            writer.put("UNWIND $ids AS id MATCH (n:Entity {id: id}) REMOVE n._import_time "
                       "WITH n WHERE n._order_check IS NULL REMOVE n._order_dependent "
                       f"SET n.is_test = {_KEEP_IN_SNAPSHOT}", {"ids": chunk})
        for chunk in _chunks(shared):
            writer.put("UNWIND $ids AS id MATCH (n:Entity {id: id}) SET n._order_dependent = true, "
                       "n._import_time = true, n.is_test = coalesce(n.is_test, false)", {"ids": chunk})
        for chunk in _chunks(rows):
            # (`_cases` / `_failed_cases` null on a test without cases: no property)
            writer.put("UNWIND $rows AS r MATCH (t:Entity {id: r.id}) SET t.is_test = true, "
                       "t.test_ids = r.test_ids, t.last_failed = r.failed, t.last_skipped = r.skipped, "
                       "t.test_secs = r.secs, t._cases = r.cases, t._failed_cases = r.failed_cases, "
                       "t._skipped_cases = r.late, t._failed_ids = r.failed_ids, t._skipped_ids = r.skipped_ids", {"rows": chunk})
        for chunk in _chunks(replace + rebuilt):
            writer.put(f"UNWIND $ids AS id MATCH (t:Entity {{id: id}})-[c:{COVERS}]->() DELETE c", {"ids": chunk})
        for chunk in _chunks(uncased):
            writer.put(f"UNWIND $ids AS id MATCH (t:Entity {{id: id}})-[c:{COVERS}]->() REMOVE c._only", {"ids": chunk})
        # A replaced test's edges were all deleted just above (the writes run in order), and a test's
        # functions are a set: CREATE adds each edge once, without MERGE's check for one already
        # there. A test whose edges stay (failed, part of its cases) adds to them: MERGE -- unless
        # it has cases, whose edges were deleted to be rebuilt.
        fresh_ids = replaced | set(rebuilt)
        owners = _Owners(spans, modules)
        marks: list = []
        batch: dict = {True: [], False: [], "cases": []}

        def flush(key, query, every=False):
            while len(batch[key]) >= _COVERS_BATCH or (every and batch[key]):
                writer.put(query, {"pairs": batch[key][:_COVERS_BATCH]})
                del batch[key][:_COVERS_BATCH]
        for node_id, node_runs in runs.items():
            if node_id in case_list:
                names = case_list[node_id]
                index = {c: i for i, c in enumerate(names)}
                by_fn: dict[str, set[int]] = defaultdict(set)
                for case, files in node_runs:
                    i = index[case]
                    for path, lines in files.items():
                        for f in owners.ids(path, lines):
                            by_fn[f].add(i)
                for f, had in before.get(node_id, {}).items():
                    by_fn[f].update(range(len(names)) if had is None else (index[c] for c in had if c in index))
                by_fn.pop(node_id, None)
                ran = set(by_fn)
                for f in sorted(by_fn):
                    only = _encode_cases(by_fn[f], len(names))
                    if only is None:
                        batch[True].append([node_id, f])
                    else:
                        batch["cases"].append([node_id, f, only])
            else:
                ran = set()
                for _, files in node_runs:
                    for path, lines in files.items():
                        ran |= owners.ids(path, lines)
                ran.discard(node_id)
                batch[node_id in fresh_ids].extend([node_id, f] for f in sorted(ran))
            covered |= ran
            pairs += len(ran)
            for f in ran & holders.keys():
                if inner := kept_inner.get((node_id, f), holders[f]):
                    marks.append([node_id, f, inner])
            flush(True, _ADD_COVERS[True])
            flush(False, _ADD_COVERS[False])
            flush("cases", _ADD_CASE_COVERS)
        flush(True, _ADD_COVERS[True], True)
        flush(False, _ADD_COVERS[False], True)
        flush("cases", _ADD_CASE_COVERS, True)
        for chunk in _chunks(marks):  # last: a recording cut short leaves edges without it, never with it wrongly
            writer.put(SET_INNER, {"pairs": chunk})
    _mark_per_object(graph, spans, per_object, None if complete else trusted, covered)
    cleared = [n for n, rids in ran_only.items() if n in was_skipped and not still_skipped(n, rids)]
    for chunk in _chunks(cleared):
        _write(graph, "UNWIND $ids AS id MATCH (t:Entity {id: id}) SET t.last_skipped = false", {"ids": chunk})
    # ... and the outcome of each id of it that ran (not of a test whose failures are kept by case)
    outcomes = []
    for n, rids in ran_only.items():
        if (n in old_failed_ids or rids & failed_ids) and not old_failed.get(n):
            fids = (old_failed_ids.get(n, set()) - rids) | (rids & failed_ids)
            outcomes.append({"id": n, "failed": bool(fids), "failed_ids": sorted(fids) or None})
    for chunk in _chunks(outcomes):
        _write(graph, "UNWIND $rows AS r MATCH (t:Entity {id: r.id}) WHERE t.is_test = true "
                      "SET t.last_failed = r.failed, t._failed_ids = r.failed_ids", {"rows": chunk})
    report.nodes, report.edges, report.everywhere = len(rows), pairs, len(shared)
    _stamp_body_hashes(graph, set(ids_of) | covered | set(shared))
    # no longer waiting: `_lost_tests` goes, and the `is_test = false` that kept it in the snapshot
    unlost = f"REMOVE n._lost_tests SET n.is_test = {_KEEP_IN_SNAPSHOT}"
    if complete and project is None:
        _write(graph, f"MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL {unlost}", {})
    elif complete:  # this project's only, in a graph shared by several
        mine = [i for (i,) in graph.ro_query("MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL RETURN n.id").result_set
                if in_project(i, project)]
        for chunk in _chunks(mine):
            _write(graph, f"UNWIND $ids AS id MATCH (n:Entity {{id: id}}) {unlost}", {"ids": chunk})
    else:
        for chunk in _chunks(sorted(covered)):
            _write(graph, f"UNWIND $ids AS id MATCH (n:Entity {{id: id}}) WHERE n._lost_tests IS NOT NULL {unlost}",
                   {"ids": chunk})
    # ... and what a resync removed is no longer code a test's recorded run went through (`_gone_ran`),
    # once that test's coverage is replaced (not kept for cases or runner ids this run didn't take) --
    # or every case it had ran again, none failed nor skipped (`rebuilt`): none of them can run code
    # no longer there, and a test whose edges only grow would keep the mark until the next full
    # recording, selected on every change. A case from before this run lacks (a part of the cases
    # rerun, or one whose id changes from run to run) keeps it, and so does a test whose cases weren't
    # known before (a report imported without them, `coverage ingest`): which of them ran isn't known.
    stale = sorted(replaced | {n for n in rebuilt if n not in failing and not ids_of[n] & skipped_ids
                               and not skipped_now[n] and set(known.get(n) or ()) <= ids_of[n]
                               and old_cases.get(n) and set(old_cases[n]) <= {c for c, _ in runs[n]}})
    for chunk in _chunks(stale):
        _write(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._gone_ran IS NOT NULL REMOVE n._gone_ran",
               {"ids": chunk})
    # last, once the marks that keep tests running (`_unrecorded_children`, ...) are written: the
    # files no test runs. Any other coverage only takes from them the files it saw run.
    ran_files = set(ran_files) | {p for files in coverage.values() for p, lines in files.items() if lines}
    ran_files |= {p for p, lines in (everywhere or {}).items() if lines}
    old_untested = set(_project_tests(graph, project, "_untested_files"))
    new_untested = set(untested_files if untested_files is not None else old_untested)
    new_untested -= ran_files
    if new_untested != old_untested and (ids := _project_ids(graph, project)):
        _write(graph, "UNWIND $ids AS id MATCH (p:Project {id: id}) SET p._untested_files = $files",
               {"ids": ids, "files": sorted(new_untested) or None})
    return report


# A test switched off for good, in its source -- not one skipped under a condition (a platform, a
# missing dependency: `skipif`, an assumption), which the test jobs may meet: it runs nowhere, so
# its skip says nothing of what the recording missed
_DISABLING_DECORATORS = {"pytest.mark.skip", "mark.skip", "unittest.skip"}  # (a bare `skip` may be an alias of anything)
_DISABLING_ANNOTATIONS = {"Disabled", "Ignore", "org.junit.jupiter.api.Disabled", "org.junit.Ignore"}


def _disabling(annotations) -> bool:
    """Whether a JVM method's or class's annotations disable it outright (`@Disabled`, `@Ignore`)."""
    return any(str(a).lstrip("@") in _DISABLING_ANNOTATIONS for a in annotations or ())


def _disabled_tests(graph, ids: list[str]) -> set[str]:
    """Those of the test nodes `ids` disabled outright: a Python test (or its class) decorated with
    `pytest.mark.skip` / `unittest.skip`, a JUnit test (or its class) annotated `@Disabled` /
    `@Ignore`. Not by its class when it stands for several runner ids (inherited by subclasses: the
    declaring class's mark may not be each subclass's)."""
    def off(decorators, annotations) -> bool:
        return (any(d.split("(", 1)[0].strip() in _DISABLING_DECORATORS for d in decorators or ())
                or any(a.lstrip("@") in _DISABLING_ANNOTATIONS for a in annotations or ()))
    out = set()
    for chunk in _chunks(ids):
        for tid, dec, ann, cdec, cann, n_ids in graph.ro_query(
                "UNWIND $ids AS id MATCH (t:Entity {id: id}) OPTIONAL MATCH (c)-[:HAS_METHOD]->(t) "
                "RETURN t.id, t.decorators, t.annotations, c.decorators, c.annotations, size(coalesce(t.test_ids, []))",
                {"ids": chunk}).result_set:
            if off(dec, ann) or (n_ids <= 1 and off(cdec, cann)):
                out.add(tid)
    return out


@dataclass
class MarkReport:
    marked: int = 0
    unmarked: list[str] = field(default_factory=list)  # runner ids of nodes the list no longer names
    unresolved: list[str] = field(default_factory=list)


def mark_tests(graph, runner_ids: Iterable[str], source_root: str | None = None, unmark: bool = True,
               project: str | None = None) -> MarkReport:
    """Mark the functions the runner lists (`read_test_list`) as tests -- `is_test`, `test_ids` --
    coverage or not. In the languages the list speaks for, a function marked before but no longer
    listed (renamed, deleted, disabled, or a helper once taken for a test) stops being a test and
    loses its COVERS edges; tests of other languages are left as they are. Not with `unmark` False:
    the list is only some of the runners' (another runner's tests, in the same language, are
    missing from it, not gone)."""
    spans = callable_spans(graph, project)
    runner_ids = list(runner_ids)
    listed = TestList(runner_ids, _TestResolver(graph, spans, source_root, project), spans)
    rep = MarkReport(marked=len(listed.by_node), unresolved=listed.unresolved)
    rows = [{"id": n, "test_ids": sorted(r)} for n, r in listed.by_node.items()]
    # Some of the runners only (`unmark` False): a test's ids from the runners not run stay, added to.
    ids = "r.test_ids" if unmark else \
        "[x IN coalesce(t.test_ids, []) WHERE NOT x IN r.test_ids] + r.test_ids"
    # a test's cases are its runner id's: another id now (an inherited method listed under another
    # class) has none measured, so it is selected whole until a recording measures its cases
    renamed = [n for n, tids, kept in _rows(graph, "UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t._cases IS NOT NULL "
                                                   "RETURN t.id, t.test_ids, t._cases", list(listed.by_node))
               if set(tids or ()) != set(listed.by_node[n])]
    for chunk in _chunks(renamed):
        # (a case marked skipped after running code then marks its test whole, and stays listed)
        _write(graph, "UNWIND $ids AS id MATCH (t:Entity {id: id}) SET t.last_skipped = "
                      "(t.last_skipped = true OR t._skipped_cases IS NOT NULL) REMOVE t._cases", {"ids": chunk})
    for chunk in _chunks(rows):  # an id new to the test: what the recording saw of its others isn't all of it
        _write(graph, "UNWIND $rows AS r MATCH (t:Entity {id: r.id}) WHERE t._skipped_ids IS NOT NULL "
                      "AND any(i IN r.test_ids WHERE NOT i IN coalesce(t.test_ids, [])) REMOVE t._skipped_ids", {"rows": chunk})
    for chunk in _chunks(rows):  # `test_secs` names its ids: it stays as it is
        _write(graph, f"UNWIND $rows AS r MATCH (t:Entity {{id: r.id}}) SET t.is_test = true, t.test_ids = {ids}",
               {"rows": chunk})
    path_of = {sp.id: sp.path for ss in spans.values() for sp in ss}
    path_of.update({mid: path for path, mid in listed.resolver_modules.items()})  # file-level tests
    stale = [] if not unmark else [(nid, tids) for nid, tids in graph.ro_query(
        "MATCH (t:Entity) WHERE t.is_test = true RETURN t.id, t.test_ids").result_set
        if nid not in listed.by_node and nid in path_of and listed.covers(path_of[nid])]
    for chunk in _chunks([nid for nid, _ in stale]):
        _write(graph, f"UNWIND $ids AS id MATCH (n:Entity {{id: id}}) OPTIONAL MATCH (n)-[c:{COVERS}]->() "
                      f"DELETE c REMOVE n.is_test, n.test_ids, n.test_secs, n.last_failed, n.last_skipped, n._cases, "
                      f"n._failed_cases, n._skipped_cases, n._failed_ids SET n.is_test = {_KEEP_IN_SNAPSHOT}",
               {"ids": chunk})
    rep.unmarked = sorted(r for _, tids in stale for r in tids or ())
    # a listed test with no node runs on every change (unknown_tests); with the whole list, one it no
    # longer has, in a language it speaks for (its unresolved ids' too), is gone
    gone = [r for r in unknown_tests(graph, project)
            if unmark and r not in listed.id_set and _speaks_for(listed, r)]
    _update_unknown_tests(graph, project, listed.unresolved, [*listed.ids, *gone])
    # a marked case the whole list no longer has (a parameter case dropped) goes, its test listed or not
    every = set(runner_ids)
    _update_project_tests(graph, project, "_unrecorded_children", (), [
        r for r in unrecorded_children(graph, project) if unmark and r not in every and _speaks_for(listed, r)])
    _stamp_body_hashes(graph, listed.by_node)
    return rep


# -- surviving a resync ------------------------------------------------------------------------
def _mark_per_object(graph, spans: dict[str, list[Span]], seen: dict[tuple[str, int], set[tuple[str, int]] | None] | None,
                     had: set[str] | None, covered: set[str]) -> None:
    """Mark `_per_object` (see `ingest_coverage`): the memoized functions `seen` on no shared object.
    `had`: those marked before a run of part of the suite (None: a whole run); each stays unless
    this run covered it and saw otherwise."""
    if seen is None:
        return
    owners = _Owners(spans)
    under: dict[str, set[str]] = defaultdict(set)
    shared: set[str] = set()  # or read by a test the coverage doesn't name
    for (path, line), places in seen.items():
        for f in owners.ids(path, [line]) if line else {s.id for s in spans.get(path, ())}:  # (0: the whole file)
            if places is None:
                shared.add(f)
            else:
                under[f] |= {c for p, ln in places for c in owners.ids(p, [ln])}
    own = set(under) - shared
    if had is not None:
        own = (own & had) | (had - covered - shared)
    cached = {i for (i,) in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n.memoized = true RETURN n.id",
                                  sorted(own.union(*under.values())))}
    own &= cached
    # read under a function whose own result is kept for the process: what that made of it is too
    while kept := {f for f in own if (under[f] - {f}) & (cached - own)}:
        own -= kept
    for chunk in _chunks(sorted(own)):
        _write(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) SET n._per_object = true", {"ids": chunk})


def mark_order_dependent(graph, first: dict[str, dict[str, Iterable[int]]],
                         second: dict[str, dict[str, Iterable[int]]], project: str | None = None) -> dict[str, list[str]]:
    """Flag the functions whose coverage depends on the order the tests ran in, from two runs of the
    suite in different orders (`first`, `second`: runner id -> {path: lines}). Setup shared by the
    tests of a class or module (a `setup_class`, a module-scoped fixture) is credited to whichever of
    them ran first: both runs credit it to the same test files, and a change to it selects every
    test in those files (`_order_scope`). Code that runs once per process -- a lazy compile, a cache
    fill, a singleton's setup -- is credited to whichever test anywhere reached it first: the runs
    credit it to different files, and a change to it runs every test (`_order_dependent`). Returns
    {"process": ids, "scope": ids}; a flag, once set, stays."""
    spans = callable_spans(graph, project)
    # by parameter case: a test's cases are selected apart (`_case_of`), so code run once for all
    # of them, credited to whichever ran first, is setup they share -- a case id that differs from
    # run to run (built from a set, a repr) is in neither, and compared by its test only
    full = set(first) & set(second)
    common = full | ({_PARAMS.sub("", r) for r in first} & {_PARAMS.sub("", r) for r in second})

    def key(runner_id: str) -> str:
        return runner_id if runner_id in full else _PARAMS.sub("", runner_id)
    owners = _Owners(spans, module_nodes(graph, project))  # a file's own load-time code too

    def covering(coverage) -> dict[str, set[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        for runner_id, files in coverage.items():
            rid = key(runner_id)
            if rid not in common:
                continue
            for path, lines in files.items():
                for sid in owners.ids(path, lines):
                    out[sid].add(rid)
        return out

    def files(rids: set[str]) -> set[str]:
        return {r.split("::", 1)[0] for r in rids}

    a, b = covering(first), covering(second)
    process, scope = [], {}
    for f in sorted(set(a) | set(b)):
        ta, tb = a.get(f, set()), b.get(f, set())
        if ta == tb:
            continue
        if files(ta) == files(tb):
            scope[f] = sorted(files(ta))
        else:
            process.append(f)
    for chunk in _chunks(process):
        _write(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) "
                      "SET n._order_dependent = true, n._order_check = true, n.is_test = coalesce(n.is_test, false)",
               {"ids": chunk})
    for chunk in _chunks([{"id": f, "files": fs} for f, fs in scope.items()]):
        _write(graph, "UNWIND $rows AS r MATCH (n:Entity {id: r.id}) "
                      "SET n._order_scope = r.files, n.is_test = coalesce(n.is_test, false)", {"rows": chunk})
    return {"process": process, "scope": sorted(scope)}


def _project_ids(graph, project: str | None) -> list[str]:
    return [pid for (pid,) in graph.ro_query("MATCH (p:Project) RETURN p.id").result_set if in_project(pid, project)]


def coverage_commit(graph, project: str | None = None) -> str | None:
    """The commit the graph's coverage was recorded at, if known: every test's COVERS edges describe
    the code as it was there. Selecting from an older one than a change's base would miss what
    changed in between (a push still being recorded, a branch rebased onto newer commits), so
    `tests-for` diffs from it. None: unknown (never recorded, or recorded on uncommitted changes)."""
    shas = {sha for pid, sha in graph.ro_query("MATCH (p:Project) RETURN p.id, p._coverage_sha").result_set
            if sha and in_project(pid, project)}
    return shas.pop() if len(shas) == 1 else None


def set_coverage_commit(graph, sha: str | None, project: str | None = None) -> None:
    """Record (None: forget) the commit the coverage was recorded at, on the project's Project nodes:
    a hidden property, which code syncs leave alone and graph copies carry."""
    ids = _project_ids(graph, project)
    if ids:
        _write(graph, "UNWIND $ids AS id MATCH (p:Project {id: id}) SET p._coverage_sha = $sha",
               {"ids": ids, "sha": sha})


def unknown_tests(graph, project: str | None = None) -> list[str]:
    """The runner ids (without a parameter case) of the tests the recording saw -- listed, ran or
    skipped -- that have no node in the graph: a definition the parser can't see (made by `exec`, a
    `globals()` write), or a graph behind the tests. No coverage of theirs is stored, so no change
    can be traced to them: `tests-for` selects each on every change until a recording finds its node."""
    return _project_tests(graph, project, "_unknown_tests")


def unrecorded_children(graph, project: str | None = None) -> list[str]:
    """The runner ids (a parameter case's own) of the tests whose last recording saw them start a
    process whose coverage wasn't recorded (test_collect's `unrecorded`: a child killed, started
    with `-E`, by another Python...). What they run there is unknown, so `tests-for` selects each
    on every change until a recording measures it whole."""
    return _project_tests(graph, project, "_unrecorded_children")


NEVER_LISTED = "never recorded (no runner lists it)"
# why select_tests takes a test whatever changed (its last run, the graph, the list): none of them
# says a change selects it
UNCONDITIONAL = frozenset({"failed last run", "skipped when recorded", "no node in the graph", NEVER_LISTED,
                           "starts processes whose coverage wasn't recorded"})


def never_listed_tests(graph, project: str | None = None) -> list[str]:
    """The runner ids of the test classes the graph knows that the last whole recording's runners
    did not list (`update_never_listed_tests`): a test project no runner covers (an `exclude` glob
    that caught it, a folder no runner is rooted at). No coverage of theirs is stored, so no change
    can be traced to them: `tests-for` selects each on every change (NEVER_LISTED) until a runner
    lists it."""
    return _project_tests(graph, project, "_never_listed_tests")


def _class_lang(path: str) -> str | None:
    """The language family of a class-based test file: one runner lists a family's tests (a JUnit
    runner Java's and Kotlin's alike)."""
    return "jvm" if path.endswith(JVM_SOURCES) else ".cs" if path.endswith(_CLASS_LEVEL) else None


def _subtypes(graph, ids: Iterable[str], depth: int = 8) -> set[str]:
    """The types extending or implementing any of `ids`, up to `depth` levels -- interfaces too, which
    pass a default test on to the classes implementing them: walked a level at a time, each type
    once (see _supertypes)."""
    seen: set[str] = set()
    frontier = set(ids)
    for _ in range(depth):
        nxt = {s for (s,) in _rows(graph, "UNWIND $ids AS id MATCH (k)-[:EXTENDS|IMPLEMENTS]->(:Entity {id: id}) "
                                          "WHERE k:Class OR k:Record OR k:Interface RETURN DISTINCT k.id", sorted(frontier))
               if s} - seen
        if not nxt:
            break
        seen |= nxt
        frontier = nxt
    return seen


def class_test_ids(graph, project: str | None = None) -> dict[str, list[str]]:
    """{class node id: runner ids} for every concrete test class of the class-based languages
    (CLASS_SOURCES) the graph knows: a class or record, not abstract, with a test method of its own
    or inherited (`_jvm_test_annotated`, not disabled). Its ids are the ones its language's runner
    lists: `path::Outer::Inner` for C#, a method's `path::Class::method` for the JVM's (see
    jvm_test_ids). A class defined in several files (C# `partial`) has an id per file."""
    tests: dict[str, set[str]] = defaultdict(set)  # declaring type -> its test methods' names
    # a method disabled itself (`@Disabled`) runs nowhere; a class's mark is checked on the class a
    # test runs under, below (JUnit doesn't inherit it: an enabled subclass of a disabled base runs)
    for mid, kid, name, ann in graph.ro_query(
            "MATCH (k)-[:HAS_METHOD]->(m) WHERE m.annotations IS NOT NULL AND (k:Class OR k:Record OR k:Interface) "
            "RETURN m.id, k.id, m.name, m.annotations").result_set:
        if _jvm_test_annotated(ann) and in_project(mid, project) and not _disabling(ann):
            tests[kid].add(name)
    if not tests:
        return {}
    classes = set(tests) | _subtypes(graph, tests)
    supers = _supertypes(graph, sorted(classes))
    out: dict[str, set[str]] = defaultdict(set)
    for kid, path, chain, ann in _rows(
            graph, "UNWIND $ids AS id MATCH (k:Entity {id: id}) WHERE (k:Class OR k:Record) "
                   "AND NOT coalesce(k.is_abstract, false) MATCH p = (top)-[:HAS_NESTED_TYPE*0..6]->(k) "
                   "WHERE NOT ()-[:HAS_NESTED_TYPE]->(top) MATCH " + _FILE_OF_TOP + " "
                   "RETURN DISTINCT k.id, coalesce(f.path, f.file_path), [n IN nodes(p) | n.name], k.annotations",
            sorted(classes)):
        if not (path and path.endswith(CLASS_SOURCES) and in_project(kid, project)) or _disabling(ann):
            continue
        names = set(tests.get(kid, ())).union(*(tests.get(s, ()) for s in supers.get(kid, ())))
        out[kid].update(_test_id(path, chain, n) for n in names)
    return {k: sorted(v) for k, v in out.items() if v}


def _class_key(rid: str) -> str:
    """The class a class-based test's runner id names: a C# id is its class's, a JVM id its method's."""
    return rid if _class_lang(rid.split("::", 1)[0]) == ".cs" else rid.rsplit("::", 1)[0]


def unlisted_class_tests(graph, listed: Iterable[str], project: str | None = None) -> list[str]:
    """The runner ids of the concrete test classes (`class_test_ids`) no id of which `listed` (every
    runner's whole list) has -- a C# class by its id, a JVM class by any of its methods' -- in the
    languages `listed` has a test of: a repository with no runner for a language gets none of it."""
    listed_classes: set[str] = set()
    langs: set[str] = set()
    for rid in listed:
        rid = _PARAMS.sub("", rid)
        where = rid.split("::", 1)[0]
        lang = _class_lang(where)
        if lang is None:
            continue
        langs.add(lang)
        listed_classes.add(_class_key(rid))
    if not langs:
        return []
    out: set[str] = set()
    for ids in class_test_ids(graph, project).values():
        if _class_lang(ids[0].split("::", 1)[0]) not in langs:
            continue
        if not {_class_key(i) for i in ids} & listed_classes:  # (a partial class one file of which the runner names is listed)
            out.update(ids)
    return sorted(out)


def update_never_listed_tests(graph, listed: Iterable[str], project: str | None = None) -> list[str]:
    """After a recording whose `listed` is every runner's whole list: keep `never_listed_tests`, the
    concrete test classes the graph knows and no runner listed (`unlisted_class_tests`), in place of
    those before. Returns them."""
    found = unlisted_class_tests(graph, listed, project)
    ids = _project_ids(graph, project)
    if ids and set(found) != set(never_listed_tests(graph, project)):
        _write(graph, "UNWIND $ids AS id MATCH (p:Project {id: id}) SET p._never_listed_tests = $tests",
               {"ids": ids, "tests": found or None})
    return found


def untested_files(graph, project: str | None = None) -> set[str]:
    """The files the last whole recording's runners all measured and ran no line of
    (`ingest_coverage`'s `untested_files`): code no test runs."""
    return set(_project_tests(graph, project, "_untested_files"))


def _project_tests(graph, project: str | None, prop: str) -> list[str]:
    """The runner ids a hidden list property of the project's Project nodes holds."""
    out: set[str] = set()
    for pid, tids in graph.ro_query(f"MATCH (p:Project) RETURN p.id, p.{prop}").result_set:
        if tids and in_project(pid, project):
            out.update(tids)
    return sorted(out)


def _update_project_tests(graph, project: str | None, prop: str, marked: Iterable[str], seen: Iterable[str]) -> None:
    """Keep a hidden list of runner ids on the project's Project nodes (as `_coverage_sha` is kept
    there): the ids a recording `seen` leave it, its `marked` ones join it."""
    ids = _project_ids(graph, project)
    if not ids:
        return
    old = set(_project_tests(graph, project, prop))
    new = set(marked) | (old - set(seen))
    if new != old:
        _write(graph, f"UNWIND $ids AS id MATCH (p:Project {{id: id}}) SET p.{prop} = $tests",
               {"ids": ids, "tests": sorted(new) or None})


def _update_unknown_tests(graph, project: str | None, unknown: Iterable[str], seen: Iterable[str]) -> None:
    """Keep `unknown_tests`: the ids a recording `seen` (resolved or not) leave it, its `unknown` ones
    join it."""
    unknown = set(unknown)
    if unknown:  # a node already standing for it (an inherited test's id, under each subclass) knows it
        unknown -= {r for tids in _marked(graph, project) for r in tids}
    _update_project_tests(graph, project, "_unknown_tests", unknown, seen)


# -- coverage readers --------------------------------------------------------------------------
_CHILD_IMPORT = "|child-import"  # child_coverage.IMPORT: a child process's import-time code
_CHILD_RUN = "|child"  # child_coverage.RUN: the rest of what a child process runs
def read_pytest_json(path: str, repo_root: str, imports: str | None = None,
                     first_imports: dict[str, set[str]] | None = None,
                     everywhere: dict[str, set[int]] | None = None,
                     fixtures: dict[str, tuple[str, set[str]]] | None = None,
                     listed: Iterable[str] | None = None,
                     promoted: dict[str, set[int]] | None = None,
                     compiled: dict[str, dict[str, set[int]]] | None = None,
                     untested: set[str] | None = None, ran: set[str] | None = None,
                     in_children: dict[str, set[int]] | None = None) -> dict[str, dict[str, set[int]]]:
    """`coverage json --show-contexts` from a `pytest --cov --cov-context=test` run, or the same
    read by Auryn's reader (`coverage_reader`: contexts grouped by the lines they ran, in a file).
    Context `path::name|phase` -> runner id `path::name` (setup and teardown count as the test's own
    run).

    What ran outside any test (the empty context: conftest, plugins, importing the test modules)
    counts too: a test's outcome can hang on it (attrs' test modules build classes with
    `@attrs.define` as they are imported). By default it belongs to every test. `imports`, the same
    report from a `--collect-only` run under Auryn's import plugin, narrows it: a line that ran only
    while importing given test modules (context `path|import`) belongs to their tests. Not when the
    repository module holding it was first imported then (`first_imports[path]`): its import-time
    code runs once, under whichever test module comes first, and every test depends on it. A test
    module's own file is always first imported by its own import: its lines are its tests'.

    What belongs to every test goes into `everywhere` ({path: lines}) when given, instead of into
    each test: networkx's import-time machinery would be 23 functions x 10,000 tests of COVERS.

    `fixtures` ({context: (fixture, tests)}, from `test_collect`'s fixture plugin): a fixture wider
    than a test sets up once, under a context of its own named after the first test needing it; its
    lines belong to every test that used it. A line every test of the suite (`listed`: the ids pytest
    collected, every one of them, not just those run) ran through some fixture instance -- an
    autouse session fixture, set up once per xdist process -- goes into `everywhere` instead, when
    both are given. A context not in `fixtures` is its test's own, as before.

    A child process a test starts records what it runs under `<context>|child` (`child_coverage`),
    and the code it runs as it imports modules under `<context>|child-import`: code every process
    importing them runs, as the test run did at collection. Like the test run's own import-time
    lines, the headers of its functions (decorators, a signature's default values) are no function's
    code, and what the test run also ran outside any test is kept there, once. The rest -- a module
    only the child imports -- is the context's, as code a test imports while it runs is. Of what it
    runs after, headers are left out too (a script's body defines functions as it runs), but for the
    lambdas in them, which run as they are called (issue #1223).

    `compiled` ({context: {file: lines}}, from `source_compile`): the bodies of the functions a
    context compiled from their source (`torch.jit.script`), which run compiled, no Python line of
    them under the tracer. They count as lines the context ran (issue #1234).

    `untested`, when given, gets the repository files the report has with no line run, in any context,
    the test run's or a child's (coverage.py reports a file of its `source` no test ran, #1240), and
    none a test compiled from source. Only from Auryn's reader reading every context: `coverage json`,
    or a `[report] contexts` setting, may leave out a context that ran the file. `ran`, when given,
    gets the repository files with a line run in the report, before any is left out as a function's
    header: what takes a file off the untested ones (`ingest_coverage`'s `ran_files`). `in_children`, when
    given, gets the lines any child process ran, by file."""
    root = os.path.realpath(repo_root) + os.sep

    def files(report, seen: set[str] | None = None, hit: set[str] | None = None):
        """(repo-relative path, [(lines, contexts that ran them)]) for each file of the report."""
        with open(report) as fh:
            data = json.load(fh)
        if not data.get("auryn_contexts") or data.get("filtered"):
            seen = None  # (`coverage json`, or contexts filtered: a file with none may have run)
        if data.get("auryn_contexts"):
            names = data["contexts"]
            items = ((f, [(lines, [names[c] for c in ctxs]) for lines, ctxs in groups]) for f, groups in data["files"])
        else:
            items = ((f, [((int(line),), ctxs) for line, ctxs in (fdata.get("contexts") or {}).items()])
                     for f, fdata in data.get("files", {}).items())
        for fname, groups in items:
            real = os.path.realpath(fname if os.path.isabs(fname) else os.path.join(repo_root, fname))
            # repository-relative, with `/` as the graph's paths are (Windows reports `\`)
            rel = real[len(root):] if real.startswith(root) else fname
            if seen is not None and real.startswith(root) and not groups:
                seen.add(rel.replace(os.sep, "/"))
            if hit is not None and real.startswith(root) and groups:
                hit.add(rel.replace(os.sep, "/"))
            yield rel.replace(os.sep, "/"), groups

    out: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    outside: dict[str, set[int]] = defaultdict(set)
    test_of: dict[str, str] = {}
    fixtures = fixtures or {}
    shared: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))  # fixture context's lines
    child_imports: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    child_runs: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    def compiled_groups():
        for ctx, by_file in (compiled or {}).items():
            for fname, lines in by_file.items():
                real = os.path.realpath(fname if os.path.isabs(fname) else os.path.join(repo_root, fname))
                if real.startswith(root):  # a dependency's (torch's own): not the repository's
                    yield real[len(root):].replace(os.sep, "/"), [(lines, [ctx])]
    for rel, groups in itertools.chain(files(path, untested, ran), compiled_groups()):
        for lines, ctxs in groups:
            for ctx in ctxs:
                if in_children is not None and ctx.endswith((_CHILD_IMPORT, _CHILD_RUN)):
                    in_children.setdefault(rel, set()).update(lines)
                if ctx.endswith(_CHILD_IMPORT):
                    child_imports[ctx[:-len(_CHILD_IMPORT)]][rel].update(lines)
                    continue
                if ctx.endswith(_CHILD_RUN):
                    child_runs[ctx[:-len(_CHILD_RUN)]][rel].update(lines)
                    continue
                if ctx in fixtures:
                    shared[ctx][rel].update(lines)
                    continue
                test = test_of.get(ctx)
                if test is None:
                    test = test_of[ctx] = ctx.rsplit("|", 1)[0]
                (out[test][rel] if test else outside[rel]).update(lines)
    if untested is not None:  # a file a test compiled a function of ran
        untested.difference_update(rel for rel, _ in compiled_groups())
    headers: dict[tuple[str, bool], set[int]] = {}

    def header_lines(rel: str, keep_lambdas: bool = False) -> set[int]:
        """`_python_header_lines`; `keep_lambdas`: not the lines a lambda of a header spans (a
        default `callback=lambda: ...` runs its body when called)."""
        key = (rel, keep_lambdas)
        if key not in headers:
            headers[key] = (_python_header_lines(_read(repo_root, rel), keep_lambdas)
                            if rel.endswith(".py") else set())
        return headers[key]
    for rel in in_children or ():
        in_children[rel] -= header_lines(rel, keep_lambdas=True)
    owners: dict[tuple[str, int], set[str] | None] = {}  # None: every test's
    if imports:
        first_imports = first_imports or {}
        for rel, groups in files(imports):
            by_line: dict[int, list[str]] = defaultdict(list)
            for lines, ctxs in groups:
                for line in lines:
                    by_line[line].extend(ctxs)
            for line, ctxs in by_line.items():
                mods: set[str] | None = set()
                for ctx in ctxs:
                    mod, _, phase = ctx.rpartition("|")
                    if phase != "import" or (rel != mod and rel in first_imports.get(mod, ())):
                        mods = None
                        break
                    mods.add(mod)
                owners[(rel, line)] = mods
    # A child's lines (`child_runs`, `child_imports`): no function's header, but for the lambdas in
    # one, which run as they are called. Of its import-time lines, not those the test run also ran
    # outside any test either, as code every test runs: kept there, once. Those only a test module's
    # own import ran (its tests' alone) stay: the child ran them too.
    for importing, child in ((False, child_runs), (True, child_imports)):
        for ctx, by_file in child.items():
            test = ctx.rsplit("|", 1)[0]
            for rel, lines in by_file.items():
                if importing:
                    mine = lines - header_lines(rel) - {
                        ln for ln in outside.get(rel, ()) if owners.get((rel, ln)) is None}
                else:
                    mine = lines - header_lines(rel, keep_lambdas=True)
                if not mine:
                    continue
                if ctx in fixtures:
                    shared[ctx][rel].update(mine)
                else:
                    (out[test][rel] if test else outside[rel]).update(mine)
    if shared:
        # each line, by the fixture instances that ran it: it is the tests' that used one of them
        ran_by: dict[tuple[str, int], set[str]] = defaultdict(set)
        for ctx, by_file in shared.items():
            for rel, lines in by_file.items():
                for ln in lines:
                    ran_by[(rel, ln)].add(ctx)
        groups: dict[frozenset[str], list[tuple[str, int]]] = defaultdict(list)
        for key, ctxs in ran_by.items():
            groups[frozenset(ctxs)].append(key)
        suite = set(listed) if listed is not None and everywhere is not None else None
        for ctxs, keys in groups.items():
            tests = set().union(*(fixtures[c][1] for c in ctxs))
            if suite and tests >= suite:  # every test of the suite used it: code every test runs
                for test in tests:  # still tests that ran, if this was all they ran of the repository
                    out.setdefault(test, defaultdict(set))
                for rel, ln in keys:
                    everywhere.setdefault(rel, set()).add(ln)
                    if promoted is not None:  # which of `everywhere` came from fixtures every test used
                        promoted.setdefault(rel, set()).add(ln)
                continue
            for test in tests:
                for rel, ln in keys:
                    out[test][rel].add(ln)
    # A function's header (decorators, a signature over several lines and its default values) runs
    # where the function is defined: at import, its module's code, not the function's. Credited to
    # the function, every function with a multi-line signature would look like code every test runs.
    for rel in [r for r in outside if r.endswith(".py")]:
        outside[rel] -= header_lines(rel)
    by_module: dict[str, list[str]] = defaultdict(list)  # the tests of each test module
    for test in out:
        by_module[test.split("::", 1)[0]].append(test)
    for rel, lines in outside.items():
        common = {ln for ln in lines if owners.get((rel, ln)) is None}
        if everywhere is not None:
            everywhere.setdefault(rel, set()).update(common)
        if promoted and rel in promoted:  # import-time code too: every test's whatever the fixture
            promoted[rel] -= common
            if not promoted[rel]:
                del promoted[rel]
        mine: dict[str, set[int]] = defaultdict(set)  # test module -> the lines only its import ran
        for ln in lines - common:
            for module in owners[(rel, ln)]:
                mine[module].add(ln)
        for module, tests in by_module.items():
            add = mine.get(module, set()) | (common if everywhere is None else set())
            if add:
                for test in tests:
                    out[test][rel] |= add
    return out


_GO_BLOCK = re.compile(r"^(.+?):(\d+)\.\d+,(\d+)\.\d+ \d+ (\d+)$")


def _go_module(repo_root: str) -> str:
    gomod = os.path.join(repo_root, "go.mod")
    if os.path.exists(gomod):
        with open(gomod) as fh:
            m = re.search(r"^module\s+(\S+)", fh.read(), re.M)
        return m.group(1) if m else ""
    return ""


_MAPPED_ROOT = re.compile(r"^[/\\]_\d*[/\\]")  # `/_/src/A.cs`, `/_1/...`: PathMap's deterministic roots


class _RepoPaths:
    """Coverage tools name files absolutely, relative to where they ran, or (Go) by import path:
    each name becomes the repo-relative path the graph uses, or None for a file outside the repo
    (a dependency, the standard library)."""

    def __init__(self, repo_root: str):
        self.root = os.path.realpath(repo_root)
        self.module = _go_module(repo_root)
        self._cache: dict[tuple[str, tuple[str, ...]], str | None] = {}

    def rel(self, name: str, bases: tuple[str, ...] = ()) -> str | None:
        key = (name, bases)
        if key not in self._cache:
            self._cache[key] = self._rel(name, bases)
        return self._cache[key]

    def _rel(self, name: str, bases: tuple[str, ...]) -> str | None:
        if self.module and name.startswith(self.module + "/"):
            return name[len(self.module) + 1:]
        mapped = _MAPPED_ROOT.match(name)
        if mapped:  # a deterministic build's path (.NET's `/_/`): the rest is from the checkout's root
            real = os.path.realpath(os.path.join(self.root, name[mapped.end():]))
            if real.startswith(self.root + os.sep) and os.path.exists(real):
                return os.path.relpath(real, self.root).replace(os.sep, "/")
        if os.path.isabs(name):
            cands = [name]
        else:  # relative: to one of the report's own source roots, else to the repo
            bases = tuple(os.path.join(self.root, b[m.end():]) if (m := _MAPPED_ROOT.match(b)) else b for b in bases)
            cands = [os.path.join(b if os.path.isabs(b) else os.path.join(self.root, b), name) for b in bases]
            cands.append(os.path.join(self.root, name))
        for c in cands:
            real = os.path.realpath(c)
            if real.startswith(self.root + os.sep) and (os.path.exists(real) or c is cands[-1]):
                return os.path.relpath(real, self.root).replace(os.sep, "/")
        return None


def _sniff(text: str) -> str:
    head = text.lstrip()[:4096]
    if head.startswith("mode:"):
        return "go"
    if head.lstrip("\ufeff").startswith("<") and "<results" in head and "<coverage" not in head:
        return "msxml"  # Microsoft's XML coverage format: `dotnet-coverage merge -f xml`
    if head.startswith("<?xml") or "<coverage" in head:
        return "cobertura"
    if re.search(r"^(TN|SF):", head, re.M):
        return "lcov"
    if head.startswith("{") and ('"statementMap"' in head or head.rstrip() == "{}"):
        return "istanbul"
    raise ValueError("unrecognized coverage file (expected LCOV, Cobertura XML, Microsoft's XML coverage, "
                     "istanbul JSON or a Go coverprofile)")


def istanbul_lines(data: dict, paths: _RepoPaths, files: dict[str, bool] | None = None) -> dict[str, set[int]]:
    """An istanbul coverage map (`coverage-final.json`, what Jest and Vitest record) as {repo-relative
    path: executed lines}: each statement that ran, by its first line (as istanbul's own LCOV
    report counts it; a statement's last line can be deep inside a function it defines). The lines
    of a function that never ran are not: V8's coverage (Vitest's default) counts the line that
    declares it as run when the module loads, which would credit every function of an imported
    module to the test. Coverage recorded on transformed code (`inputSourceMap` set) is moved back
    to its source files first. `files`, when given, gets the report's files (see `read_coverage_file`)."""
    out: dict[str, set[int]] = defaultdict(set)
    for name, fc in data.items():
        parts = _remapped(fc, name) if (fc or {}).get("inputSourceMap") is not None else [fc]
        for fc in parts:
            rel = paths.rel((fc or {}).get("path") or name)
            if not rel:
                continue
            smap, fmap = fc.get("statementMap") or {}, fc.get("fnMap") or {}
            if files is not None and (smap or fmap):  # raw: a count V8 gives a declaring line too
                files[rel] = files.get(rel, False) or any(
                    n for k in ("s", "f") for n in (fc.get(k) or {}).values())
            never = [_span(fn.get("loc") or {}, fn.get("decl")) for k, n in (fc.get("f") or {}).items()
                     if not n and (fn := fmap.get(k)) and fn.get("loc")]
            for k, n in (fc.get("f") or {}).items():  # a function entered (an empty one has no statement)
                if n and (fn := fmap.get(k)) and (fn.get("loc") or fn.get("decl")):
                    out[rel].add(_span(fn.get("loc") or fn.get("decl"), fn.get("decl"))[0][0])
            for k, n in (fc.get("s") or {}).items():
                loc = smap.get(k)
                if not n or not loc:
                    continue
                st = _span(loc)
                line = st[0][0]
                # a statement inside a function that never ran; or V8's whole-line statement on a line
                # such a function spans (it marks the line declaring one as run): not this test's
                if any(f[0] <= st[0] and st[1] <= f[1] for f in never) or (
                        st[0][1] == 0 and st[0][0] == st[1][0]
                        and any(f[0][0] <= line < f[1][0] for f in never)):
                    continue
                out[rel].add(line)
    return {k: v for k, v in out.items() if v}


def _remapped(fc: dict, name: str) -> list[dict]:
    """A file's coverage recorded on transformed code (its `inputSourceMap` set: Jest instruments a
    transformer's output, such as SWC's, and keeps the transform's map) as the coverage of each
    source the map names, every location moved there, as istanbul-lib-source-maps reports it.
    Lines of the generated code are not the file's: SWC drops types and comments, so they would
    credit the wrong functions. A location that doesn't map, or whose ends map to two sources or
    backwards, is left out; an unreadable map claims nothing."""
    from auryn.core.sourcemap import SourceMap
    try:
        sm = SourceMap(fc["inputSourceMap"])
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return []
    path = fc.get("path") or name

    def move(loc: dict | None) -> tuple[int, dict] | None:
        start, end = (loc or {}).get("start") or {}, (loc or {}).get("end") or {}
        if start.get("line") is None:
            return None
        a = sm.original(int(start["line"]), float(start.get("column") or 0))
        e_line = int(end.get("line") or start["line"])
        e_col = end.get("column")
        b = sm.original(e_line, max(float(e_col) - 1, 0) if e_col is not None else float("inf"))
        if a is None or b is None or a[0] != b[0] or (b[1], b[2]) < (a[1], a[2]):
            return None
        return a[0], {"start": {"line": a[1], "column": a[2]}, "end": {"line": b[1], "column": b[2] + 1}}

    by_src: dict[int, dict] = {}

    def of(src: int) -> dict:
        return by_src.setdefault(src, {"statementMap": {}, "s": {}, "fnMap": {}, "f": {}})

    for k, loc in (fc.get("statementMap") or {}).items():
        if (m := move(loc)) is not None:
            of(m[0])["statementMap"][k], of(m[0])["s"][k] = m[1], (fc.get("s") or {}).get(k, 0)
    # generated functions that map to one source function (a helper inlined twice): one function,
    # entered if either copy was, so an unentered copy can't hide the lines of one that ran
    seen: dict[tuple, str] = {}
    for k, fn in (fc.get("fnMap") or {}).items():
        loc, decl = move(fn.get("loc")), move(fn.get("decl"))
        if loc is not None and decl is not None and loc[0] != decl[0]:
            continue
        if (m := loc or decl) is None:
            continue
        loc, decl = (loc or decl)[1], (decl or loc)[1]
        n = (fc.get("f") or {}).get(k, 0) or 0
        key = (m[0], json.dumps(loc, sort_keys=True), json.dumps(decl, sort_keys=True))
        if key in seen:
            of(m[0])["f"][seen[key]] += n
            continue
        seen[key] = k
        of(m[0])["fnMap"][k] = {**fn, "loc": loc, "decl": decl}
        of(m[0])["f"][k] = n
    out = []
    for src, cov in by_src.items():
        name_ = sm.sources[src]
        if name_.startswith("file://"):  # a local file URL: its path
            from urllib.parse import unquote, urlparse
            name_ = unquote(urlparse(name_).path)
        if not name_:  # no name: the generated file itself
            where = path
        elif "://" in name_:  # a bundler's own name (webpack://...): not a path of the repository
            if len(sm.sources) > 1:
                continue
            where = path
        elif posixpath.isabs(name_) or os.path.isabs(name_):
            where = name_
        else:  # beside the generated file (relative stays relative: the repository's paths resolve it)
            where = os.path.normpath(os.path.join(os.path.dirname(path), name_))
        out.append({**fc, **cov, "path": where})
    return out


def _span(loc: dict, decl: dict | None = None) -> tuple[tuple[int, float], tuple[int, float]]:
    """An istanbul location as ((line, column), (line, column)); a missing column spans the line."""
    start = min(((d or {}).get("start") or {} for d in (loc, decl) if (d or {}).get("start")),
                key=lambda p: (int(p.get("line", 0)), p.get("column") if p.get("column") is not None else 0))
    end = loc.get("end") or start
    col = lambda p, dflt: float(p["column"]) if p.get("column") is not None else dflt  # noqa: E731
    return (int(start["line"]), col(start, 0.0)), (int(end["line"]), col(end, float("inf")))


def read_coverage_file(path: str, paths: _RepoPaths, files: dict[str, bool] | None = None) -> dict[str, set[int]]:
    """One test's coverage file -- LCOV (`DA:` lines), Cobertura XML (`<line hits>`), Microsoft's XML
    coverage (`<range covered>`), istanbul JSON or a Go coverprofile, told apart by content -- as {repo-relative path: executed lines}. Files
    outside the repository are dropped; a Go block counts every line it spans.

    `files`, when given, gets every repository file the report measured -- one it has a line record
    of, hit or not -- each True when a line of it ran: a file the report has with every count 0 was
    instrumented, and no line of it ran (`test_collect.Collected.untested_files`)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        head = fh.read(4096)
        while head and not head.strip():  # leading blank space: the format shows after it
            more = fh.read(4096)
            if not more:
                break
            head = more
        kind = _sniff(head + fh.read(4096))
        if kind == "cobertura":  # streamed: one .NET report runs to tens of MB
            return _cobertura_lines(path, paths, files)
        if kind == "msxml":
            return _msxml_lines(path, paths, files)
        fh.seek(0)
        text = fh.read()
    out: dict[str, set[int]] = defaultdict(set)
    if kind == "istanbul":
        return istanbul_lines(json.loads(text), paths, files)
    if kind == "go":
        for line in text.splitlines()[1:]:
            m = _GO_BLOCK.match(line)
            if m and (m.group(4) != "0" or files is not None):
                rel = paths.rel(m.group(1))
                if rel and files is not None:
                    files[rel] = files.get(rel, False) or m.group(4) != "0"
                if rel and m.group(4) != "0":
                    out[rel].update(range(int(m.group(2)), int(m.group(3)) + 1))
    elif kind == "lcov":
        for _tn, rel, lines in _lcov_records(text.splitlines(), paths, files):
            out[rel] |= lines
    return {k: v for k, v in out.items() if v}


# v8-to-istanbul's stand-in function for a file the run never loaded (c8 --all, Vitest's
# coverage.all): the record's lines are not executions -- the lines a `c8 ignore` comment covers
# come out as hit, in every test's report
_LCOV_UNLOADED = "(empty-report)"
# the sources V8's coverage measures (c8, Vitest's default), whose reports count the line declaring a
# function as run when its module loads; elsewhere (Python's nested `def`) that line runs in its
# enclosing function, which is left to own it
_V8_SOURCE = re.compile(r"\.(?:[cm]?[jt]sx?|vue|svelte)$")


def _lcov_records(lines, paths: _RepoPaths, files: dict[str, bool] | None = None):
    """(test name, repo-relative path, executed lines) for each record of an LCOV file with any line
    executed. A file outside the repository is dropped, and so is a file the run never loaded
    (`_LCOV_UNLOADED`). In a JavaScript/TypeScript file (`_V8_SOURCE`), the line a function that never
    ran starts on is not executed either, unless a function that ran starts there too: V8's coverage
    (c8, Vitest) counts the line declaring a function as run when its module loads, which would
    credit every function of an imported module to the test (as istanbul_lines leaves out).
    `files` (read_coverage_file's) gets each file a record measured (a DA line with a count), and
    whether a line of it ran: one the run never loaded ran none."""
    tn, rel, hit, unloaded, counted = "", None, set(), False, False
    starts: dict[str, list[int]] = {}  # function name -> the lines its functions start on, in order
    ran: dict[int, bool] = {}    # a line functions start on -> whether any of them ran

    def record():
        if not rel:
            return None
        lines_hit = {ln for ln in hit if ran.get(ln, True)} if not unloaded else set()
        if files is not None and counted:  # (any count, a declaring line's too: only an unloaded file ran none)
            files[rel] = files.get(rel, False) or (bool(hit) and not unloaded)
        return (tn, rel, lines_hit) if lines_hit else None

    for line in lines:
        line = line.rstrip("\n")
        if line.startswith("TN:"):
            tn = line[3:].strip()
        elif line.startswith("SF:"):
            rel, hit, unloaded, counted = paths.rel(line[3:].strip()), set(), False, False
            starts, ran = {}, {}
        elif line.startswith("FN:"):
            # FN:<start>,<name>, or LCOV 2's FN:<start>,<end>,<name>
            start, _, rest = line[3:].partition(",")
            end, _, after = rest.partition(",")
            name = after if after and end.strip().isdigit() else rest  # (a name may hold commas)
            if start.strip().isdigit() and rel and _V8_SOURCE.search(rel):
                starts.setdefault(name.strip(), []).append(int(start))
        elif line.startswith("FNDA:"):
            count, _, name = line[5:].partition(",")
            name, count = name.strip(), count.strip()
            if name == _LCOV_UNLOADED and count in ("0", "-"):
                unloaded = True
            if starts.get(name):  # (two functions of one name: their FNDA lines come in FN's order)
                ln = starts[name].pop(0)
                ran[ln] = ran.get(ln, False) or count not in ("0", "-", "")
        elif line.startswith("DA:") and rel:
            parts = line[3:].split(",")
            counted = counted or (len(parts) >= 2 and parts[1].strip() != "-")
            if len(parts) >= 2 and parts[1].strip() not in ("0", "-"):
                try:
                    hit.add(int(parts[0]))
                except ValueError:  # a malformed DA line: skip it, the record's other lines still count
                    pass
        elif line.startswith("end_of_record"):
            if (got := record()) is not None:
                yield got
            tn, rel, hit, unloaded, counted = "", None, set(), False, False  # each record names its own test
            starts, ran = {}, {}
    if (got := record()) is not None:  # a last record without its end_of_record
        yield got


def _cobertura_lines(path: str, paths: _RepoPaths, files: dict[str, bool] | None = None) -> dict[str, set[int]]:
    """A Cobertura report's executed lines by repo-relative path, read as a stream: each `<class>` is
    dropped once read, so a report of any size takes little memory."""
    import xml.etree.ElementTree as ET

    out: dict[str, set[int]] = defaultdict(set)
    bases: list[str] = []
    for _, el in ET.iterparse(path, events=("end",)):
        if el.tag == "source":
            if (el.text or "").strip():
                bases.append(el.text.strip())
        elif el.tag == "class":
            rel = paths.rel(el.get("filename") or "", tuple(bases))
            if rel:
                for ln in el.iter("line"):
                    try:
                        if files is not None:
                            files[rel] = files.get(rel, False) or int(ln.get("hits") or 0) > 0
                        if int(ln.get("hits") or 0) > 0:
                            out[rel].add(int(ln.get("number")))
                    except ValueError:  # a malformed <line>: skip it, the class's other lines still count
                        pass
            el.clear()
        elif el.tag == "package":
            el.clear()
    return {k: v for k, v in out.items() if v}


_MSXML_TAG = re.compile(r"<(range|source_file|module)\b([^>]*)>")
_XML_ATTR = re.compile(r'(\w+)="([^"]*)"')


def _msxml_lines(path: str, paths: _RepoPaths, files: dict[str, bool] | None = None) -> dict[str, set[int]]:
    """Executed lines in Microsoft's XML coverage format (`dotnet-coverage merge -f xml`, what
    Visual Studio exports), by repo-relative path. Each `<module>` holds its functions' `<range>`s
    (`source_id`, `start_line`..`end_line`, `covered` yes / partial / no) and then its
    `<source_file id path>` table. Only those three elements matter, so they are scanned for rather
    than parsed as a tree: a .NET report runs to tens of MB, and a tree takes several times longer."""
    import html

    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        text = fh.read()
    out: dict[str, set[int]] = defaultdict(set)
    hit: dict[str, set[int]] = defaultdict(set)  # this module's source id -> executed lines
    seen: set[str] = set()  # this module's source ids with a range, run or not
    for m in _MSXML_TAG.finditer(text):
        tag, attrs = m.group(1), m.group(2)
        if tag == "range":
            if 'covered="no"' in attrs:
                if files is not None:
                    seen.add(dict(_XML_ATTR.findall(attrs)).get("source_id", ""))
                continue
            a = dict(_XML_ATTR.findall(attrs))
            if a.get("covered") not in ("yes", "partial"):
                continue
            seen.add(a.get("source_id", ""))
            try:
                lo, hi = int(a["start_line"]), int(a["end_line"])
            except (KeyError, ValueError):  # a malformed range: the function's others still count
                continue
            if 0 < lo <= hi < lo + 100_000:  # one statement's lines; never a span no source has
                hit[a.get("source_id", "")].update(range(lo, hi + 1))
        elif tag == "source_file":
            a = dict(_XML_ATTR.findall(attrs))
            lines = hit.pop(a.get("id", ""), None)
            if files is not None and a.get("id", "") in seen and (rel := paths.rel(html.unescape(a.get("path", "")))):
                files[rel] = files.get(rel, False) or bool(lines)
            rel = paths.rel(html.unescape(a.get("path", ""))) if lines else None
            if rel:
                out[rel] |= lines
        else:  # a new module: its source ids start over
            hit.clear()
            seen.clear()
    return {k: v for k, v in out.items() if v}


def read_lcov_tests(path: str, repo_root: str) -> dict[str, dict[str, set[int]]]:
    """Per-test coverage in one standard LCOV file: each record's `TN:` names the test it is from
    (`lcov --test-name`, `genhtml`'s per-test view). Records without a test name are refused: they
    say nothing about which test ran what."""
    paths = _RepoPaths(repo_root)
    out: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    unnamed = 0

    def named(fh):
        """The file's lines, streamed, counting the records without a test name and registering
        every test named: one whose records ran nothing in the repository still ran (it replaces
        the coverage a re-import had of it)."""
        nonlocal unnamed
        tn = ""
        for line in fh:
            if line.startswith("TN:"):
                tn = line[3:].strip()
            elif line.startswith("SF:"):
                unnamed += not tn
                if tn:
                    out[tn]  # noqa: B018 -- registered, though nothing of it may count
            elif line.startswith("end_of_record"):
                tn = ""
            yield line

    with open(path, encoding="utf-8", errors="replace") as fh:
        for name, rel, hit in _lcov_records(named(fh), paths):
            if name:
                out[name][rel] |= hit
    if unnamed:  # even beside named ones: what an unnamed record ran would be missing from some test
        raise ValueError(f"{path}: {unnamed} LCOV records carry no test name (TN:); use a manifest instead")
    return {t: dict(v) for t, v in out.items()}


def read_coverage_manifest(manifest: str, repo_root: str) -> dict[str, dict[str, set[int]]]:
    """Per-test coverage from standard coverage files: `manifest` is JSON {test id: coverage file,
    or a list of them}, one test's run per file (each test run alone, or its counters reset between
    tests). Files are LCOV, Cobertura XML or Go coverprofiles, in any mix; relative file names are
    taken from the manifest's own folder. Test ids are the ones the runner knows its tests by."""
    base = os.path.dirname(os.path.abspath(manifest))
    paths = _RepoPaths(repo_root)
    out: dict[str, dict[str, set[int]]] = {}
    with open(manifest) as fh:
        listed = json.load(fh)
    for runner_id, files in listed.items():
        acc: dict[str, set[int]] = defaultdict(set)
        for f in [files] if isinstance(files, str) else files:
            for rel, lines in read_coverage_file(os.path.join(base, f), paths).items():
                acc[rel] |= lines
        out[runner_id] = dict(acc)
    return out


def read_go_profiles(manifest: str, repo_root: str) -> dict[str, dict[str, set[int]]]:
    """Per-test Go coverage: `manifest` is JSON {runner_id: coverprofile path}, one profile per test
    (each test run alone with -coverprofile and -coverpkg=<module>/...). Kept for its callers; the
    same as `read_coverage_manifest`, which reads any standard format."""
    return read_coverage_manifest(manifest, repo_root)


# -- the runner's own test list ---------------------------------------------------------------
# Asking the runner which tests exist replaces guessing from names: it knows parametrized and
# inherited tests, skips nothing it would run, and names each test the way it accepts it back.
_PYTEST_SUMMARY = re.compile(r"^(\d+ tests? collected|no tests (ran|collected))", re.M)
_GO_PKG_LINE = re.compile(r"^(ok|\?|FAIL)\s+(\S+)(\s|$)")
_CARGO_RUNNING = re.compile(r"^\s*Running (?:unittests )?(\S+\.rs)(?: \((\S+)\))?")
_CARGO_TEST = re.compile(r"^(\S+): test$")


def _list_format(text: str) -> str:
    if _CARGO_RUNNING.search(text) or re.search(r"^\S+: test$", text, re.M):
        return "cargo"
    if re.search(_GO_PKG_LINE.pattern, text, re.M):
        return "go"
    if _PYTEST_SUMMARY.search(text):
        return "pytest"
    return "ids"


def read_test_list(text: str, repo_root: str, fmt: str = "auto") -> list[str]:
    """The tests a runner says exist, as runner ids. `text` is the runner's own listing:

      * `pytest --collect-only -q` (`path::Class::test_x[param]` lines);
      * `go test -list . ./...` (test names, then the `ok <import path>` line of their package):
        `dir::TestX`;
      * `cargo test -- --list 2>&1` (`Running <crate root>` lines, then `mod::path::name: test`):
        `file.rs::inline_mods::name`, the module path followed to the file that defines it;
      * `ids`: one runner id per line, for any other runner (blank lines and `#` comments skipped);
        an absolute path in the repository (`jest --listTests`) becomes repository-relative.

    `fmt` "auto" tells them apart by content."""
    fmt = _list_format(text) if fmt == "auto" else fmt
    lines = text.splitlines()
    if fmt == "pytest":
        return [ln.strip() for ln in lines if "::" in ln and not ln.startswith((" ", "\t", "="))]
    if fmt == "go":
        module, out, names = _go_module(repo_root), [], []
        for ln in lines:
            m = _GO_PKG_LINE.match(ln)
            if m:
                pkg = m.group(2)
                rel = pkg[len(module) + 1:] if module and pkg.startswith(module + "/") else (
                    "." if pkg == module else pkg)
                out += [f"{rel}::{n}" for n in names]
                names = []
            elif re.fullmatch(r"(Test|Example|Fuzz)\w*", ln.strip()):
                names.append(ln.strip())
        return out
    if fmt == "cargo":
        return _cargo_ids(lines, repo_root)
    ids = [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    # a file-level runner's absolute paths (`jest --listTests`): repository-relative, as its ids are
    root = os.path.realpath(repo_root)
    return [os.path.relpath(os.path.realpath(i), root).replace(os.sep, "/")
            if os.path.isabs(i) and os.path.realpath(i).startswith(root + os.sep) else i for i in ids]


def _crate_dirs(repo_root: str) -> dict[str, list[str]]:
    """Crate name (as rustc spells it, `-` -> `_`) -> repo-relative package folders."""
    out: dict[str, list[str]] = defaultdict(list)
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in ("target", ".git", "node_modules")]
        if "Cargo.toml" in filenames:
            with open(os.path.join(dirpath, "Cargo.toml"), errors="replace") as fh:
                m = re.search(r'^\[package\][^\[]*?^name\s*=\s*"([^"]+)"', fh.read(), re.M | re.S)
            if m:
                rel = os.path.relpath(dirpath, repo_root).replace(os.sep, "/")
                out[m.group(1).replace("-", "_")].append("" if rel == "." else rel)
    return out


def _cargo_ids(lines: list[str], repo_root: str) -> list[str]:
    crates: dict[str, list[str]] | None = None
    roots: list[str] = []
    out: list[str] = []
    for ln in lines:
        m = _CARGO_RUNNING.match(ln)
        if m:
            crate_root, binary = m.group(1), m.group(2) or ""
            dirs: list[str] = []
            b = re.match(r"(?:.*/)?([A-Za-z0-9_]+)-[0-9a-f]+$", binary)
            if b:
                if crates is None:
                    crates = _crate_dirs(repo_root)
                dirs = crates.get(b.group(1), [])
            if not dirs:  # no crate name: every package with that root file
                dirs = sorted({os.path.relpath(os.path.dirname(os.path.dirname(os.path.join(dp, f))),
                                               repo_root).replace(os.sep, "/")
                               for dp, _, fs in os.walk(repo_root) if "/target" not in dp
                               for f in fs if os.path.join(dp, f).endswith("/" + crate_root)} or {"."})
            roots = [os.path.normpath(os.path.join(d, crate_root)).replace(os.sep, "/") for d in dirs]
            continue
        t = _CARGO_TEST.match(ln.strip())
        if t and " - " not in t.group(1) and roots:  # `file - item (line n)` is a doc test
            *mods, name = t.group(1).split("::")
            for root in roots:
                rid = _rust_file_id(repo_root, root, mods, name)
                if rid:
                    out.append(rid)
                    break
            else:
                out.append("::".join([roots[0], *mods, name]))
    return out


def _rust_file_id(repo_root: str, root: str, mods: list[str], name: str) -> str | None:
    """`root::m1::m2::name` with the modules that live in their own file followed there: the id
    `file.rs::inline_mods::name` the graph's tests are known by. A crate root and `mod.rs` keep
    their child modules beside them; any other file `x.rs` keeps them in `x/`."""
    def text(rel):
        try:
            with open(os.path.join(repo_root, rel), errors="replace") as fh:
                return fh.read()
        except OSError:
            return None
    cur = root
    if text(cur) is None:
        return None
    child_dir = os.path.dirname(cur)
    inline: list[str] = []
    for m in mods:
        body = text(cur) or ""
        if inline or re.search(rf"^\s*(pub(\([^)]*\))?\s+)?mod\s+{re.escape(m)}\s*\{{", body, re.M):
            inline.append(m)
            continue
        for cand in (os.path.join(child_dir, m + ".rs"), os.path.join(child_dir, m, "mod.rs")):
            cand = os.path.normpath(cand).replace(os.sep, "/")
            if text(cand) is not None:
                cur = cand
                child_dir = os.path.dirname(cand) if cand.endswith("/mod.rs") else os.path.join(child_dir, m)
                break
        else:
            return None
    return "::".join([cur, *inline, name])


class TestList:
    """The runner's tests, matched to graph nodes: which tests a node is, and which tests run in a
    file (by the file the runner names them under, or the file their node is in)."""

    def __init__(self, ids: Iterable[str], resolver: "_TestResolver", spans: dict[str, list[Span]]):
        ids = list(ids)
        self.ids = sorted({_PARAMS.sub("", r) for r in ids})
        self.id_set = set(self.ids)
        self.cases: dict[str, set[str]] = defaultdict(set)  # a pytest test -> the ids of its listed cases
        for r in ids:
            if _case_of(r) is not None:
                self.cases[_PARAMS.sub("", r)].add(r)
        for r in ids:  # a test the list names whole too: its cases aren't the list's to narrow
            self.cases.pop(r, None)
        self.by_node: dict[str, set[str]] = defaultdict(set)
        self.by_file: dict[str, set[str]] = defaultdict(set)
        self.unresolved: list[str] = []
        self.suffixes: set[str] = set()  # the languages the list speaks for, by file suffix
        self.resolver_modules = resolver.modules
        # a Go id names its package's folder, not a file
        self.go_dirs = {os.path.dirname(p) or "." for p in spans if p.endswith(".go")}
        path_of = {s.id: s.path for ss in spans.values() for s in ss}
        classes: dict[str, set[str]] = defaultdict(set)  # C# class node -> its runner ids
        for rid in self.ids:
            where = rid.split("::", 1)[0]
            self.by_file[where].add(rid)
            node = resolver.resolve(rid)
            if node is None:
                self.unresolved.append(rid)
                continue
            self.by_node[node].add(rid)
            if resolver.modules.get(where) == node:
                self.suffixes.add(os.path.splitext(where)[1])
            elif node in path_of:
                self.by_file[path_of[node]].add(rid)
                self.suffixes.add(os.path.splitext(path_of[node])[1])
            elif where.endswith(_CLASS_LEVEL):  # a C# test is its class: no span, nor module
                self.suffixes.add(os.path.splitext(where)[1])
                classes[node].add(rid)
        # a partial class is in each file declaring a part of it, not only the one naming its id
        graph = getattr(resolver, "graph", None)
        for cid, path in _rows(graph, "UNWIND $ids AS id MATCH (c:Entity {id: id})-[:DEFINED_IN]->(f:File) "
                                      "RETURN c.id, coalesce(f.path, f.file_path)", list(classes)) if classes and graph else ():
            if path:
                self.by_file[path] |= classes[cid]

    def covers(self, path: str) -> bool:
        """Whether the list speaks for this file's language: a repository with several runners may
        list the tests of only some; the others are still recognised by their names."""
        suffix = os.path.splitext(path)[1] or (".go" if path in self.go_dirs else "")
        return _lang(suffix) in {_lang(x) for x in self.suffixes}

    def in_files(self, files: Iterable[str]) -> list[str]:
        return sorted({rid for f in files for rid in self.by_file.get(f, ())})


_JS_FAMILY = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}


def _lang(suffix: str) -> str:
    """One language per suffix family: a Jest list of `.test.ts` files speaks for `.tsx` too."""
    return ".js" if suffix in _JS_FAMILY else suffix


# -- selection ---------------------------------------------------------------------------------
@dataclass
class Selection:
    tests: dict[str, list[str]] = field(default_factory=dict)  # runner id -> why it was selected
    run_all: list[str] = field(default_factory=list)  # changed paths that force a full run
    uncovered: list[str] = field(default_factory=list)  # changed functions no test runs
    changed: list[str] = field(default_factory=list)  # changed function/method ids
    unlisted_tests: list[str] = field(default_factory=list)  # runner-listed tests with no graph function
    removed_tests: dict[str, list[str]] = field(default_factory=dict)  # runner id -> functions it ran
    not_listed: list[str] = field(default_factory=list)  # selected ids the runner's list does not have
    stale_files: list[str] = field(default_factory=list)  # changed files the graph has an unknown version of
    # a test some parameter cases of which are selected (by their ids) -> the ids of every case of it
    # the recording measured: the others (new, skipped then, an id that changes) run too
    measured_cases: dict[str, list[str]] = field(default_factory=dict)

    def add(self, runner_ids: Iterable[str] | None, why: str) -> None:
        for rid in runner_ids or ():
            self.tests.setdefault(rid, []).append(why)


def _is_doc(path: str) -> bool:
    """Documentation, licensing, git and lint/format configuration: no test can depend on it. Told
    by folder and name; a file in a folder of tests or test data is data, whatever its suffix."""
    *dirs, name = path.split("/")
    if any(d.lower() in _DATA_DIRS for d in dirs) or _DEPENDENCY_NAME.search(name):
        return False  # (docs/requirements.txt: what a CI job may install the tests' environment from)
    return (bool(dirs) and dirs[0] in _DOC_DIRS or bool(_NON_CODE_NAME.match(name) or _DOC_NAME.match(name))
            or name.lower().endswith(_DOC_SUFFIXES))


def only_docs(paths: Iterable[str]) -> bool:
    """Whether a change, given by every path it touches, is to written documentation alone: it needs no
    test, not even those that run on every change (UNCONDITIONAL) -- what they run is unknown, but none
    of it changed."""
    paths = list(paths)
    return bool(paths) and all(p.lower().endswith(_DOC_SUFFIXES) and _is_doc(p) for p in paths)


# -- lines that cannot change behaviour -------------------------------------------------------------
# Comment syntax per language. A language not listed has none known: only its blank lines are inert.
_HASH = (".py", ".pyi", ".pyx", ".pxd", ".sh", ".bash", ".zsh", ".rb", ".pl", ".pm", ".r", ".jl", ".toml",
         ".yaml", ".yml", ".cmake", ".mk", ".ps1", ".nix", ".ex", ".exs", ".cr", ".nim", ".cfg", ".ini", ".conf")
_HASH_NAMES = ("Makefile", "Dockerfile", "CMakeLists.txt", "Gemfile", "Rakefile", "Vagrantfile")
_SLASH = (".rs", ".go", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".cu", ".cuh", ".java",
          ".kt", ".kts", ".scala", ".swift", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts",
          ".cs", ".php", ".dart", ".proto", ".groovy", ".gradle", ".m", ".mm", ".zig", ".sol")
_DASH = (".sql", ".lua", ".hs", ".elm", ".ada", ".adb", ".ads", ".pks", ".pkb")
_RAW_STRING = re.compile(r'r(#*)"')
_CHAR_LITERAL = re.compile(r"'(\\.[^'\n]{0,9}|[^'\\\n])'")


def _syntax(path: str) -> str | None:
    name = path.rsplit("/", 1)[-1]
    low = name.lower()
    if low.endswith(_HASH) or name.startswith(_HASH_NAMES):
        return "hash"
    if low.endswith(_SLASH):
        return "slash"
    if low.endswith(_DASH):
        return "dash"
    if low.endswith(".tcl"):
        return "tcl"
    return None


def _code_lines(text: str, syntax: str | None, rust: bool) -> set[int]:
    """Lines holding something besides whitespace and comments (a string's contents are code). A
    small scanner, not a parser: where it could be wrong it errs toward code."""
    if syntax is None:
        return {k + 1 for k, ln in enumerate(text.split("\n")) if ln.strip()}
    if syntax == "tcl":
        return _tcl_code_lines(text)
    code: set[int] = set()
    line, i, n = 1, 0, len(text)
    depth = 0                   # inside /* */ (Rust nests them)
    quote, raw = None, False    # inside a string: its closing delimiter; a raw string has no escapes
    while i < n:
        ch = text[i]
        if ch == "\n":
            line, i = line + 1, i + 1
            continue
        if quote is not None:
            code.add(line)
            if ch == "\\" and not raw:
                if text[i + 1:i + 2] == "\n":
                    line += 1
                i += 2
            elif text.startswith(quote, i):
                i, quote, raw = i + len(quote), None, False
            else:
                i += 1
            continue
        if depth:
            if text.startswith("*/", i):
                depth, i = depth - 1, i + 2
            elif rust and text.startswith("/*", i):
                depth, i = depth + 1, i + 2
            else:
                i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue
        if (syntax == "slash" and text.startswith("//", i) or syntax == "dash" and text.startswith("--", i)
                or syntax == "hash" and ch == "#" and (i == 0 or text[i - 1] in " \t\n")):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if syntax != "hash" and text.startswith("/*", i):
            depth, i = 1, i + 2
            continue
        code.add(line)
        prev = text[i - 1] if i else " "
        m = _RAW_STRING.match(text, i) if rust and ch == "r" and not (prev.isalnum() or prev == "_") else None
        if m:
            quote, raw, i = '"' + m.group(1), True, m.end()
        elif syntax == "hash" and text.startswith(('"""', "'''"), i):
            quote, i = text[i:i + 3], i + 3
        elif ch == '"' or ch == "`" and syntax == "slash":
            quote, i = ch, i + 1
        elif ch == "'":
            lit = _CHAR_LITERAL.match(text, i)
            if lit:
                i = lit.end()
            elif rust:          # a lifetime or label: 'a
                i += 1
            else:
                quote, i = "'", i + 1
        else:
            i += 1
    return code


# Tcl: a `#` is a comment only where a command starts; anywhere else it is an argument, or data.
_TCL_CONTINUED = re.compile(r"\\\r?\n")
_TCL_COMMENT = re.compile(r"#(?:\\(?:\r\n|[\s\S])|[^\\\n])*")  # a backslash-newline continues it
_TCL_COMMAND_END = re.compile(r"[ \t\r]*(?:[\n;]|\Z)")
_TCL_BRACE = re.compile(r"\\[\s\S]|[{}]")
# A variable name (`${...}`, `$array(...)`) holding what would end or open a word elsewhere.
_TCL_ODD_NAME = re.compile(r"""\$(?:\{[^}]*[\s"\[\];]|(?:\w|::)*\((?:\\[\s\S]|\[[^\[\]]*\]|[^)\[\\])*?[\s";])""")
# The built-ins whose braced word at this index is a script (see `_tcl_script_next` for the others).
_TCL_BODY = {"proc": 3, "while": 2, "for": 4, "catch": 1, "try": 1}
_TCL_PROC = re.compile(r"""\bproc(?:[ \t]|\\\r?\n)+["{]?(?:[^\s"{}]*::)?(\w+)(?=[\s"}\\])""")  # the unqualified name
# Other ways to define a command: `interp alias {} NAME ...` and `rename X NAME`, read like `_TCL_PROC`.
_TCL_ALIAS = re.compile(r"""\binterp(?:[ \t]|\\\r?\n)+alias(?:[ \t]|\\\r?\n)+(?:\{\s*\}|"\s*")(?:[ \t]|\\\r?\n)+"""
                        r"""["{]?(?:[^\s"{}]*::)?(\w+)(?=[\s"}\\])""")
_TCL_RENAME = re.compile(r"""\brename(?:[ \t]|\\\r?\n)+(?:\{[^{}]*\}|"[^"]*"|\S+)(?:[ \t]|\\\r?\n)+"""
                         r"""["{]?(?:[^\s"{}]*::)?(\w+)(?=[\s"}\\;\]]|\Z)""")  # NAME can end the command


def _tcl_script_next(words: list[str], last: bool, procs: set[str]) -> bool:
    """Whether a braced word following `words` in a Tcl command (`last`: ending it) is a script. Only
    where a built-in says so: to any other command, one of the file's `procs` too, it may be data,
    whose `#` lines are no comments."""
    if not words or "{*}" in words or words[0] in procs:
        return False
    n = len(words)
    if words[0] == "if":
        return n >= 2 and words[-1] != "elseif"
    if words[0] in ("foreach", "lmap"):
        return n >= 3 and last
    if words[0] == "namespace":
        return n == 3 and words[1] == "eval" and last
    return _TCL_BODY.get(words[0]) == n


def _tcl_brace_end(text: str, i: int, end: int) -> int | None:
    """Just past the `}` closing the `{` at text[i]; None if nothing before `end` does. Tcl counts
    every brace not escaped, those in comments and strings too."""
    depth = 0
    for m in _TCL_BRACE.finditer(text, i, end):
        depth += {"{": 1, "}": -1}.get(m.group(), 0)
        if depth == 0:
            return m.end()
    return None


def _tcl_word_end(text: str, i: int, end: int) -> int:
    """Just past the word starting at text[i]: braced, quoted or bare, with the `[...]` in it."""
    if text[i] == "{":
        return _tcl_brace_end(text, i, end) or end
    closers = ['"'] if text[i] == '"' else []
    quoted, start = bool(closers), i
    i += quoted
    while i < end:
        ch = text[i]
        if not closers and (ch in " \t\r\n;" or _TCL_CONTINUED.match(text, i)):
            return i
        if ch == "$" and _TCL_ODD_NAME.match(text, i, end):
            return end  # not read: the rest is code
        if ch == "\\":  # in `[...]` a quote or brace after an escaped blank is inside a word: not special
            i += 3 if closers[-1:] == ["]"] and re.match(r'[ \t;\[]["{]', text[i + 1:i + 3]) else 2
            continue
        if closers and ch == closers[-1]:
            closers.pop()
            if quoted and not closers:
                return i + 1
        elif ch == "[":
            closers.append("]")
        elif ch == "#" and closers and closers[-1] == "]" and (
                text[text.rfind("\n", 0, i) + 1:i].rstrip()[-1:] in ("", ";", "[")):
            return end  # a comment in `[...]`: a quote or bracket in it pairs with nothing, so the rest is code
        elif closers and closers[-1] == "]" and i > start and text[i - 1] in " \t\r\n;[":  # a word in `[...]`
            if ch == "{":
                i = _tcl_brace_end(text, i, end) or end
                continue
            if ch == '"':
                closers.append('"')
        i += 1
    return end


def _tcl_code_lines(text: str) -> set[int]:
    """`_code_lines` for Tcl: reads its commands, and those of the braced scripts in them."""
    code: set[int] = set()
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    procs = {name for defined in (_TCL_PROC, _TCL_ALIAS, _TCL_RENAME) for name in defined.findall(text)}

    def mark(lo: int, hi: int) -> None:
        first = bisect.bisect_right(starts, lo)
        code.update(first + k for k, ln in enumerate(text[lo:hi].split("\n")) if ln.strip())

    scripts = [(0, len(text))]
    while scripts:
        i, end = scripts.pop()
        words: list[str] = []  # of the command being read
        while i < end:
            ch = text[i]
            if ch in " \t\r\n;":
                if ch in "\n;":
                    words = []
                i += 1
            elif m := _TCL_CONTINUED.match(text, i, end):
                mark(i, i + 1)
                i = m.end()
            elif ch == "#" and not words:
                m = _TCL_COMMENT.match(text, i, end)
                if re.search(r"[{}\n]", m.group()):  # it changes how what follows is read
                    mark(i, m.end())
                i = m.end()
            else:
                j = _tcl_word_end(text, i, end)
                if ch == "{" and _tcl_brace_end(text, i, end) and _tcl_script_next(
                        words, bool(_TCL_COMMAND_END.match(text, j, end)), procs):
                    mark(i, i + 1)
                    mark(j - 1, j)
                    scripts.append((i + 1, j - 1))
                else:
                    mark(i, j)
                words.append("{*}" if text.startswith("{*}", i) and j == i + 3 else text[i:j])
                i = j
    return code


# Lint and format suppressions: they change what a linter reports, never what runs.
_LINT_ATTR = {
    "rust": (re.compile(r"\s*#!?\[\s*(allow|expect|warn|deny|forbid|rustfmt::skip|clippy::\w+)\b"), "[", "]"),
    "jvm": (re.compile(r"\s*@(SuppressWarnings|Suppress)\b"), "(", ")"),
}
_LINT_LINE = re.compile(r"\s*#\s*pragma\s+(warning|GCC\s+diagnostic|clang\s+diagnostic)\b")
_PRAGMA_LANGS = (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".cu", ".cuh", ".cs", ".m", ".mm")


def _lint_lines(path: str, lines: list[str]) -> set[int]:
    """Lines of whole lint-suppression attributes (Rust `#[allow(...)]`, also over several lines; JVM
    `@SuppressWarnings(...)`) and C/C++/C# `#pragma warning` lines. An attribute sharing a line
    with code is not one of them."""
    low = path.lower()
    out: set[int] = set()
    if low.endswith(_PRAGMA_LANGS):
        out |= {k + 1 for k, ln in enumerate(lines) if _LINT_LINE.match(ln)}
    kind = "rust" if low.endswith(".rs") else "jvm" if low.endswith((".java", ".kt", ".kts", ".scala", ".groovy")) else None
    if kind is None:
        return out
    pattern, opener, closer = _LINT_ATTR[kind]
    k = 0
    while k < len(lines):
        m = pattern.match(lines[k])
        if not m:
            k += 1
            continue
        end, rest = _attr_end(lines, k, m.end(), opener, closer, kind == "jvm")
        if end is not None and (not rest or rest.startswith("//")):
            out.update(range(k + 1, end + 2))
            k = end + 1
        else:
            k += 1
    return out


def _attr_end(lines: list[str], k: int, col: int, opener: str, closer: str, optional_args: bool):
    """(index of the line an attribute ends on, what follows it there), from just past its name.
    A Rust attribute's `[` comes before the name, so its depth starts at 1."""
    bal = 0 if optional_args else 1
    j, pos, quote = k, col, None
    while j < len(lines):
        text = lines[j]
        if optional_args and j == k and bal == 0 and not text[pos:].lstrip().startswith(opener):
            return j, text[pos:].strip()      # @SuppressWarnings with no argument list
        for c_i in range(pos, len(text)):
            c = text[c_i]
            if quote:
                quote = None if c == quote else quote
            elif c == '"':
                quote = c
            elif c == opener:
                bal += 1
            elif c == closer:
                bal -= 1
                if bal == 0:
                    return j, text[c_i + 1:].strip()
        j, pos = j + 1, 0
    return None, None


# A Go compiler directive is a comment that is code: `//go:build`, `// +build` (which files are
# compiled), `//go:embed`, `//go:linkname`, ...
_GO_DIRECTIVE = re.compile(r"\s*//(go:|\s*\+build\b)")
# Cython's, read by its compiler and build: `# cython: boundscheck=False`, `# distutils: language = c++`
_CYTHON_DIRECTIVE = re.compile(r"\s*#\s*(cython|distutils)\s*:")
_ENCODING = re.compile(r"[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")  # PEP 263: read on lines 1 and 2 only
# The range `code_changes` adds for a Go file whose directives changed: the file may now be compiled
# where it was not, or the other way round, so every test of its package is selected.
BUILD_CONSTRAINTS = (0, 0)


@lru_cache(maxsize=64)  # asked for each changed range of a file
def inert_lines(path: str, text: str | None) -> frozenset[int] | None:
    """Lines of a file that cannot change what a test does: blank lines, comments (not Go
    or Cython directives), Python and Cython docstrings, lint suppressions. None without the text."""
    if text is None:
        return None
    lines = text.split("\n")
    code = _code_lines(text, _syntax(path), path.lower().endswith(".rs"))
    if path.endswith(".go"):
        code |= {k + 1 for k, ln in enumerate(lines) if _GO_DIRECTIVE.match(ln)}
    if path.endswith((".pyx", ".pxd")):
        code |= {k + 1 for k, ln in enumerate(lines) if _CYTHON_DIRECTIVE.match(ln)}
    if path.endswith((".py", ".pyx", ".pxd")):
        code |= {k + 1 for k, ln in enumerate(lines[:2]) if _ENCODING.match(ln)}
    out = {k for k in range(1, len(lines) + 1) if k not in code}
    return frozenset(out | _docstring_lines(path, text) | _lint_lines(path, lines))


def _encoding(text: str) -> str | None:
    """The encoding a Python or Cython file declares where it is read (line 1 or 2), or None."""
    return next((m.group(1) for ln in text.split("\n")[:2] if (m := _ENCODING.match(ln))), None)


def _inert_line(path: str, line: str, at: int) -> bool:
    """Per-line fallback (`at`: the line's number) when a file's text is not at hand: blank, or a
    whole-line comment in the language's syntax. Deliberately narrow: no `*` continuation lines (a
    C/Go/Rust `*p = 0`)."""
    s, syn = line.strip(), _syntax(path)
    if not s:
        return True
    if path.endswith(".go") and _GO_DIRECTIVE.match(line):
        return False
    if path.endswith((".pyx", ".pxd")) and _CYTHON_DIRECTIVE.match(line):
        return False
    if path.endswith((".py", ".pyx", ".pxd")) and at <= 2 and _ENCODING.match(line):
        return False
    if syn == "slash":
        return s.startswith("//") or s.startswith("/*") and s.endswith("*/")
    if syn == "hash":
        return s.startswith("#")
    if syn == "dash":
        return s.startswith("--")
    return False


# An import line: Python `import x` / `from x import y`, Go `import "p"`, a Go import block's lines.
_IMPORT = re.compile(r'^\s*(import\b.*|from\s+[\w.]+\s+import\b.*|[\w.]*\s*"[^"]*"|[()]|)\s*$')


def _new_lines(root: str | None, path: str, lo: int, hi: int) -> list[str] | None:
    """New-side lines lo..hi of `path`, or None without the source (or for a pure deletion, whose
    removed text is not in the new file)."""
    if hi < lo:
        return None
    text = _read(root, path)
    return (text.splitlines()[lo - 1:hi] or None) if text is not None else None


def _in_repo(path: str) -> bool:
    """Whether `path` names a file inside the repository: a graph can hold a path that doesn't, as
    written in the code (a Tcl `source "../../../tests/x.tcl"` resolved from the repository's root,
    an include's `../`). git refuses to read one (and its `cat-file --batch` exits on it), and a
    checkout's folder would read a file outside the repository: it has no text here."""
    if not path or "\0" in path:
        return False
    if os.name == "nt":  # (`C:x` and a backslash are a file name's own characters elsewhere)
        if ntpath.splitdrive(path)[0]:
            return False
        path = path.replace("\\", "/")
    if path.startswith("/"):
        return False
    norm = posixpath.normpath(path)
    return norm != ".." and not norm.startswith("../")


def _read(root, path: str) -> str | None:
    """A file of the diff's new side. `root` is a checkout's folder, or a function from a
    repo-relative path to its text (None: no such file), e.g. `git show <head>:<path>` when the new
    side is a commit rather than the files on disk; None reads nothing, nor a path outside the
    repository (in a checkout, through a link either)."""
    if root is None or not _in_repo(path):
        return None
    if callable(root):
        return root(path)
    file, real = os.path.realpath(os.path.join(root, path)), os.path.realpath(root)
    try:
        if os.path.commonpath([file, real]) != real:
            return None
    except ValueError:  # (on Windows, a link to another drive)
        return None
    try:
        with open(file, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _only_comments(root: str | None, path: str, lo: int, hi: int) -> bool:
    """Whether the lines are all inert (a doc comment above a function, a lint attribute): code
    outside every function that cannot change what a test does."""
    if _new_lines(root, path, lo, hi) is None:
        return False
    inert = inert_lines(path, _read(root, path)) or set()
    return all(k in inert for k in range(lo, hi + 1))


def _holds_code(root: str | None, path: str, lo: int, hi: int) -> bool:
    """Whether new-side lines lo..hi hold a line of code: not blank, not inert. Without the source,
    not known: they may be only the blank lines between two functions."""
    lines = _new_lines(root, path, lo, hi)
    if lines is None:
        return False
    inert = inert_lines(path, _read(root, path)) or set()
    return any(line.strip() and lo + k not in inert for k, line in enumerate(lines))


def _python_import_lines(text: str) -> set[int] | None:
    """Lines of a Python file's top-level import statements (a parenthesised import spans several)."""
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    return {n for st in tree.body if isinstance(st, (ast.Import, ast.ImportFrom))
            for n in range(st.lineno, (st.end_lineno or st.lineno) + 1)}


def _only_imports(root: str | None, path: str, lo: int, hi: int) -> bool:
    lines = _new_lines(root, path, lo, hi)
    if lines is None:
        return False
    text = _read(root, path)
    inert = inert_lines(path, text) or set()
    if path.endswith(".py"):
        imports = _python_import_lines(text or "")
        if imports is None:
            return False
        return all(lo + k in inert or lo + k in imports for k in range(len(lines)))
    statements = _statement_import_lines(path, text, inert)
    if statements is not None:
        return all(lo + k in inert or lo + k in statements for k in range(len(lines)))
    return all(lo + k in inert or _IMPORT.match(x) for k, x in enumerate(lines))


# -- what a changed import binds ---------------------------------------------------------------------
# A changed import line can rebind names the file's unchanged functions read: those functions changed.
# Each import statement: its lines and the names it binds; None for names that aren't known (a star
# import, a namespace `using`, an import run only for what it does at load): every function may read
# them.
_JS_IMPORT = re.compile(r"""\s*import\s+(?:type\s+)?(.+?)\s+from\s+['"][^'"]*['"]\s*;?\s*$""")
_GO_IMPORT = re.compile(r'\s*(?:import\s+)?([\w.]+\s+)?"([^"]*)"\s*$')
_WORD = re.compile(r"[A-Za-z_$][\w$]*")


def _js_import_names(clause: str) -> set[str] | None:
    """`a`, `{b, c as d}`, `* as ns`, or `a, {b}`: the names bound."""
    names: set[str] = set()
    braced = re.search(r"\{([^}]*)\}", clause)
    rest = clause[:braced.start()] + clause[braced.end():] if braced else clause
    for part in (braced.group(1).split(",") if braced else []):
        part = re.sub(r"^\s*type\s+", "", part).strip()
        if part:
            names.add(re.split(r"\s+as\s+", part)[-1].strip())
    for part in rest.split(","):
        part = part.strip()
        if part.startswith("*"):
            m = re.match(r"\*\s+as\s+([\w$]+)$", part)
            if not m:
                return None
            names.add(m.group(1))
        elif part:
            if not re.fullmatch(r"[\w$]+", part):
                return None
            names.add(part)
    return {n for n in names if _WORD.fullmatch(n)} if names else None


def _go_import_names(alias: str | None, path: str) -> set[str] | None:
    """A Go import's package name: its alias; None for `.`, `_` and no alias (the imported
    package's own clause names it, which its path doesn't tell)."""
    alias = (alias or "").strip()
    return None if alias in ("", ".", "_") else {alias}


def _statement_names(path: str, text: str) -> set[str] | None:
    """The names a `;`-ended import statement binds (Rust, Java, C#)."""
    body = re.sub(r"//[^\n]*|/\*.*?\*/", " ", text, flags=re.S).strip().rstrip(";").strip()
    if path.endswith(".java"):
        m = re.fullmatch(r"import\s+(?:static\s+)?([\w.]+?)(\.\*)?", body)
        return None if not m or m.group(2) else {m.group(1).rsplit(".", 1)[-1]}
    if path.endswith(".cs"):
        m = re.fullmatch(r"(?:global\s+)?using\s+(\w+)\s*=\s*[\w.<>,\s]+", body)
        return {m.group(1)} if m else None  # a namespace's every type, or `using static`
    m = re.fullmatch(r"(?:pub(?:\([^)]*\))?\s+)?(use|extern\s+crate)\s+(.+)", body, flags=re.S)
    if not m:
        return None
    if m.group(1) != "use":
        name = re.split(r"\s+as\s+", m.group(2))[-1].strip()
        return {name} if _RUST_WORD.fullmatch(name) else None
    names: set[str] = set()

    def walk(tree: str, last: str) -> bool:
        tree = tree.strip()
        brace = tree.find("{")
        if brace < 0:
            alias = re.split(r"\s+as\s+", tree)
            leaf = alias[-1].strip() if len(alias) > 1 else tree.rsplit("::", 1)[-1].strip()
            # a glob, `as _`, or a capitalized name -- a trait's, maybe, whose methods resolve on
            # calls that never name it
            if leaf in ("*", "_", "") or leaf.removeprefix("r#")[:1].isupper():
                return False
            names.add(last if leaf == "self" else leaf)
            return True
        prefix = tree[:brace].rstrip(":").rsplit("::", 1)[-1].strip() or last
        inner, depth, parts, cur = tree[brace + 1:tree.rfind("}")], 0, [], ""
        for c in inner:
            depth += (c == "{") - (c == "}")
            if c == "," and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += c
        parts.append(cur)
        return all(walk(x, prefix) for x in parts if x.strip())
    return {n for n in names if _RUST_WORD.fullmatch(n)} if walk(m.group(2), "") else None


_RUST_WORD = re.compile(r"(?:r#)?[A-Za-z_]\w*")
_JS_FAMILY = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
_IMPORT_RULES = (".py", ".pyi", ".rs", ".java", ".cs", ".go", *_JS_FAMILY)


def import_statements(path: str, text: str | None) -> list[tuple[int, int, dict[str, str] | None]] | None:
    """The file's import statements: (first line, last line, what each binds: name -> what it is
    bound to, or None); None for a file whose imports have no rule here (or that doesn't parse).
    Python's says what each name is (`from os import sep`); the others', the whole statement."""
    out = _import_statements(path, text)
    if out is None or path.endswith((".py", ".pyi")):
        return out  # type: ignore[return-value]  # (Python's are its own)
    lines = (text or "").split("\n")
    return [(lo, hi, None if names is None else {n: " ".join(" ".join(lines[lo - 1:hi]).split()) for n in names})
            for lo, hi, names in out]


def _import_statements(path: str, text: str | None) -> list[tuple[int, int, object]] | None:
    if text is None:
        return None
    lines = text.split("\n")
    if path.endswith((".py", ".pyi")):
        import ast

        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return None
        out = []
        for st in tree.body:
            if isinstance(st, ast.Import):
                names: dict[str, str] | None = {a.asname or a.name.split(".")[0]: f"import {a.name}" for a in st.names}
            elif isinstance(st, ast.ImportFrom):
                where = "." * st.level + (st.module or "")
                names = None if st.module == "__future__" or any(a.name == "*" for a in st.names) else {
                    a.asname or a.name: f"from {where} import {a.name}" for a in st.names}
            else:
                continue
            out.append((st.lineno, st.end_lineno or st.lineno, names))
        return out
    inert = inert_lines(path, text) or set()
    if any(path.endswith(k) for k in _STATEMENT_IMPORT):
        out = []
        pattern = next(v for k, v in _STATEMENT_IMPORT.items() if path.endswith(k))
        k = 0
        while k < len(lines):
            if k + 1 not in inert and pattern.match(lines[k]):
                j = k
                while j < len(lines) and ";" not in lines[j].split("//")[0]:
                    j += 1
                if j == len(lines):
                    break
                out.append((k + 1, j + 1, _statement_names(path, "\n".join(lines[k:j + 1]))))
                k = j + 1
            else:
                k += 1
        return out
    if path.endswith(".go"):
        out = []
        for i, ln in enumerate(lines, 1):
            if i not in inert and (m := _GO_IMPORT.match(ln.split("//")[0])) and _IMPORT.match(ln):
                out.append((i, i, _go_import_names(m.group(1), m.group(2))))
        return out
    if path.endswith(_JS_FAMILY):
        out = []
        for i, ln in enumerate(lines, 1):
            if i in inert or not re.match(r"\s*import\b", ln):
                continue
            m = _JS_IMPORT.match(ln.split("//")[0])
            out.append((i, i, _js_import_names(m.group(1)) if m else None))  # `import 'x'`: for what it runs
        return out
    return None


def changed_import_names(path: str, new_text: str | None, old_text: str | None, new_lines: set[int],
                         old_lines: set[int], added: bool = False) -> set[str] | None:
    """The names the import statements on the changed lines bind, bound differently on the other
    side (or not at all); None when that isn't known (a star import, a file that doesn't parse).
    A file whose imports have no rule here binds nothing (its imports stay as they were).

    `added`: the file is new in the change. What an import of it binds that isn't known (a star
    import, `from __future__ import annotations`, which changes how the file compiles) rebinds
    nothing: no code read the file before, and all of its code is new -- the names it does know are
    still the ones it binds."""
    if not path.endswith(_IMPORT_RULES):
        return set()
    maps: list[dict[str, list[str]]] = []
    names: set[str] = set()
    for text, touched in ((new_text, new_lines), (old_text, old_lines)):
        statements = import_statements(path, text) if text is not None else []
        if statements is None:
            return None
        bound: dict[str, list[str]] = defaultdict(list)  # (in order: the last binding is the one read)
        for lo, hi, binds in statements:
            hit = any(lo <= k <= hi for k in touched)
            if binds is None:
                if hit and not added:
                    return None
                continue
            for n, what in binds.items():
                bound[n].append(what)
            if hit:
                names |= set(binds)
        maps.append(bound)
    if new_text is None or old_text is None:  # no other side to compare with
        return names
    return {n for n in names if maps[0].get(n) != maps[1].get(n)}


def _header_reads(path: str, text: str, names: set[str]) -> bool:
    """Whether a Python definition's header -- run as the module loads: decorators, defaults,
    annotations, a class's bases -- reads one of `names`."""
    if not path.endswith((".py", ".pyi")):
        return False
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            parts = [*a.defaults, *(d for d in a.kw_defaults if d is not None)]
            if not isinstance(node, ast.Lambda):
                parts += [*node.decorator_list, *(x.annotation for x in (*a.posonlyargs, *a.args, *a.kwonlyargs,
                                                                         a.vararg, a.kwarg) if x and x.annotation)]
                parts += [node.returns] if node.returns else []
        elif isinstance(node, ast.ClassDef):
            parts = [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]
        else:
            continue
        if any(isinstance(n, ast.Name) and n.id in names for part in parts for n in ast.walk(part)):
            return True
    return False


def _reads_through(text: str | None, path: str, names: set[str]) -> bool:
    """Whether `text` (a file importing `path`) may read one of `names` through that module:
    `lib.sep`, `from lib import sep` or `from lib import *` and the word (a text that can't be
    read may)."""
    if text is None:
        return True
    stem = posixpath.splitext(posixpath.basename(path))[0]
    if stem == "__init__":
        stem = posixpath.basename(posixpath.dirname(path)) or stem
    alt = "|".join(map(re.escape, sorted(names)))
    s = re.escape(stem)
    # the module under a name of the importer's own (`import lib as m`, `from pkg import lib as m`)
    local = "|".join([s] + [re.escape(a) for a in re.findall(rf"(?<![\w$]){s}\s+as\s+([A-Za-z_]\w*)", text)])
    return bool(re.search(rf"(?<![\w$])(?:{local})\s*\.\s*(?:{alt})(?![\w$])", text)
                or re.search(rf"\bfrom\s+[\w.]*\b{s}\s+import\s*(?:\([^)]*|[^\n]*?)(?<![\w$])(?:{alt})(?![\w$])", text)
                or (re.search(rf"\bfrom\s+[\w.]*\b{s}\s+import\s*\*", text) and reads_name(text, names)))


def reads_name(text: str, names: set[str]) -> bool:
    """Whether `text` holds one of `names` as a word."""
    return bool(names) and re.search(r"(?<![\w$])(" + "|".join(map(re.escape, sorted(names))) + r")(?![\w$])",
                                     text) is not None


# Import statements that end at a `;` and may span lines: Rust `use a::{b, c};`, Java `import`,
# C# `using X;` (a using *statement*, `using (...)`/`using var`, lives in a function body).
_STATEMENT_IMPORT = {
    ".rs": re.compile(r"\s*(pub(\([^)]*\))?\s+)?(use\s|extern\s+crate\s)"),
    ".java": re.compile(r"\s*import\s"),
    ".cs": re.compile(r"\s*(global\s+)?using\s+(static\s+)?[\w.]+\s*(=\s*[\w.<>]+\s*)?;"),
}


def _statement_import_lines(path: str, text: str | None, inert: set[int]) -> set[int] | None:
    """Lines of a file's import statements, for languages whose imports end at `;`; None for others."""
    pattern = next((v for k, v in _STATEMENT_IMPORT.items() if path.endswith(k)), None)
    if pattern is None or text is None:
        return None
    lines = text.split("\n")
    out: set[int] = set()
    k = 0
    while k < len(lines):
        if k + 1 not in inert and pattern.match(lines[k]):
            j = k
            while j < len(lines) and ";" not in lines[j].split("//")[0]:
                j += 1
            if j == len(lines):
                break
            out.update(range(k + 1, j + 2))
            k = j + 1
        else:
            k += 1
    return out


def _is_new(span: Span, ranges: list[tuple[int, int]], inert: set[int] | None = None) -> bool:
    """Whether the change added the whole function (a new or moved function): every line of its
    span is a changed line, or an inert one (code_changes leaves out the blank and comment lines of
    added code)."""
    inert = inert or set()
    return all(k in inert or any(lo <= k <= hi for lo, hi in ranges) for k in range(span.lo, span.hi + 1))


def _tests_reaching(graph, fid: str) -> list[tuple[list[str], bool]]:
    """Tests that may now run `fid`, which no coverage run has seen run: walk its callers back over
    CALLS, stopping at the first caller a test is known to run -- that test runs everything the
    caller runs, so going further back only adds tests that reach `fid` through it anyway. On a path
    through a handed-on value that no longer holds (the caller's tests saw the caller run, not the
    value), so the walk goes on past it. Each
    comes with whether its path holds only real calls: a `resolution: reference` edge (a function
    handed on as a value -- a callback, a thread's entry) says it may run, not that it does."""
    found: list[tuple[list[str], bool]] = []
    # id -> the best path found to it (True: real calls only); a reference-only visit is revisited
    # when a real-call path reaches it later
    seen: dict[str, bool] = {fid: True}
    frontier = {fid: True}
    for _ in range(_STATIC_DEPTH):
        if not frontier:
            break
        best: dict[str, tuple] = {}
        for cid, callee, is_ref, is_test, tids, covering, in_test_class in graph.ro_query(
                "UNWIND $ids AS id MATCH (c)-[r:CALLS]->(:Entity {id: id}) "
                "WITH c, id, coalesce(r.resolution = 'reference', false) AS is_ref "
                f"OPTIONAL MATCH (t)-[:{COVERS}]->(c) WITH c, id, is_ref, collect(t.test_ids) AS covering "
                "OPTIONAL MATCH (k:Entity)-[:HAS_METHOD]->(c) WHERE k.is_test = true "
                "RETURN c.id, id, is_ref, c.is_test, coalesce(c.test_ids, k.test_ids), covering, k IS NOT NULL",
                {"ids": list(frontier)}).result_set:
            real = frontier[callee] and not is_ref
            if cid in seen and (seen[cid] or not real):
                continue
            if cid not in best or (real and not best[cid][0]):
                best[cid] = (real, is_test, tids, covering, in_test_class)
        nxt: dict[str, bool] = {}
        for cid, (real, is_test, tids, covering, in_test_class) in best.items():
            seen[cid] = real
            if is_test or in_test_class:
                found.append((tids, real))
            elif covering:
                found.extend((t, real) for t in covering)
                if not real:  # its tests saw it run, not the handed-on function: its callers may
                    nxt[cid] = real  # run that later (async, after the test) -- keep walking
            else:
                nxt[cid] = real
        frontier = nxt
    return found


@dataclass
class _ClassTests:
    """What _class_of_tests tells of a changed method of a test class recorded per test."""
    name: str                       # its class's
    rids: list[str]                 # the runner ids of the tests of its class and the classes extending it
    keys: set[tuple[str, str]]      # those classes, as (file, name): what a runner id names them by
    outside: bool                   # something outside those classes may call it
    names: set[str]                 # its name, and those of the methods of those classes calling it
    members: set[str]               # the ids of those classes' methods
    inherited: dict[str, str]       # the methods of the classes its class extends: id -> file
    above: set[str]                 # the files of the classes those classes extend
    unresolved: set[tuple[str, str]]  # (file, base) of each base of theirs no pass resolved


_CLASS_DEPTH = 8  # EXTENDS hops followed from a test class, up and down; deeper: the fallbacks stay


def _subtypes_of(graph, ids: list[str], depth: int) -> tuple[dict[str, set[str]], bool]:
    """({type id: the types extending or implementing it, up to `depth` levels}, whether some go
    deeper): walked a level at a time, each type once (see _supertypes)."""
    down: dict[str, set[str]] = {}
    frontier = set(ids)
    for _ in range(depth):
        todo = [i for i in frontier if i not in down]
        if not todo:
            break
        for i in todo:
            down[i] = set()
        for i, sub in _rows(graph, "UNWIND $ids AS id MATCH (s)-[:EXTENDS|IMPLEMENTS]->(:Entity {id: id}) "
                                   "RETURN DISTINCT id, s.id", todo):
            if sub:
                down[i].add(sub)
        frontier = {s for i in todo for s in down[i]}
    deeper = bool([i for i in frontier if i not in down]) and bool(_rows(
        graph, "UNWIND $ids AS id MATCH (s)-[:EXTENDS|IMPLEMENTS]->(:Entity {id: id}) RETURN s.id LIMIT 1",
        [i for i in frontier if i not in down]))
    out: dict[str, set[str]] = {}
    for start in ids:
        seen: set[str] = set()
        level = down.get(start, set())
        while level - seen:
            level = level - seen
            seen |= level
            level = {s for x in level for s in down.get(x, ())}
        out[start] = seen
    return out, deeper


def _class_of_tests(graph, ids: list[str]) -> dict[str, _ClassTests]:
    """The methods among `ids` of a class that is not itself a test while its methods are (tests
    recorded one by one, `file::Class::test`; #1399): its setup and teardown (`setup_class`,
    `setUp`, `setup_method`, a `@BeforeEach`) and its helpers run in its tests, and in those of
    every class extending it, which inherit them -- each by an id of that class (an inherited test
    method's node holds one per class). Only a class one of whose tests (or a subclass's) is
    recorded. Outside: a caller over CALLS that is no method of those classes, or one reached
    through such methods (a module's function calling a helper that calls it), a hierarchy deeper
    than _CLASS_DEPTH, or a class of it whose file or name the graph lacks (its tests can't all be
    told): what runs it there is not one of these tests. Hierarchies are walked a level at a time,
    each type once: interfaces multiply the paths of a variable-length match."""
    out: dict[str, _ClassTests] = {}
    if not ids:
        return out
    owner: dict[str, str] = {}
    info: dict[str, tuple[str | None, str | None, bool, list[str]]] = {}  # id -> name, path, is_test, test_ids
    unresolved_of: dict[str, set[str]] = {}  # class id -> its bases no pass resolved
    for mid, kid in _rows(graph, "UNWIND $ids AS id MATCH (k:Entity)-[:HAS_METHOD]->(:Entity {id: id}) "
                                 "WHERE coalesce(k.is_test, false) <> true RETURN id, k.id", ids):
        owner[mid] = kid
    if not owner:
        return out
    kids = sorted(set(owner.values()))
    subs, deeper = _subtypes_of(graph, kids, _CLASS_DEPTH)
    classes = sorted(set(kids) | {c for k in kids for c in subs.get(k, ())})
    near = _supertypes(graph, classes, _CLASS_DEPTH)  # (of every class: a subclass's mixins too)
    high = {c for c, ups in _supertypes(graph, classes, _CLASS_DEPTH + 1).items() if len(ups) > len(near[c])}
    ups = near  # whose test methods each class inherits
    holders = sorted(set(classes) | {a for c in classes for a in ups.get(c, ())})
    for cid, name, path, is_test, tids, unresolved in _rows(
            graph, "UNWIND $ids AS id MATCH (c:Entity {id: id}) "
                   "RETURN id, c.name, coalesce(c.file_path, c.path), c.is_test, c.test_ids, c.unresolved_bases", holders):
        info[cid] = (name, path, bool(is_test), list(tids or ()))
        unresolved_of[cid] = {str(b) for b in unresolved or ()}
    methods: dict[str, set[str]] = defaultdict(set)  # class id -> its methods' ids
    method_name: dict[str, str] = {}
    test_ids_of: dict[str, list[str]] = defaultdict(list)  # class id -> its test methods' runner ids
    for cid, mid, mname, is_test, tids in _rows(
            graph, "UNWIND $ids AS id MATCH (:Entity {id: id})-[:HAS_METHOD]->(m) "
                   "RETURN id, m.id, m.name, m.is_test, m.test_ids", holders):
        methods[cid].add(mid)
        method_name[mid] = mname
        if is_test:
            test_ids_of[cid] += list(tids or ())
    tests_of: dict[str, set[str]] = defaultdict(set)
    for cid in classes:
        name, path, is_test, own = info.get(cid, (None, None, False, []))
        if is_test:  # a subclass that is a test itself (C#, per class): its ids are its own
            tests_of[cid].update(own)
        for r in (r for a in [cid, *ups.get(cid, ())] for r in test_ids_of.get(a, ())):  # those under this class
            if _test_class_of(r) == (path, name):
                tests_of[cid].add(r)
    for mid, kid in owner.items():
        cs = [kid, *sorted(subs.get(kid, ()))]
        rids = sorted({r for c in cs for r in tests_of.get(c, ())})
        if not rids:
            continue
        told = [(info.get(c, (None, None))[1], info.get(c, (None, None))[0]) for c in cs]
        members = {m for c in cs for m in methods.get(c, ())}
        # its callers, and through those of them that are methods of these classes, theirs
        outside = deeper or bool(high & set(cs)) or not all(f and n for f, n in told)
        seen, frontier = {mid}, {mid}
        for _ in range(_STATIC_DEPTH):
            if outside or not frontier:
                break
            nxt = set()
            for cid, oid in _rows(graph, "UNWIND $ids AS id MATCH (c)-[:CALLS]->(:Entity {id: id}) "
                                         "OPTIONAL MATCH (o)-[:HAS_METHOD]->(c) RETURN DISTINCT c.id, o.id", list(frontier)):
                if cid not in members:
                    outside = True
                elif cid not in seen:
                    seen.add(cid)
                    nxt.add(cid)
            frontier = nxt
        outside = outside or bool(frontier)  # a chain longer than the walk: unknown
        bases = {a for c in cs for a in ups.get(c, ())} - set(cs)  # (of every class of them: a mixin too)
        inherited = {m: info.get(a, (None, None))[1] or "" for a in bases for m in methods.get(a, ()) if m not in members}
        above = {info.get(a, (None, None))[1] or "" for a in bases}
        outside = outside or not all(inherited.values()) or not all(above)
        out[mid] = _ClassTests(info.get(kid, (None,))[0] or "", rids, {(f, n) for f, n in told if f and n}, outside,
                               {method_name[m].rsplit(".", 1)[-1] for m in seen if method_name.get(m)}, members,
                               inherited, above,
                               {(info.get(c, (None, None))[1] or "", b) for c in set(cs) | bases
                                for b in unresolved_of.get(c, ())})
    return out


def _test_class_of(rid: str) -> tuple[str, str] | None:
    """(file, class name) of a class-based test's runner id (`file::Outer::Class::test`)."""
    head = _PARAMS.sub("", rid).rsplit("::", 1)[0]
    return (head.split("::", 1)[0], head.rsplit("::", 1)[1]) if "::" in head else None


def _inherited_runner_ids(graph, method_id: str, name: str) -> list[str]:
    """A test method also runs under every subclass of its class: pytest ids `path::Sub::name` for
    the subclasses that do not define `name` themselves."""
    out = []
    for path, qn, sid in graph.ro_query(
            "MATCH (c:Class)-[:HAS_METHOD]->(:Entity {id: $id}) "
            "MATCH (sub:Class)-[:EXTENDS*1..10]->(c) "
            "WHERE NOT (sub)-[:HAS_METHOD]->({name: $name}) RETURN DISTINCT sub.file_path, sub.qualified_name, sub.id",
            {"id": method_id, "name": name}).result_set:
        if path and qn and path.endswith(".py"):
            module = _python_module(path, sid)
            if module is None:
                out.append(path)  # its module is unclear (see runner_id_for): the subclass's file
            elif qn.startswith(module + "."):
                out.append("::".join([path, *qn[len(module) + 1:].split("."), name]))
    return out


def _tests_importing(graph, spans: dict[str, list[Span]], modules: dict[str, str], path: str,
                     listed: TestList | None = None, project: str | None = None) -> list[str]:
    """Runner ids of the tests in every file that imports `path`, directly or through other files
    (IMPORTS, up to _STATIC_DEPTH files back)."""
    mid = modules.get(path)
    if not mid:
        return []
    files = [f for (m, f) in graph.ro_query(
        f"MATCH (m)-[:IMPORTS*1..{_STATIC_DEPTH}]->(:Entity {{id: $id}}) "
        "RETURN DISTINCT m.id, coalesce(m.path, m.file_path)", {"id": mid}).result_set
             if f and in_project(m, project)]  # a shared graph's other repos import it too
    return _tests_in_files(graph, spans, files, listed, project) if files else []


def _tests_in_files(graph, spans: dict[str, list[Span]], files: Iterable[str],
                    listed: TestList | None = None, project: str | None = None) -> list[str]:
    """Runner ids of every test defined or run in `files`, whether or not a coverage run saw it: a
    test skipped in that run, or one whose own body ran no project code (its class's shared setup
    was credited to the test that ran first), has no node marked `is_test`, yet it runs that setup
    -- and a skip guard that comes after the setup turns a broken setup into a failure. Inherited
    test methods are named under each subclass in those files that does not override them. With
    the runner's own list, its tests in those files, and no guessing."""
    files = sorted(set(files))
    if listed is not None:
        rest = [f for f in files if not listed.covers(f)]
        return listed.in_files(files) + (_tests_in_files(graph, spans, rest, project=project) if rest else [])
    marked = [r for tids in _rows(graph, "UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t.is_test = true "
                                         "RETURN t.test_ids", [sp.id for f in files for sp in spans.get(f, ())])
              for r in tids[0] or ()]
    # a test file run as a whole (Jest, Vitest, Playwright): its Module node is the test -- or,
    # not marked yet, a file named like one (its path is its runner id)
    marked += [f for f in files if looks_like_test_file(f)]
    stored = [f for f in files if is_storable_path(f)]  # a name no graph can hold (not UTF-8) has no node
    marked += [r for mid, tids in _rows(graph, "UNWIND $ids AS id MATCH (m:Module) WHERE m.path = id AND m.is_test = true "
                                              "RETURN m.id, m.test_ids", stored)
               if in_project(mid, project) for r in tids or ()] if stored else []
    guessed = [(f, s) for f in files for s in spans.get(f, ()) if looks_like_test(s)]
    fixtures = _pytest_fixture_ids(graph, (s for _, s in guessed))  # named like a test, never collected as one
    out = marked + [rid for f, s in guessed if s.id not in fixtures for rid in _guessed_test_ids(s, spans[f])]
    jvm = [s.id for f in files if f.endswith(CLASS_SOURCES) for s in spans.get(f, ())]
    out += [rid for ids in jvm_test_ids(graph, jvm, project).values() for rid in ids] if jvm else []
    jvm_files = [f for f in files if f.endswith(CLASS_SOURCES)]
    out += jvm_inherited_test_ids(graph, jvm_files, project) if jvm_files else []
    cs = [f for f in jvm_files if f.endswith(_CLASS_LEVEL)]  # a C# test is its class: marked, not its methods
    out += [r for cid, tids in _rows(graph, "UNWIND $ids AS path MATCH (f:File)-[:DEFINES|DEFINED_IN]-(c) "
                                            "WHERE coalesce(f.path, f.file_path) = path AND c.is_test = true "
                                            "RETURN DISTINCT c.id, c.test_ids", cs)
            if in_project(cid, project) for r in tids or ()] if cs else []
    py = [f for f in stored if f.endswith(".py") and _TEST_FILE.search(f)]
    if py:
        own: dict[tuple[str, str], set[str]] = defaultdict(set)
        rows = []
        for chunk in _chunks(py, 500):
            rows += [r for r in graph.ro_query(
                "MATCH (sub:Class)-[:EXTENDS*1..10]->(:Class)-[:HAS_METHOD]->(m) WHERE sub.file_path IN $files "
                "RETURN DISTINCT sub.id, sub.file_path, sub.qualified_name, m.name", {"files": chunk}).result_set
                if in_project(r[0], project)]
            for sid, path, qn, name in graph.ro_query(
                    "MATCH (sub:Class)-[:HAS_METHOD]->(m) WHERE sub.file_path IN $files "
                    "RETURN sub.id, sub.file_path, sub.qualified_name, m.name", {"files": chunk}).result_set:
                if in_project(sid, project):
                    own[(path, qn)].add(name)
        for sid, path, qn, name in rows:
            if not (qn and _PY_TEST_NAME.match(name or "") and name not in own[(path, qn)]):
                continue
            module = _python_module(path, sid)
            if module is None:
                out.append(path)  # its module is unclear (see runner_id_for): the subclass's file
            elif qn.startswith(module + "."):
                out.append("::".join([path, *qn[len(module) + 1:].split("."), name]))
    return out


def _inside_spans(lo: int, hi: int, spans: Iterable[Span]) -> list[tuple[int, int]]:
    """The parts of lines lo..hi inside a span (`_outside_spans`' complement)."""
    out = [(max(lo, s.lo), min(hi, s.hi)) for s in spans if s.lo <= hi and s.hi >= lo]
    merged: list[tuple[int, int]] = []
    for a, b in sorted(out):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _outside_spans(lo: int, hi: int, spans: Iterable[Span]) -> list[tuple[int, int]]:
    """The parts of lines lo..hi outside every span."""
    parts = [(lo, hi)]
    for s in spans:
        parts = [p for a, b in parts for p in ((a, min(b, s.lo - 1)), (max(a, s.hi + 1), b)) if p[0] <= p[1]]
    return parts


# -- Cython: a compiled extension's source --------------------------------------------------------
# Python coverage can't see into a compiled module, but the graph knows the Python code calling it
# (`extern://python/<module>` nodes, CALLS into them): a change to the source is a change to those
# calls. A `.pxd` declares (for its `.pyx` and every `cimport`er), a `.pxi` is `include`d, and a
# `.tp` is a Tempita template of one of them.
_CYTHON_SOURCE = re.compile(r"\.(pyx|pxd|pxi)(\.tp)?$")
_CYTHON_MODULE = re.compile(r"\.pyx(\.tp)?$")  # a source compiled into a module of its own
# the header of a Cython or Python function: its body runs when called, not at import
_CYTHON_FUNCTION = re.compile(r"^\s*(async\s+def|def|cpdef|cdef)\b(?!\s+(class|struct|union|enum|extern|packed|"
                              r"public\s+(class|struct|enum)|readonly)\b)[^:]*\(")
# C-only declarations: they shape what the compiled code does when called and run nothing at import
# (no Python object is made): a `cdef` function's header (not `def`/`cpdef`: their defaults are
# evaluated at import), a C enum/struct/union, an extern block, a `ctypedef`, a `DEF`, and a C
# variable or field declared without a value
_CYTHON_C_ONLY = re.compile(
    r"^\s*(ctypedef\b|DEF\b|cdef\s+(packed\s+)?(enum|struct|union)\b|cdef\s+extern\b"
    r"|cdef\b(?!\s+(class|public|api|readonly)\b)[^=:]*\([^=]*\)[^=]*:\s*(#.*)?$"  # a cdef function's header
    r"|cdef\b(?!\s+(class|public|api|readonly|enum|struct|union|extern)\b)[^=(:]*$)")  # cdef int N


def _source_files(root) -> list[str] | None:
    """Every file of the diff's new side: a checkout's, walked; a reader's, if it lists them (the
    CLI's readers of a commit or of the index do, see `files`); else None: unknown."""
    if root is None:
        return None
    if callable(root):
        files = getattr(root, "files", None)
        try:
            return list(files()) if files else None
        except Exception:  # noqa: BLE001 -- a side that can't be listed: unknown, not a failure
            return None
    try:  # a checkout: its files, tracked or not (ignored ones aside), wherever they are
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        listing = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                 capture_output=True, check=True, env=env).stdout
        return [os.fsdecode(f) for f in listing.split(b"\0") if f]
    except (OSError, subprocess.CalledProcessError):
        pass
    out: list[str] = []
    for top, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        out += [os.path.relpath(os.path.join(top, f), root).replace(os.sep, "/") for f in names]
    return out


def _function_lines(text: str) -> set[int] | None:
    """The lines of `text` (Cython or Python) whose change can only alter what its functions do when
    called, never what importing it does: a function's body (its own header excluded, unless a
    `cdef` function's), and C-only declarations (see `_CYTHON_C_ONLY`) with what their blocks hold.
    Read from the block structure the tokenizer gives (indentation, brackets and strings spanning
    lines), not guessed per line. None if it can't be read."""
    import io
    import tokenize

    # each logical line: (first line, last line, its indentation, its code without comments)
    starts: list[tuple[int, int, int, str]] = []
    try:
        first, code = None, []
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING):
                continue
            if tok.type == tokenize.ENDMARKER:
                break
            if first is None:
                first = tok.start
            if tok.type == tokenize.NEWLINE:
                starts.append((first[0], tok.start[0], first[1], " ".join(code)))
                first, code = None, []
            else:
                code.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    lines = text.split("\n")
    out: set[int] = set()
    stack: list[tuple[int, bool]] = []  # enclosing blocks: (indentation, whether what it holds is narrowable)
    for lo, hi, col, code in starts:
        while stack and stack[-1][0] >= col:
            stack.pop()
        c_only = bool(_CYTHON_C_ONLY.match(code))
        if any(inner for _, inner in stack) or c_only:
            out.update(range(lo, hi + 1))
        if code.endswith(":"):
            stack.append((col, c_only or bool(_CYTHON_FUNCTION.match(lines[lo - 1]))))
    return out


def _string_lines(text: str) -> set[int]:
    """The lines inside a string spanning several lines (data, however they look)."""
    import io
    import tokenize

    out: set[int] = set()
    fstring_start, fstring_end = getattr(tokenize, "FSTRING_START", -1), getattr(tokenize, "FSTRING_END", -1)
    opened: list[int] = []  # Python 3.12 splits an f-string into tokens: from its start to its end
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == fstring_start:
                opened.append(tok.start[0])
            elif tok.type == fstring_end and opened:
                out.update(range(opened.pop(), tok.end[0] + 1))
            elif tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
                out.update(range(tok.start[0], tok.end[0] + 1))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return out


# the words of a C declaration that aren't the name it declares
_C_DECLARATION_WORDS = frozenset(
    "cdef ctypedef DEF const volatile extern from struct union enum packed public api readonly inline "
    "nogil noexcept except with gil".split())


def _names_called(toks) -> list[str]:
    """The names a logical line's tokens put before a `(`, past any string between (a Cython
    declaration's C name: `void fetch "FETCH"(...)`)."""
    import tokenize

    out = []
    for i, t in enumerate(toks):
        if t.type == tokenize.OP and t.string == "(":
            j = i - 1
            while j >= 0 and toks[j].type == tokenize.STRING:
                j -= 1
            if j >= 0 and toks[j].type == tokenize.NAME:
                out.append(toks[j].string)
    return out


def _changes_reached_at_import(text: str, changed: set[int]) -> bool | None:
    """Whether changed lines of a Cython or Python module can run while it's imported: a change
    inside a function that what runs at import reaches by name -- module-level statements, a
    `def` header (its defaults), a decorator, a class body, transitively through the bodies of the
    functions they name (`initialize()`, `FUNCS = [f]`) -- or to a C declaration one of those names.
    Names are matched as written, whatever they refer to: more is reached, never less. None if it
    can't be read."""
    import io
    import tokenize

    narrowable = _function_lines(text)
    if narrowable is None:
        return None
    logical: list[tuple[int, int, int, list[str], list[str]]] = []  # (first, last line, indent, names, names called)
    try:
        cur: list[tokenize.TokenInfo] = []
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING):
                continue
            if tok.type == tokenize.ENDMARKER:
                break
            if tok.type == tokenize.NEWLINE:
                if cur:
                    logical.append((cur[0].start[0], tok.start[0], cur[0].start[1],
                                    [t.string for t in cur if t.type == tokenize.NAME],
                                    _names_called(cur)))
                cur = []
            else:
                cur.append(tok)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    lines = text.split("\n")
    owner: dict[int, str] = {}       # a line of a function's body (or header) -> that function's name
    defined_by: dict[int, str] = {}  # a function's header line -> the name it defines
    body_names: dict[str, set[str]] = defaultdict(set)
    reached: set[str] = set()
    declares: dict[int, set[str]] = defaultdict(set)  # a C declaration's first line, or its block's -> names declared
    decl_of: dict[int, int] = {}  # a line of a C declaration -> the key in `declares` it belongs to
    stack: list[tuple[int, str | None, int | None]] = []  # enclosing blocks: (indentation, function's name, C block)
    for lo, hi, col, names, called in logical:
        while stack and stack[-1][0] >= col:
            stack.pop()
        fn = next((n for _, n, _b in reversed(stack) if n), None)
        block = next((b for _, _n, b in reversed(stack) if b), None)
        if not fn and lo in narrowable:  # a C declaration: what it declares, by its own name
            words = [w for w in names if w not in _C_DECLARATION_WORDS]
            key = block or lo
            assigns = "=" in " ".join(lines[lo - 1:hi]).split("#")[0]
            declares[key].update(called[:1] if called else words[:1] if assigns else words[-1:])
            for n in range(lo, hi + 1):
                decl_of[n] = key
        header = _CYTHON_FUNCTION.match(lines[lo - 1]) or (
            names[:1] == ["cdef"] and "(" in " ".join(lines[lo - 1:hi]) and lines[hi - 1].rstrip().endswith(":"))
        name = None
        if header:
            code = " ".join(lines[lo - 1:hi])
            name = (re.findall(r"(\w+)\s*\(", code) or [None])[0]
        for n in range(lo, hi + 1):
            if fn:
                owner[n] = fn
            elif name:
                defined_by[n] = name
        if fn:
            body_names[fn].update(names)
        elif lo not in narrowable:  # runs at import (a def header's defaults too): what it names is reached
            reached.update(x for x in names if x != name)
        if lines[hi - 1].rstrip().endswith(":") or re.search(r":\s*(#.*)?$", lines[hi - 1]):
            stack.append((col, name if header else None, (block or lo) if (not fn and lo in narrowable) else None))
    todo = list(reached)
    while todo:
        for x in body_names.get(todo.pop(), ()):
            if x not in reached:
                reached.add(x)
                todo.append(x)
    for n in changed:
        if owner.get(n) in reached or defined_by.get(n) in reached:
            return True
        if n not in owner and n in decl_of and reached & declares[decl_of[n]]:  # a C declaration the import uses
            return True
    return False


def _includes(text: str) -> list[str] | None:
    """The files a Cython source `include`s (the string after an `include` at a line's start,
    however the line is continued). None if it can't be tokenized."""
    import io
    import tokenize

    out: list[str] = []
    try:
        toks = [t for t in tokenize.generate_tokens(io.StringIO(text).readline)
                if t.type not in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT)]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    for i, t in enumerate(toks[:-1]):
        if t.type == tokenize.NAME and t.string == "include" and (i == 0 or toks[i - 1].type == tokenize.NEWLINE) \
                and toks[i + 1].type == tokenize.STRING:
            out.append(toks[i + 1].string.strip("\"'"))
    return out


def _names_in_code(text: str) -> set[str] | None:
    """The names a Cython or Python file uses in its code -- not in its comments or strings, where a
    module's name may be an ordinary word ("histogram"). None if it can't be tokenized."""
    import io
    import tokenize

    try:
        return {t.string for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.NAME}
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None


def _changed_lines(old: str, new: str) -> tuple[set[int], set[int]]:
    """The lines a change touches on each side: (old's, new's). Blank and comment-only lines can
    change nothing and are left out -- not inside a string, where they are data."""
    import difflib

    a, b = old.split("\n"), new.split("\n")
    inert = re.compile(r"^\s*(#.*)?$")
    in_a, in_b = _string_lines(old), _string_lines(new)
    olds: set[int] = set()
    news: set[int] = set()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        olds |= {i + 1 for i in range(i1, i2) if i + 1 in in_a or not inert.match(a[i])}
        news |= {j + 1 for j in range(j1, j2) if j + 1 in in_b or not inert.match(b[j])}
    return olds, news


def _python_use_at_import(text: str, dotted: str, package_init: bool = False) -> tuple[str | None, set[str]]:
    """How a Python file that may import compiled module `dotted` uses it outside its function
    bodies -- at import: "bound" (no use beyond binding it inside functions), "passed" (a name of it
    named at import: a decorator, a default, an annotation, a module-level value, `__all__`, a
    re-export from a package's `__init__`), "called" (it runs at import) or "unknown" (unreadable,
    a `*` import, its name in a string: an `importlib` import). None: it doesn't import it. With
    the names it binds to the module's members, which other modules may import from it."""
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return "unknown", set()
    pkg, _, stem = dotted.rpartition(".")
    names: set[str] = set()
    member_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for a in node.names:
                if mod == dotted or mod.endswith("." + stem) or mod == stem:  # its members
                    if a.name == "*":
                        return "unknown", set()
                    names.add(a.asname or a.name)
                    member_names.add(a.asname or a.name)
                elif a.name == stem:  # `from pkg import _fast`
                    names.add(a.asname or a.name)
                    member_names.add(a.asname or a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == dotted or a.name.endswith("." + stem):
                    names.add(a.asname or a.name.split(".")[0])
                    member_names.add(a.asname or a.name.split(".")[0])
    for node in ast.walk(tree):  # `importlib.import_module("pkg._fast")`: a use no import names
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and (
                node.value in (stem, dotted) or node.value.endswith("." + stem)):
            return "unknown", set()
    if not names:
        return None, set()
    if package_init:
        return "passed", member_names  # re-exported by the package: whoever imports it isn't followed

    def root(e):
        while isinstance(e, (ast.Attribute, ast.Subscript, ast.Call)):
            e = e.func if isinstance(e, ast.Call) else e.value
        return e.id if isinstance(e, ast.Name) else None

    use = "bound"
    todo = list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            every = [*args.posonlyargs, *args.args, *args.kwonlyargs, *(a for a in (args.vararg, args.kwarg) if a)]
            todo.extend([*getattr(node, "decorator_list", []), *args.defaults, *(d for d in args.kw_defaults if d),
                         *(a.annotation for a in every if a.annotation),
                         *([node.returns] if getattr(node, "returns", None) else [])])
            continue
        if isinstance(node, ast.ClassDef):
            todo.extend(node.decorator_list + node.bases + node.keywords + node.body)
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and (root(sub.func) in names or any(
                    isinstance(n, ast.Name) and n.id in names for n in ast.walk(sub.func))):
                return "called", member_names  # `enet(1)`, `getattr(_fast, "enet")(1)`
            if isinstance(sub, ast.Name) and sub.id in names:
                use = "passed"
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in names:  # `__all__`
                use = "passed"
    return use, member_names


def _imported_from(path: str, names: set[str] | None, files: list[str], root) -> bool:
    """Whether another Python file imports one of `names` from module `path` (`from pkg.solver
    import enet`, `from pkg.solver import *`), or may reach it through the module (`import
    pkg.solver` / `from pkg import solver`, then `solver.enet`). `names` None: any import of the
    module at all. A file that can't be parsed: it may."""
    import ast

    stem = posixpath.splitext(posixpath.basename(path))[0]
    if stem == "__init__":
        stem = posixpath.basename(posixpath.dirname(path))
    for g in files:
        if g == path or not g.endswith(".py"):
            continue
        text = _read(root, g) or ""
        if stem not in text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return True
        aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == stem or mod.endswith("." + stem):
                    if names is None or any(a.name in names or a.name == "*" for a in node.names):
                        return True
                aliases |= {a.asname or a.name for a in node.names if a.name == stem}
            elif isinstance(node, ast.Import):
                aliases |= {a.asname or a.name.split(".")[0] for a in node.names
                            if a.name == stem or a.name.endswith("." + stem)}
        if aliases and (names is None or any(isinstance(n, ast.Attribute) and n.attr in names for n in ast.walk(tree))):
            return True
    return False


def _cython_users(graph, path: str, source_root, old_root, spans: dict[str, list[Span]],
                  project: str | None) -> list[Span] | None:
    """For a change to Cython module source `path` (`.pyx`) made only inside its functions' bodies:
    the Python code that runs the compiled module -- the functions calling into it, and every
    function of each file importing it -- to be selected for as if it had changed. None whenever
    that might miss a test, so the change takes the rules of a file nothing covers, as before: a change at import (anything
    outside a function body, on either side of the diff), the module used at import, another
    Cython source that may use it (any naming it: `cimport`, `include`), sources not listable."""
    if not _CYTHON_MODULE.search(path) or not is_storable_path(path):
        return None  # a .pxd or .pxi is compiled into whatever cimports or includes it; a name the graph can't hold has no users there
    old, new = _read(old_root, path), _read(source_root, path)
    if old is None or new is None:
        return None
    old_fn, new_fn = _function_lines(old), _function_lines(new)
    if old_fn is None or new_fn is None:
        return None
    olds, news = _changed_lines(old, new)
    if not (olds or news) or not olds <= old_fn or not news <= new_fn:
        return None
    if _changes_reached_at_import(old, olds) is not False or _changes_reached_at_import(new, news) is not False:
        return None  # what its import runs reaches what changed
    files = _source_files(source_root)
    if files is None:
        return None
    dotted = _CYTHON_SOURCE.sub("", path).replace("/", ".")
    stem = dotted.rsplit(".", 1)[-1]
    word = re.compile(rf"\b{re.escape(stem)}\b")
    bases = {posixpath.basename(path), posixpath.basename(path).removesuffix(".tp")}
    for f in files:
        if _CYTHON_SOURCE.search(f) and _CYTHON_SOURCE.sub("", f) != _CYTHON_SOURCE.sub("", path):
            text = _read(source_root, f) or ""
            if not word.search(text):
                continue
            names = _names_in_code(text)  # a `cimport` names it in code; an `include` by its file name
            included = _includes(text)
            if names is None or included is None or stem in names or any(
                    posixpath.basename(i) in bases for i in included):
                return None
    # the graph's name for it: the dotted path, less any folders above the package (src/)
    parts, mid = dotted.split("."), None
    for i in range(len(parts)):
        cand = "extern://python/" + ".".join(parts[i:])
        if graph.ro_query("MATCH (m:Entity {id: $id}) RETURN m.id", {"id": cand}).result_set:
            mid = cand
            break
    if mid is None:
        return None  # no Python code the graph knows imports it
    by_id = {s.id: s for ss in spans.values() for s in ss}
    users: dict[str, Span] = {}
    # Every Python file naming the module (whatever the import form, `getattr` too): its functions
    # are users. One that uses it at import, or passes it on from there, isn't followed: not narrowed.
    for f in files:
        if not f.endswith(".py"):
            continue
        src = _read(source_root, f) or ""
        if not word.search(src):
            continue
        use, members = _python_use_at_import(src, dotted, posixpath.basename(f) == "__init__.py")
        if use is None and stem not in (_names_in_code(src) or {stem}):
            continue  # the word in a comment or a string, not the module
        if use in ("called", "unknown") or (use == "passed" and not _tests_in_files(graph, spans, [f], None, project)):
            return None  # but a test file naming it at import (`parametrize`) hands it to its own tests
        if not spans.get(f) and use is not None:
            return None  # imports it but has no code selection can take as changed
        if members and _imported_from(f, members, files, source_root):
            return None  # a name it bound to it is imported from it in turn: not followed
        if use == "passed" and _imported_from(f, None, files, source_root):
            return None  # a test file handing it to a value another module may import
        users.update((s.id, s) for s in spans.get(f, ()))
    for cid, is_module in graph.ro_query(
            "MATCH (c:Entity)-[:CALLS]->(f:Entity) WHERE f.id = $id OR f.id STARTS WITH $prefix "
            "RETURN DISTINCT c.id, c:Module", {"id": mid, "prefix": mid + "::"}).result_set:
        if is_module:
            return None  # called at import
        if in_project(cid, project):
            if cid not in by_id:
                return None  # a caller selection can't take as changed code
            users[cid] = by_id[cid]
    return list(users.values()) or None


def _non_code_scope(path: str) -> str:
    """The folder whose tests a changed non-code file (config, build, data) can affect: its own,
    or for test data (`testdata/`, `data/`, `fixtures/`) the folder holding that."""
    parts = path.split("/")[:-1]
    while parts and parts[-1] in ("testdata", "data", "fixtures"):
        parts.pop()
    return "/".join(parts)


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _python_header_lines(text: str | None, keep_lambdas: bool = False) -> set[int]:
    """Lines of the headers of a Python file's module- and class-level functions: decorators, the `def` line and the rest of a
    signature spread over several lines, up to the line its body starts on. Python runs them where
    the function is defined (the default values, the annotations, the decorators), not when it is
    called. A one-line function's body is on its `def` line, which is not counted."""
    if not text:
        return set()
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    out: set[int] = set()
    for node in _import_time_functions(tree):
        if node.body:
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            body = node.body[0]  # a nested function's decorators are the body's, not the header's
            end = min([body.lineno] + [d.lineno for d in getattr(body, "decorator_list", ())])
            lines = set(range(first, end))
            if keep_lambdas:  # a lambda's (or generator's) body runs when called (`callback=lambda: ...`)
                for sub in (*node.decorator_list, node.args, *([node.returns] if node.returns else [])):
                    for lam in ast.walk(sub):
                        if isinstance(lam, (ast.Lambda, ast.GeneratorExp)):
                            lines -= set(range(lam.lineno, (lam.end_lineno or lam.lineno) + 1))
            out.update(lines)
    return out


# -- Python: a constant only functions read ------------------------------------------------------------
# A module-level `NAME = <value>` runs as the module loads. When the value is plain data -- literals, and
# the few calls of them that run no project code and can't fail once checked here (`re.compile("...")`,
# `frozenset({...})`) -- and only function bodies of its own module read the name, what a change to it
# does is what those functions now do: they changed. The tests of those functions are the ones that can
# see it (and every rule for a changed function applies to them: code run once per process, a cache).
_PURE_BUILTINS = {"frozenset": frozenset, "tuple": tuple, "set": set, "list": list}
_DYNAMIC_NAMESPACE = {"globals", "vars", "locals", "eval", "exec", "__annotations__", "__import__", "dir"}
# What a function run as modules load may call and still change nothing outside itself: builtins and
# library calls that only read, and methods that only read (on an object of unknown type, by convention).
_SAFE_BUILTINS = {"len", "str", "int", "float", "bool", "bytes", "list", "dict", "set", "tuple", "frozenset",
                  "sorted", "isinstance", "issubclass", "min", "max", "sum", "any", "all", "enumerate", "zip",
                  "range", "repr", "abs", "round", "hash", "reversed", "type", "callable", "hasattr", "format"}
_SAFE_DOTTED = {"os.environ.get", "os.getenv", "os.fspath", "os.getcwd", "shutil.which", "sys.intern",
                "re.compile", "re.match", "re.search", "re.fullmatch", "re.escape", "re.sub", "re.split",
                "re.findall", "re.finditer"}
# (a function of the module itself, one name past the prefix: `os.path.isfile`, not `os.path.os.remove`)
_SAFE_DOTTED_PREFIXES = ("os.path.", "posixpath.", "ntpath.")
# Read-only probes (#1414's kind): what a `skipif` condition asks of the machine.
_SAFE_DOTTED |= {"os.access", "sys.getfilesystemencoding"} | {
    "platform." + f for f in ("system", "machine", "release", "version", "platform", "python_version",
                              "python_implementation", "mac_ver", "node", "processor", "architecture", "uname")}
# The standard modules those names are called through: trusted only when the module imports them under
# their own name and binds that name nowhere else (`subprocess = fake` is not the library).
_STD_ROOTS = {"os", "shutil", "sys", "re", "posixpath", "ntpath", "platform", "importlib", "subprocess"}
# A program run as a probe: its output captured, no shell, and either a fixed read-only command or any
# program asked only for its version.
# command -> what may follow it: names (no leading `-`) and these flags (`go env -w` writes: not a probe)
_PROBE_COMMANDS = {("rustup", "which"): (True, set()), ("go", "env"): (True, {"-json"}), ("go", "version"): (False, set()),
                   ("git", "--version"): (False, set()), ("uname",): (False, {"-s", "-m", "-r", "-a", "-p", "-n"}),
                   ("which",): (True, set()), ("xcrun", "--find"): (True, set()), ("xcode-select", "-p"): (False, set())}
_VERSION_FLAGS = {"--version", "-version", "-V", "--help"}  # (not `-h`: an option to bash)
# what a probe's subprocess call may pass: no `executable`, `preexec_fn`, `shell`, `input`, ...
_PROBE_KEYWORDS = {"capture_output", "text", "universal_newlines", "encoding", "errors", "timeout", "check", "cwd",
                   "env", "stdout", "stderr", "stdin", "shell"}
_READ_METHODS = {"strip", "lstrip", "rstrip", "split", "rsplit", "join", "startswith", "endswith", "lower",
                 "upper", "format", "partition", "rpartition", "splitlines", "keys", "values",
                 "items", "copy", "count", "index", "find", "rfind", "casefold", "removeprefix", "removesuffix",
                 "isdigit", "isidentifier", "encode", "decode", "match", "search", "fullmatch", "group", "groups"}
_FRESH_CALLS = {"list", "dict", "set", "tuple", "frozenset", "sorted", "str"}


def _plain_binding(st) -> set[str]:
    """The names a top-level `NAME = value` (or annotated) binds, with the names whose values it may
    share (`ALIAS = HINTS`: what changes one, readers of the other see); empty when it is anything else
    -- a value computed by a call, an augmented assignment, an attribute or subscript target."""
    import ast

    if not isinstance(st, (ast.Assign, ast.AnnAssign)):
        return set()
    targets = st.targets if isinstance(st, ast.Assign) else [st.target]
    if not all(isinstance(t, ast.Name) for t in targets) or any(
            isinstance(x, (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)) for x in ast.walk(st)):
        return set()
    shared = {x.id for x in ast.walk(st.value) if isinstance(x, ast.Name)} if st.value is not None else set()
    return {t.id for t in targets} | shared


def _imports_of(st) -> list[tuple]:
    """What an import statement binds: (name, the module or the object it is), in order."""
    module = "." * (getattr(st, "level", 0) or 0) + (getattr(st, "module", None) or "")
    return [((a.asname or a.name).split(".")[0], module, a.name, a.asname) for a in st.names]


def _runs_code(e) -> bool:
    """Whether evaluating an expression calls anything by its look (an operator or an attribute may, too:
    not seen, as in _plain_binding)."""
    import ast
    return any(isinstance(n, (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)) for n in ast.walk(e))


_STANDARD_DECORATORS = {"staticmethod", "classmethod", "property", "dataclass"}


def _load_time_dump(st, binds: dict[str, list]) -> str:
    """A statement as it runs when its file loads: without the bodies of its functions and of its class's
    methods (a changed one is a changed function), unless a decorator of the project's may read them. (A base
    may, too: not seen, or every class with one would change with each of its methods.)"""
    import ast
    import copy

    def bare(n):
        if any(ast.unparse(d) not in _STANDARD_DECORATORS or None in binds.get(ast.unparse(d), ()) for d in getattr(n, "decorator_list", ())):
            return n
        n = copy.copy(n)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            n.body = []
        elif isinstance(n, ast.ClassDef):
            n.body = [bare(b) for b in n.body]
        return n
    return ast.dump(bare(st))


def _plain_class(c, tree) -> bool:
    """Whether nothing may read a class's methods as the class is made: no base, no metaclass, no decorator
    but the standard library's `@dataclass` (which looks for the special methods only)."""
    import ast
    if c.keywords or c.bases or [ast.unparse(d) for d in c.decorator_list] not in ([], ["dataclass"]):
        return False
    return not c.decorator_list or _binds(tree).get("dataclass") == [("dataclass", "dataclasses", "dataclass", None)]


@lru_cache(maxsize=4)  # (by the tree itself: one per file)
def _binds(tree) -> dict[str, list]:
    """What a file binds each name to, in any scope: an import (_imports_of), or None for anything else.
    Under `*`: a star import."""
    import ast
    out: dict[str, list] = defaultdict(list)
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for i in _imports_of(n):
                out[i[0]].append(i)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[n.name].append(None)
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            out[n.id].append(None)
    return out


def _methods_changed(new, old, tree) -> set[str] | None:
    """The methods of a class of `tree` whose header differs between its two sides, or that one side
    lacks. None when anything else of the class differs, a special method does (`__enter__`: called by no
    name), a changed header calls something, or code may read the methods otherwise: as the class is made
    (_plain_class, a method's own decorator), or by a name it computes (`getattr(self, "visit_" + kind)`)."""
    import ast

    def rest(c) -> list[str]:  # (with the place of a method whose name another statement binds)
        other = {x.id for b in c.body if not isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) for x in ast.walk(b) if isinstance(x, ast.Name)}
        return [b.name if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) else ast.dump(b)
                for b in (*c.decorator_list, *getattr(c, "type_params", ()), *c.body)
                if not isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) or b.name in other]

    def headers(c) -> dict[str, list]:
        out: dict[str, list] = defaultdict(list)
        for m in c.body:
            if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parts = [m.args, *([m.returns] if m.returns else []), *getattr(m, "type_params", ())]
                # (`_load_time_dump`: with its body, when a decorator of the project's may read it)
                out[m.name].append(([_load_time_dump(m, binds), *(ast.dump(e) for e in parts)], [ast.unparse(d) for d in m.decorator_list], any(map(_runs_code, parts))))
        return out
    binds = _binds(tree)
    if old is None or not _plain_class(new, tree) or old.bases or old.keywords or rest(new) != rest(old):
        return None
    if "*" in binds or any(
            isinstance(n, ast.Name) and n.id in ("dir", "vars", "getmembers") or isinstance(n, ast.Attribute) and n.attr == "getmembers"
            or isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) in ("getattr", "hasattr")
            and not (len(n.args) > 1 and isinstance(n.args[1], ast.Constant)) for n in ast.walk(tree)):
        return None
    a, b = headers(new), headers(old)
    names = {m for m in a.keys() | b.keys() if a.get(m) != b.get(m)}
    standard = {"staticmethod", "classmethod", "property"} - binds.keys()
    if any(m.startswith("__") for m in names) or any(
            h[2] or not standard.issuperset(h[1]) for m in names for h in (*a.get(m, ()), *b.get(m, ()))):
        return None
    return names


def _readers_of_change(tree, old_text: str | None, lines: set[int], file_spans) -> list[Span]:
    """The functions (`file_spans`) of a Python file that may read what changed outside them, on `lines`:
    those naming what the changed statements bind (a name an import gained, an assignment, a method of
    another header), and those whose header (a decorator, a default) the change touches. Every function when a changed statement binds nothing knowable (a
    call run at load, a removal) or the file doesn't parse."""
    import ast

    names: set[str] = set()
    headers: set[tuple[str, int]] = set()
    try:
        old_tree = ast.parse(old_text) if old_text is not None else None
    except (SyntaxError, ValueError):
        return list(file_spans)
    sides_of = [t.body if t is not None else [] for t in (tree, old_tree)]
    # (a name an import line keeps, beside one added to it, is what it was: its imports, in order, are the
    # same, and all at the head of the file, before any code reads one)
    imported: list[dict[str, list]] = [defaultdict(list), defaultdict(list)]
    for binds, body in zip(imported, sides_of, strict=True):
        head = not any(isinstance(st, ast.ImportFrom) and st.names[0].name == "*" for st in body)  # (which may bind any name)
        for st in body:
            if isinstance(st, (ast.Import, ast.ImportFrom)):
                for i in _imports_of(st):
                    binds[i[0]].append(i if head else (i, binds is imported[0]))  # (further down: never the same)
            else:
                head = head and isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)
    was = {st.name: st for st in sides_of[1] if isinstance(st, ast.ClassDef)}
    read_methods: set[str] = set()  # the classes of which only methods changed
    for st in tree.body:  # (every line of code is some top-level statement's)
        first = min([st.lineno] + [d.lineno for d in getattr(st, "decorator_list", ())])
        if not lines & set(range(first, (st.end_lineno or st.lineno) + 1)):
            continue
        if isinstance(st, (ast.Import, ast.ImportFrom)):
            names |= {i[0] for i in _imports_of(st) if imported[0][i[0]] != imported[1][i[0]]}
            if any(a.name == "*" for a in st.names):
                return list(file_spans)
        elif bound := _plain_binding(st):
            # (not a value computed by calls, which may change what else it touches: `X = HINTS.append(...)`;
            # nor an augmented one, which may change a value another name holds: `ALIAS += [...]`)
            names |= bound
        elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            headers.add((st.name, st.lineno))
            names.add(st.name)  # (what calls it, or reads it, sees the new header)
        elif isinstance(st, ast.ClassDef) and (methods := _methods_changed(st, was.get(st.name), tree)) is not None:
            names |= methods | {st.name}  # (what is given the class may read them)
            read_methods.add(st.name)
            headers |= {(m.name, m.lineno) for m in st.body if getattr(m, "name", None) in methods}
        else:  # (a class body -- its methods read what it binds through `self` --, a call run at load)
            return list(file_spans)
    # what the old side bound there and binds no more, or bound to something else (`HINT = os.sep`
    # renamed `HINT_TEXT = os.sep`: what still reads `HINT` fails), by the same rules
    if old_tree is not None:
        file_binds = _binds(tree)
        kept = {_load_time_dump(st, file_binds) for st in tree.body}
        defined = {st.name for st in tree.body if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for st in old_tree.body:
            if _load_time_dump(st, file_binds) in kept or getattr(st, "name", None) in read_methods:
                continue
            if isinstance(st, (ast.Import, ast.ImportFrom)):
                names |= {i[0] for i in _imports_of(st) if imported[0][i[0]] != imported[1][i[0]]}
                if any(a.name == "*" for a in st.names):
                    return list(file_spans)
            elif bound := _plain_binding(st):
                names |= bound
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if st.name not in defined:
                    names.add(st.name)  # (gone: what reads it fails; changed: the new side's rules)
            else:  # (a call run at load that runs no more: `UNUSED = HINTS.append(...)` taken out)
                return list(file_spans)
    # what else may pass those names on: module-level code reading them (`ALIAS = HINT`, a default),
    # or the namespace reached as a whole (`globals()["HINT"]`)
    in_body = {id(x) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               for b in n.body for x in ast.walk(b)}
    # (an annotation passes a name on to its function only -- and to the class holding it --, unless it calls
    # something, names what is gone (it fails), or a decorator or what makes the class may read it)
    gone = names - _binds(tree).keys()
    held = {id(m): c for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for m in c.body}
    notes: list[tuple[set[str], set[str]]] = []  # (what an annotation names, what it passes that on to)
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.decorator_list and (
                id(n) not in held or _plain_class(held[id(n)], tree)):
            for e in (n.returns, *(a.annotation for a in ast.walk(n.args) if isinstance(a, ast.arg))):
                if e is None or _runs_code(e):
                    continue
                read = {w for x in ast.walk(e) for w in ([x.id] if isinstance(x, ast.Name) else [x.attr] if isinstance(x, ast.Attribute)
                        else re.findall(r"\w+", x.value) if isinstance(x, ast.Constant) and isinstance(x.value, str) else [])}
                if not read & gone:
                    in_body |= {id(x) for x in ast.walk(e)}
                    notes.append((read, {n.name} | ({held[id(n)].name} if id(n) in held else set())))
    while more := {w for read, to in notes if read & names for w in to} - names:
        names |= more
    for x in ast.walk(tree):
        if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load) and id(x) not in in_body and (
                x.id in names or x.id in _DYNAMIC_NAMESPACE):
            return list(file_spans)
        if id(x) not in in_body and isinstance(x, ast.Attribute) and x.attr in names:
            return list(file_spans)
        if isinstance(x, ast.Name) and x.id in _DYNAMIC_NAMESPACE or isinstance(x, ast.Attribute) and (
                x.attr in ("__dict__", "__annotations__") or x.attr == "modules" and isinstance(x.value, ast.Name) and x.value.id == "sys"):
            return list(file_spans)
        if isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value in names:
            return list(file_spans)  # (`getattr(module, "HINT")`, `__all__`)
    readers = []
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for sp in file_spans:
        node = next((n for n in nodes if n.name == sp.name.rsplit(".", 1)[-1]
                     and sp.lo <= n.lineno <= sp.hi), None)
        if node is None:
            readers.append(sp)  # (not found: kept)
        elif (node.name, node.lineno) in headers or any(
                (isinstance(x, ast.Name) and x.id in names) or (isinstance(x, ast.Attribute) and x.attr in names)
                for x in ast.walk(node)):
            readers.append(sp)
    return readers


def _std_roots(tree) -> set[str]:
    """The standard modules (_STD_ROOTS) a module imports under their own name and binds nothing else to:
    the names through which a call is the library's."""
    import ast

    imported, other, alias_of, reached = set(), set(), {}, set()
    attr_bases = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and id(n) not in attr_bases:
            other.add(n.id)  # (passed on as a value: `runner = subprocess`, then `runner.run = writer`)
            reached.add(n.id)
        if isinstance(n, ast.Import):
            for a in n.names:
                top = a.name.split(".")[0]
                if a.asname is None and top in _STD_ROOTS and n in tree.body:
                    imported.add(top)
                else:
                    other.add(a.asname or top)
                    if top in _STD_ROOTS:
                        alias_of[a.asname or top] = top
        elif isinstance(n, ast.ImportFrom):
            if any(a.name == "*" for a in n.names):
                return set()  # (what a star import binds isn't known)
            other |= {a.asname or a.name for a in n.names}
            top = (n.module or "").split(".")[0]
            if not n.level and top in _STD_ROOTS:
                alias_of.update((a.asname or a.name, top) for a in n.names)  # (`from os import path`)
        elif isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(n.ctx, (ast.Store, ast.Del)):
            x = n
            while isinstance(x, (ast.Attribute, ast.Subscript)):
                x = x.value
            if isinstance(x, ast.Name):
                other.add(x.id)  # (`os.access = os.rename`: patched, no longer the library)
                reached.add(x.id)
        elif isinstance(n, ast.Call) and n.args and (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(
                n.func, "id", "")) in ("patch", "setattr", "delattr", "object", "dict"):
            # (`mock.patch("os.access", writer).start()`, `patch.object(os.path, "isfile", writer)`)
            target = n.args[0]
            while isinstance(target, (ast.Attribute, ast.Subscript)):
                target = target.value
            if isinstance(target, ast.Name):
                other.add(target.id)
            elif isinstance(target, ast.Constant) and isinstance(target.value, str):
                other.add(target.value.split(".")[0])
        elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            other.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            other.add(n.rest)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            other.add(n.name)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            other.add(n.name)
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            other.add(n.id)
        elif isinstance(n, ast.arg):
            other.add(n.arg)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            other |= set(n.names)
    # a module reached through another name (`from os import path; path.exists = writer`) is the same
    # object: patching or passing on the alias patches the library under its own name too
    other |= {alias_of[a] for a in reached if a in alias_of}
    return imported - other


def _probe_run(call, trusted: set[str]) -> bool:
    """Whether a `subprocess.run` / `subprocess.check_output` call is a read-only probe: no shell, its
    output captured (`capture_output=True`, or stdout and stderr to PIPE/DEVNULL; check_output captures
    stdout), no `input`, and an argv literal that is a fixed read-only command (_PROBE_COMMANDS) or any
    program asked only for its version (`[*cmd, "--version"]`)."""
    import ast

    kw = {k.arg: k.value for k in call.keywords if k.arg}
    if any(k.arg is None or k.arg not in _PROBE_KEYWORDS for k in call.keywords) or "stdin" in kw and not (
            isinstance(kw["stdin"], ast.Attribute) and kw["stdin"].attr == "DEVNULL") or len(call.args) > 1:
        return False
    if "shell" in kw and not (isinstance(kw["shell"], ast.Constant) and kw["shell"].value is False):
        return False

    def pipe(v) -> bool:
        return isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name) and v.value.id == "subprocess" \
            and v.attr in ("PIPE", "DEVNULL", "STDOUT")

    name = call.func.attr
    captured = (isinstance(kw.get("capture_output"), ast.Constant) and kw["capture_output"].value is True) or (
        (name == "check_output" or pipe(kw.get("stdout"))) and pipe(kw.get("stderr")))
    if name == "check_output" and "stderr" not in kw:
        captured = True  # (stderr inherited: the probe's message reaches the log, nothing else)
    argv = call.args[0] if call.args else kw.get("args")
    if not captured or not isinstance(argv, (ast.List, ast.Tuple)) or not argv.elts:
        return False
    words = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None for e in argv.elts]
    if all(w is not None for w in words):
        for c, (names, flags) in _PROBE_COMMANDS.items():
            if tuple(words[:len(c)]) == c and all(
                    w in flags or (names and not w.startswith("-")) for w in words[len(c):]):
                return True
        return len(words) == 2 and words[1] in _VERSION_FLAGS
    # a program not written here (`[*cmd, "--version"]`, `[tool, "-V"]`): one element, asked only its version
    # (more, or a list spread into it, could hold a script and its arguments)
    return len(argv.elts) == 2 and words[1] in _VERSION_FLAGS and (
        isinstance(argv.elts[0], (ast.Name, ast.Subscript)) or (
            isinstance(argv.elts[0], ast.Starred) and isinstance(argv.elts[0].value, ast.Name)))


def _changes_nothing(fn, project_calls: set[str], trusted: set[str] | None = None) -> bool:
    """Whether a function's own body provably changes no state outside itself (what it did as modules
    loaded is then only what it returned): no `global`/`nonlocal`; an attribute or item assigned,
    deleted or changed in place only on an object it made itself (`out = []`, not `out = registry.VALUES`
    nor a parameter); every call one of _SAFE_BUILTINS / _SAFE_DOTTED, a read-only method
    (_READ_METHODS), a method of an object it made, or one named in `project_calls` (the project's
    functions it calls: the caller checks those). An exception built to be raised is no change.
    `trusted`: the standard modules the file binds to their own names only (_std_roots) -- a library
    call through any other name is unknown; None trusts the names as written."""
    import ast

    def fresh(v) -> bool:
        return isinstance(v, (ast.List, ast.Dict, ast.Set, ast.Tuple, ast.ListComp, ast.DictComp, ast.SetComp,
                              ast.GeneratorExp, ast.Constant, ast.JoinedStr)) or (
            isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in _FRESH_CALLS)

    binds: dict[str, bool] = {}  # name -> every binding of it in the function is a new object
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                for x in ast.walk(t):
                    if isinstance(x, ast.Name):
                        binds[x.id] = binds.get(x.id, True) and fresh(n.value) and isinstance(t, ast.Name)
        elif isinstance(n, (ast.AnnAssign, ast.AugAssign)) and isinstance(n.target, ast.Name):
            binds[n.target.id] = binds.get(n.target.id, True) and isinstance(n, ast.AnnAssign) and \
                n.value is not None and fresh(n.value)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in binds:
            binds[n.id] = False  # (a loop target, `with ... as`, a walrus: what it names isn't its own)
    for a in ast.walk(fn.args):
        if isinstance(a, ast.arg):
            binds[a.arg] = False
    own = {k for k, v in binds.items() if v}

    def root(x):
        while isinstance(x, (ast.Attribute, ast.Subscript)):
            x = x.value
        return x.id if isinstance(x, ast.Name) else None

    def dotted(x) -> str:
        parts = []
        while isinstance(x, ast.Attribute):
            parts.append(x.attr)
            x = x.value
        return ".".join([x.id] + parts[::-1]) if isinstance(x, ast.Name) else ""

    # (the exception a `raise` builds: its own call, not what its arguments call)
    raised = {id(r.exc) for r in ast.walk(fn) if isinstance(r, ast.Raise) and isinstance(r.exc, ast.Call)}

    def owned(x) -> bool:  # (the object itself it made -- not one it holds: `out[0]` of `out = [shared]`)
        return isinstance(x, ast.Name) and x.id in own

    for n in ast.walk(fn):
        if isinstance(n, (ast.Global, ast.Nonlocal, ast.Import, ast.ImportFrom)):
            return False  # (an import runs a module's load-time code)
        if isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(n.ctx, (ast.Store, ast.Del)) \
                and not owned(n.value):
            return False
        if not isinstance(n, ast.Call) or id(n) in raised:
            continue
        f = n.func
        if isinstance(f, ast.Name):
            if f.id == "open":  # (to read: no mode, or a literal one that writes nothing)
                mode = n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "mode"), None)
                if mode is not None and not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)
                                             and not set(mode.value) & set("wax+")):
                    return False
            elif f.id not in _SAFE_BUILTINS and f.id not in project_calls:
                return False
        elif isinstance(f, ast.Attribute):
            name = dotted(f)
            std = trusted is None or name.split(".")[0] in trusted
            if std and name in ("subprocess.run", "subprocess.check_output"):
                if _probe_run(n, trusted or set()):
                    continue
                return False
            if std and name == "importlib.util.find_spec":  # (a top-level name: a dotted one imports its parent)
                if n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str) \
                        and "." not in n.args[0].value and len(n.args) == 1 and not n.keywords:
                    continue
                return False
            if not std and name.split(".")[0] in _STD_ROOTS:
                return False  # (a standard module patched here: `os.path.join = writer`, not str.join)
            prefixed = any(name.startswith(p) and "." not in name[len(p):] for p in _SAFE_DOTTED_PREFIXES)
            if (std and (name in _SAFE_DOTTED or prefixed) or f.attr in _READ_METHODS
                    or f.attr in project_calls or owned(f.value)
                    or (f.attr == "get" and n.args and isinstance(n.args[0], ast.Constant)  # a mapping's key
                        and isinstance(n.args[0].value, str))
                    or isinstance(f.value, (ast.Constant, ast.JoinedStr))):
                continue
            return False
        else:
            return False
    return True


def _pure_value(node, re_names: set[str], bound: set[str]):
    """The value of a module-level assignment's right-hand side made only of literals and of calls
    that run nothing but the standard library's pure builtins on them -- evaluated here, so one that
    would fail as the module loads (a bad regular expression) is not plain data. Raises ValueError
    for anything else. `re_names`: the module's names for `re`; `bound`: the names it binds itself (a
    builtin it shadows is no builtin)."""
    import ast

    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        items = [_pure_value(e, re_names, bound) for e in node.elts]
        return tuple(items) if isinstance(node, ast.Tuple) else list(items) if isinstance(node, ast.List) else set(items)
    if isinstance(node, ast.Dict) and None not in node.keys:
        return {_pure_value(k, re_names, bound): _pure_value(v, re_names, bound) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd, ast.Not, ast.Invert)):
        operand = _pure_value(node.operand, re_names, bound)
        if not isinstance(operand, (int, float, complex, bool)):
            raise ValueError("not a number")
        return {ast.USub: lambda v: -v, ast.UAdd: lambda v: +v, ast.Not: lambda v: not v,
                ast.Invert: lambda v: ~v}[type(node.op)](operand)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
        # (`"a" + "b"`, flags `re.I | re.M`, `{1} | {2}`: never larger than what the text holds)
        left, right = _pure_value(node.left, re_names, bound), _pure_value(node.right, re_names, bound)
        return left + right if isinstance(node.op, ast.Add) else left | right
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in re_names
            and node.attr.isupper() and isinstance(getattr(re, node.attr, None), int)):
        return getattr(re, node.attr)  # a flag, `re.VERBOSE`
    if isinstance(node, ast.Call) and not any(isinstance(a, ast.Starred) for a in node.args):
        args = [_pure_value(a, re_names, bound) for a in node.args]
        kwargs = {k.arg: _pure_value(k.value, re_names, bound) for k in node.keywords if k.arg}
        if len(kwargs) != len(node.keywords):
            raise ValueError("** arguments")
        f = node.func
        if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in re_names
                and f.attr == "compile" and 1 <= len(args) + len(kwargs) <= 2 and set(kwargs) <= {"flags"}
                and isinstance(args[0] if args else None, (str, bytes))):
            try:
                return re.compile(*args, **kwargs)
            except (re.error, TypeError, ValueError, OverflowError) as e:
                raise ValueError("fails as the module loads") from e
        if (isinstance(f, ast.Name) and f.id in _PURE_BUILTINS and f.id not in bound and len(args) <= 1
                and not kwargs):
            try:
                return _PURE_BUILTINS[f.id](*args)
            except TypeError as e:  # (an unhashable member of a frozenset)
                raise ValueError("fails as the module loads") from e
    raise ValueError(f"not plain data: {type(node).__name__}")


class _PythonLayout:
    """Where a Python file's lines are, for a change to its module-level code: `pure` maps each line of
    a top-level assignment of plain data (_pure_value) to the names it binds; `in_def`, the lines of
    every function (its header and body, at any depth, methods too). None from `of` for a file that
    doesn't parse."""

    def __init__(self, tree, pure: dict[int, frozenset[str]], in_def: set[int], own: set[int]):
        self.tree, self.pure, self.in_def = tree, pure, in_def
        self.own = own  # (the ids of the Name nodes those assignments bind)

    @staticmethod
    def of(text: str | None) -> "_PythonLayout | None":
        import ast

        if text is None:
            return None
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return None
        # (`import re` at the top level, the name never rebound)
        re_names = {a.asname or "re" for st in tree.body if isinstance(st, ast.Import) for a in st.names if a.name == "re"}
        bound: set[str] = set()
        star = False
        for node in ast.walk(tree):  # (any name bound anywhere at module level, or a function's own)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    star |= a.name == "*"
                    if not (isinstance(node, ast.Import) and a.name == "re" and node in tree.body):
                        bound.add(a.asname or a.name.split(".")[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                bound.add(node.id)
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:  # `case frozenset:`
                bound.add(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                bound.add(node.rest)
            elif isinstance(node, ast.ExceptHandler) and node.name:  # `except E as set:`
                bound.add(node.name)
        re_names -= bound
        if any(isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del)) and isinstance(n.value, ast.Name)
               and n.value.id in re_names for n in ast.walk(tree)):
            re_names = set()  # (`re.compile = ...`: no longer the library's)
        if star:  # what a star import binds isn't known: no name is the builtin, nor `re`
            bound |= set(_PURE_BUILTINS)
            re_names = set()
        per_line: dict[int, int] = {}  # (statements sharing a line: `C = 1; assert C`)
        for st in tree.body:
            for ln in range(st.lineno, (st.end_lineno or st.lineno) + 1):
                per_line[ln] = per_line.get(ln, 0) + 1
        pure: dict[int, frozenset[str]] = {}
        own: set[int] = set()
        for st in tree.body:
            if any(per_line[ln] > 1 for ln in range(st.lineno, (st.end_lineno or st.lineno) + 1)):
                continue
            # (an annotated one changes `__annotations__` too, which code may read without naming it)
            if isinstance(st, ast.Assign) and all(isinstance(t, ast.Name) for t in st.targets):
                targets = list(st.targets)
            else:
                continue
            try:
                _pure_value(st.value, re_names, bound)
            except (ValueError, TypeError, ArithmeticError, RecursionError, MemoryError):
                continue
            own.update(id(t) for t in targets)
            for ln in range(st.lineno, (st.end_lineno or st.lineno) + 1):
                pure[ln] = frozenset(t.id for t in targets)
        in_def: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                in_def.update(range(first, (node.end_lineno or node.lineno) + 1))
        return _PythonLayout(tree, pure, in_def, own)

    def readers(self, names: set[str]) -> list[int] | None:
        """The lines in function bodies reading or rebinding `names`; None when anything else may read
        them: code outside every function body (another module-level statement, a class body, a
        function's header -- its defaults and decorators run at load), a string naming one (`__all__`,
        `getattr(module, "NAME")`), an import or definition binding one, or the module's namespace
        reached as a whole (`globals()`, `vars()`, `sys.modules`, a module `__getattr__`)."""
        import ast

        literal_imports = {id(c.func) for c in ast.walk(self.tree) if isinstance(c, ast.Call)
                           and isinstance(c.func, ast.Name) and c.func.id == "__import__" and c.args
                           and isinstance(c.args[0], ast.Constant) and isinstance(c.args[0].value, str)}
        in_body: set[int] = set()  # (the nodes of function bodies: not a header's, run at load)
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                in_body.update(id(x) for st in node.body for x in ast.walk(st))
                if node.name in names or node.name == "__getattr__" and node in self.tree.body:
                    return None
            elif isinstance(node, ast.ClassDef) and node.name in names:
                return None
            elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                    (a.asname or a.name.split(".")[0]) in names for a in node.names):
                return None
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in names:
                return None
            elif isinstance(node, ast.Name) and node.id in _DYNAMIC_NAMESPACE and not (
                    node.id == "__import__" and id(node) in literal_imports):
                return None  # (`__import__("re")` reaches another module, not this one's names)
            elif isinstance(node, ast.Attribute) and (node.attr == "__dict__" or node.attr in names or (
                    node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id == "sys")):
                return None  # (`lib.NAME`: the module may read its own constant through itself)
        lines: set[int] = set()
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Name) or node.id not in names:
                continue
            if id(node) in self.own:
                continue  # its own assignment
            if id(node) not in in_body:
                return None
            lines.add(node.lineno)
        return sorted(lines)


def _import_time_functions(tree, qualified: bool = False):
    """The functions of a module or a class body (at any depth of blocks: `if TYPE_CHECKING:`,
    try, match, ...): those whose headers run at import. A function defined inside another runs
    its header when that one is called -- at import, if it is called then. `qualified`: (its
    qualified name, `Class.method`, the function) instead."""
    import ast

    todo = [("", n) for n in tree.body]
    while todo:
        prefix, node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield (prefix + node.name, node) if qualified else node
            continue
        # a class body, and a block at module or class level
        inner = prefix + node.name + "." if isinstance(node, ast.ClassDef) else prefix
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                todo.append((inner, child))
            elif isinstance(child, (ast.excepthandler, ast.match_case)):
                todo += [(inner, c) for c in child.body]


def _python_definitions(text: str | None) -> dict[str, list[tuple[tuple, list[int]]]] | None:
    """{a module- or class-level function's qualified name: [(what its header evaluates at import,
    the lines of its header)]} -- a list, as two branches of an `if` may define one name. What a
    header evaluates: its decorators, and the default values and annotations that can do anything
    at import -- not a literal (`2`, `None`, `"Foo"`, `(1, 2)`), which can neither fail nor reach
    other code, unless a decorator may read the signature (pydantic, typer, FastAPI): a decorated
    function's whole signature counts, each parameter with its default and annotation. Under `from __future__ import
    annotations` an undecorated function's annotations are strings nothing evaluates. Compared as
    source with comments dropped (`ast.unparse`). The header's lines: its decorators to the line
    of its body's first statement, that one included. None if the text doesn't parse."""
    if text is None:
        return None
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    lazy = any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
               and any(a.name == "annotations" for a in n.names) for n in tree.body)

    def counts(e) -> bool:
        if any(isinstance(n, ast.Call) for n in ast.walk(e)):  # literal_eval takes `set()` unresolved
            return True
        try:
            ast.literal_eval(e)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return True
        return False

    out: dict[str, list[tuple[tuple, list[int]]]] = defaultdict(list)
    for qualname, fn in _import_time_functions(tree, qualified=True):
        a = fn.args
        if fn.decorator_list:  # what the decorators get: the whole signature, parameters bound
            what = (*(("decorator", ast.unparse(d)) for d in fn.decorator_list), ("signature", ast.unparse(a)),
                    *([("returns", ast.unparse(fn.returns))] if fn.returns is not None else []))
        else:
            evaluated = [("default", d) for d in (*a.defaults, *a.kw_defaults) if d is not None]
            if not lazy:
                params = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
                evaluated += [("annotation", p.annotation) for p in params if p is not None and p.annotation is not None]
                evaluated += [("returns", fn.returns)] if fn.returns is not None else []
            what = tuple((role, ast.unparse(e)) for role, e in evaluated if counts(e))
        first = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
        body = fn.body[0]
        end = min([body.lineno] + [d.lineno for d in getattr(body, "decorator_list", ())])
        # (through the body's first line: a signature may end on it, `x=1): return x`; the
        # fingerprint, not the line, tells a body edit there)
        out[qualname].append((what, list(range(first, end + 1))))
    for defs in out.values():
        defs.sort(key=lambda d: d[1][0])  # in source order: the k-th definition of a name is matched to the k-th
    return out


def _definition_change(path: str, ranges: list[tuple[int, int]], source_root, old_root,
                       skip: set[int] = frozenset()) -> int | None:
    """The first changed line (new side) of a Python function header whose code evaluated at import
    (_python_definitions) differs from before: a decorator, a default value or an annotation edited,
    added or removed, or a new function's. A header the ranges touch whose evaluated code is the
    same (a renamed parameter, a literal default, a comment, the line before a deletion) is the
    function's own change. Without the old side, any touched header that evaluates code counts.
    `skip`: lines of new definitions that are their own (`_new_test_definitions`). None if there is
    no such change, or no text to tell."""
    if not path.endswith(".py") or source_root is None:
        return None
    new = _python_definitions(_read(source_root, path))
    if new is None:
        return None
    old = _python_definitions(_read(old_root, path)) if old_root is not None else None
    found: list[int] = []
    for qualname, defs in new.items():
        before = (old or {}).get(qualname)
        for k, (what, lines) in enumerate(defs):
            touched = [ln for ln in lines if any(lo <= ln <= hi for lo, hi in ranges) and ln not in skip]
            if not touched:
                continue
            if before is None:
                changed = bool(what)  # nothing to compare with: all it evaluates is new
            elif len(before) != len(defs):  # no sure match: what it evaluates now, or did before
                changed = bool(what) or any(w for w, _ in before)
            else:
                changed = what != before[k][0]
            if changed:
                found.append(touched[0])
    # a function gone (deleted or renamed) whose header evaluated code: a registration it made at
    # import is gone too. Its range is where it was (code_changes: the line before a deletion).
    if ranges and old and any(any(w for w, _ in defs) for qn, defs in old.items() if qn not in new):
        found.append(min(lo for lo, _ in ranges))
    return min(found) if found else None


# A name pytest (or unittest, which it runs) calls on its own for the tests beside it: a module's
# hook (`pytest_generate_tests`), xunit-style setup and teardown (unittest's async ones too), a
# dunder (`__init__` stops a class being collected)
_IMPLICIT_NAME = re.compile(r"^(pytest_|setup|teardown|asyncsetup|asyncteardown|load_tests$|__)", re.IGNORECASE)


@dataclass
class _NewDefinitions:
    """`_new_test_definitions`: what a change adds to a test module."""
    tests: list[str] = field(default_factory=list)  # new tests, by qualified name (`Class.test_x`)
    own: set[int] = field(default_factory=set)  # the lines of the new definitions no existing test sees
    implicit: list[tuple[str, int]] = field(default_factory=list)  # new ones they may: (name, first line)


def _touches_module_state(expr, own: set[str], builtin_names: set[str], pytest_name) -> bool:
    """Whether a header expression of a new definition may change the module's own state, which its
    other tests read: a call of one of the module's names (`NAMES.pop()`, a module helper), a builtin
    handed one (`next(NAMES)`, `list(ITER)` -- consuming an iterator), a comprehension over one, or a
    `:=`. A module name handed to pytest's own call (`parametrize("n", NAMES)`), to imported code
    under test (`list_models(exclude=FILTERS)`: the new test's code, as its body is), or in an
    operator (`A + B`) is read, not changed."""
    import ast

    def root(e):
        while isinstance(e, (ast.Attribute, ast.Subscript, ast.Call)):
            e = e.func if isinstance(e, ast.Call) else e.value
        return e.id if isinstance(e, ast.Name) else None

    def names_in(e) -> bool:
        return any(isinstance(n, ast.Name) and n.id in own for n in ast.walk(e))

    for n in ast.walk(expr):
        if isinstance(n, ast.NamedExpr):
            return True
        if isinstance(n, ast.comprehension) and root(n.iter) in own:  # (`STATE["it"]` too)
            return True
        if isinstance(n, ast.Call):
            callee = root(n.func)
            if callee in own:
                return True
            if (callee in builtin_names or callee is None) and not (pytest_name(n.func) or "").startswith("pytest."):
                if any(names_in(a) for a in (*n.args, *(k.value for k in n.keywords))):
                    return True
    return False


def _replacing_definitions(old_text: str, new_text: str, spans: list[tuple[str, int, int]]) -> set[str]:
    """Of the new side's new definitions (`spans`: qualified name, first line -- its first decorator's
    --, last line), those beside old lines the change removed or edited: a definition that replaces old lines (a
    renamed helper, a statement turned into a test) is a change to what was there, whose tests must
    run. Decided without the definitions: the new side with their lines taken out is compared with
    the old side, blank lines aside, so how a diff aligns the lines they add (a new test above one
    with the same decorator: the diff may match its decorator to the old test's, #1239) doesn't count."""
    import bisect
    import difflib

    taken = sorted((first, last) for _, first, last in spans)
    starts = [first for first, _ in taken]

    def inside(ln: int) -> bool:
        k = bisect.bisect_right(starts, ln) - 1
        return k >= 0 and ln <= taken[k][1]

    old_lines = [line for line in old_text.splitlines() if line.strip()]
    rest = [(k + 1, line) for k, line in enumerate(new_text.splitlines()) if line.strip() and not inside(k + 1)]
    # gap g: between rest[g - 1] and rest[g]; a definition sits in the gap its first line falls in
    rest_lines = [ln for ln, _ in rest]
    gaps = [bisect.bisect_left(rest_lines, first) for _, first, _ in spans]
    out: set[str] = set()
    matcher = difflib.SequenceMatcher(None, old_lines, [line for _, line in rest], autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        # old lines removed or replaced between gaps j1 and j2: which of them the new lines replace,
        # and which are gone (a renamed helper), no line count tells
        if op not in ("delete", "replace"):
            continue
        lo, hi = j1, j2
        if op == "delete":  # a deleted run that repeats the lines beside it may as well be anywhere along them
            a, b = i1, i2
            while a > 0 and old_lines[a - 1] == old_lines[b - 1]:
                a, b, lo = a - 1, b - 1, lo - 1
            a, b = i1, i2
            while b < len(old_lines) and old_lines[a] == old_lines[b]:
                a, b, hi = a + 1, b + 1, hi + 1
        out |= {qualname for (qualname, _, _), g in zip(spans, gaps) if lo <= g <= hi}
    return out


def _new_test_definitions(path: str, source_root, old_root) -> _NewDefinitions | None:
    """The module- and class-level functions new in a Python test module (a name the old side doesn't
    define), and which of them no existing test can see (#1239). Their decorators, defaults and
    annotations run at import, but belong to them: what they compute is code the new definition runs,
    as its body is, and when it breaks the module's import it fails the new test (selected: unknown
    code is). So a new definition is its own when it is

      * a test (`test*`: a module's function, a method of a class the old side has), or a plain
        function at module level -- not a fixture (a fixture may stand in for one an existing test
        reaches through other fixtures, in a conftest or a plugin, which this module doesn't show),
        not a new method of an existing class (it may override what the class's tests run, from a
        base class elsewhere), not a hook or xunit setup (`_IMPLICIT_NAME`);
      * named nowhere in the old side: no existing test calls it, or gets it in place of what the name
        was bound to;
      * decorated by pytest's marks only (`pytest.mark.*`): another decorator gets the function, and
        may hand it to what the other tests read (a registry);
      * computing nothing at import with the module's own names (`NAMES.pop()`, `_cases()`, a `:=`):
        what changes the module's own state changes what its other tests read. A call into the code
        under test (`list_models(...)`) is the new test's code, as its body is;
      * a test, or beside a new one (whose failure shows a broken import), or its header evaluates
        nothing that can fail (literal defaults, no evaluated annotation).

    A definition in a new class is left out (the class statement is the module's code), as is the
    file when either side doesn't parse. None without both sides."""
    if not path.endswith(".py") or posixpath.basename(path) == "conftest.py" or source_root is None or old_root is None:
        return None
    new_text, old_text = _read(source_root, path), _read(old_root, path)
    if new_text is None or old_text is None:
        return None
    import ast

    try:
        new_tree, old_tree = ast.parse(new_text), ast.parse(old_text)
    except (SyntaxError, ValueError):
        return None

    def classes(tree) -> dict[str, ast.ClassDef]:
        out, todo = {}, [("", n) for n in tree.body]
        while todo:
            prefix, node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            inner = prefix
            if isinstance(node, ast.ClassDef):
                out[prefix + node.name] = node
                inner = prefix + node.name + "."
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    todo.append((inner, child))
                elif isinstance(child, (ast.excepthandler, ast.match_case)):
                    todo += [(inner, c) for c in child.body]
        return out

    old_defs = {q for q, _ in _import_time_functions(old_tree, qualified=True)}
    old_classes, new_classes = set(classes(old_tree)), classes(new_tree)
    new_fns = list(_import_time_functions(new_tree, qualified=True))
    spans = [(qualname, min([fn.lineno] + [d.lineno for d in fn.decorator_list]), fn.end_lineno or fn.lineno)
             for qualname, fn in new_fns
             if qualname not in old_defs and (not qualname.rpartition(".")[0] or qualname.rpartition(".")[0] in old_classes)]
    replacing = _replacing_definitions(old_text, new_text, spans)
    # an old function gone (a helper removed or renamed; a test the module's code still names):
    # its lines may now be anywhere a diff puts them, a new definition's too -- none is sure to be
    # only inserted
    kept, new_words = {q for q, _ in new_fns}, set(re.findall(r"\w+", new_text))
    if any(q not in kept and (not _PY_TEST_NAME.match(q.rpartition(".")[2]) or q.rpartition(".")[2] in new_words)
           for q in old_defs):
        replacing |= {q for q, _, _ in spans}
    old_words = set(re.findall(r"\w+", old_text))
    lazy = any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
               and any(a.name == "annotations" for a in n.names) for n in new_tree.body)
    # the names the module binds at its top level (not in a function's or class's body), by import
    # or otherwise: what it assigns or defines is state its other tests read
    def captures(node) -> set[str]:
        """The names a match pattern binds (`case x`, `case [*rest]`, `case {**rest}`)."""
        return {n for e in ast.walk(node) for n in (getattr(e, "name", None) if isinstance(e, (ast.MatchAs, ast.MatchStar))
                                                     else getattr(e, "rest", None) if isinstance(e, ast.MatchMapping)
                                                     else None,) if n}

    pytest_names: dict[str, str] = {}  # a name the module binds to pytest or to a part of it
    imported: set[str] = set()
    own_names: set[str] = set()
    todo = list(new_tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            for a in node.names:
                imported.add(a.asname or a.name.split(".")[0])
                if a.name == "pytest":
                    pytest_names[a.asname or "pytest"] = "pytest"
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                imported.add(a.asname or a.name)
                if node.module == "pytest" and not node.level:
                    pytest_names[a.asname or a.name] = "pytest." + a.name
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            own_names.add(node.name)
            continue
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):  # a block's statements (`if`, `try`, `with`...): in turn
                todo.append(child)
            elif isinstance(child, (ast.excepthandler, ast.match_case)):
                todo += child.body
                own_names |= {child.name} if getattr(child, "name", None) else set()
                if isinstance(child, ast.match_case):  # `case [first, *rest]`: names it captures
                    own_names |= captures(child.pattern)
            else:  # the statement's own expressions (not a lambda's or a comprehension's scope)
                stack = [child]
                while stack:
                    e = stack.pop()
                    if isinstance(e, ast.Name) and isinstance(e.ctx, ast.Store):
                        own_names.add(e.id)
                    elif not isinstance(e, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                        stack.extend(ast.iter_child_nodes(e))
    for n in own_names & set(pytest_names):  # bound again to something else (`pytest = Registry()`)
        del pytest_names[n]
    import builtins
    builtin_names = set(dir(builtins)) - own_names - imported

    def dotted(e) -> str | None:
        parts = []
        while isinstance(e, ast.Attribute):
            parts.append(e.attr)
            e = e.value
        if not isinstance(e, ast.Name) or e.id not in pytest_names:
            return None
        return ".".join([pytest_names[e.id], *reversed(parts)])

    def root_name(e) -> str | None:
        while isinstance(e, (ast.Attribute, ast.Subscript, ast.Call)):
            e = e.func if isinstance(e, ast.Call) else e.value
        return e.id if isinstance(e, ast.Name) else None

    def literal(e) -> bool:
        if any(isinstance(n, ast.Call) for n in ast.walk(e)):
            return False
        try:
            ast.literal_eval(e)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return False
        return True

    out = _NewDefinitions()
    fixtures = _pytest_fixture_names(new_tree)
    helpers: list[tuple[bool, set[int]]] = []  # (header evaluates only literals, its lines)
    for qualname, fn in _import_time_functions(new_tree, qualified=True):
        owner, _, name = qualname.rpartition(".")
        if qualname in old_defs or (owner and owner not in old_classes):
            continue
        first = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
        lines = set(range(first, (fn.end_lineno or fn.lineno) + 1))
        test = bool(_PY_TEST_NAME.match(name)) and qualname not in fixtures  # a fixture is no test (#1444)
        a = fn.args
        header = [*fn.decorator_list, *(e for e in (*a.defaults, *a.kw_defaults) if e is not None)]
        if not lazy:
            params = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
            header += [p.annotation for p in params if p is not None and p.annotation is not None]
            header += [fn.returns] if fn.returns is not None else []
        ok = ((test or not owner) and not _IMPLICIT_NAME.match(name) and name not in old_words
              and qualname not in replacing)
        safe = True
        for d in fn.decorator_list:
            ok &= (dotted(d.func if isinstance(d, ast.Call) else d) or "").startswith("pytest.mark.")
            if isinstance(d, ast.Call):
                safe &= all(literal(x) for x in (*d.args, *(k.value for k in d.keywords)))
        state = own_names
        if owner:  # a method's header runs in its class's body: the class's names are state too
            body = new_classes[owner].body
            state = own_names | {t.id for st in body if not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef))
                                 for t in ast.walk(st) if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)}
            state |= {n for st in body if isinstance(st, ast.Match) for c in st.cases for n in captures(c.pattern)}
            state |= {st.name for st in body if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        for e in header:
            ok &= not _touches_module_state(e, state, builtin_names, dotted)
        safe &= all(literal(e) for e in (*a.defaults, *a.kw_defaults) if e is not None)
        if not lazy:
            safe &= fn.returns is None and all(p is None or p.annotation is None for p in params)
        if test:  # (a test-named method of a class pytest doesn't collect: an id that selects nothing)
            out.tests.append(qualname)
        if not ok:
            out.implicit.append((name, first))
        elif test:
            out.own |= lines
        else:
            helpers.append((safe, lines))
    # a new test method is also its subclasses' in this file (an inherited test, by each class's id)
    for qualname in list(out.tests):
        owner, _, name = qualname.rpartition(".")
        if not owner:
            continue
        heirs, grew = {owner.rpartition(".")[2]}, True
        while grew:
            grew = False
            for cq, cls in new_classes.items():
                if cls.name not in heirs and any(isinstance(b, ast.Name) and b.id in heirs for b in cls.bases):
                    heirs.add(cls.name)
                    grew = True
                    if not any(isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) and st.name == name
                               for st in cls.body) and f"{cq}.{name}" not in out.tests:
                        out.tests.append(f"{cq}.{name}")
    for safe, lines in helpers:
        if safe or out.tests:
            out.own |= lines
        else:  # nothing selected would show its header breaking the module's import
            out.implicit.append(("", min(lines)))
    return out


def _docstring_lines(path: str, text: str | None) -> set[int]:
    """Lines of a Python or Cython file's docstrings (module, class, function); empty for other languages."""
    if text and path.endswith((".pyx", ".pxd")):
        return _cython_docstring_lines(text)
    if not text or not path.endswith(".py"):
        return set()
    import ast

    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                out.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return out


# What opens a block that may start with a docstring. Not an extern block: a string there is C code.
_CYTHON_DOCUMENTED = re.compile(r"(async def|def|class|cp?def)\b(?!.*\bextern\b)")
_PLAIN_STRING = re.compile(r"[rRuU]?[\"']")


def _cython_docstring_lines(text: str) -> set[int]:
    """`_docstring_lines` for Cython, which `ast` can't parse: the logical lines holding only a
    string (in parentheses or not), first in the module or in a function's or class's block. What the
    tokenizer can't read, and all after it, has none."""
    import io
    import tokenize

    out: set[int] = set()
    first, toks = True, []  # whether the next statement is the first of a block; its tokens
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT):
                continue
            if tok.type != tokenize.NEWLINE:
                toks.append(tok)
                continue
            stmt = toks
            while len(stmt) > 2 and stmt[0].string == "(" and stmt[-1].string == ")":
                stmt = stmt[1:-1]
            if first and all(t.type == tokenize.STRING and _PLAIN_STRING.match(t.string) for t in stmt):
                out.update(range(toks[0].start[0], toks[-1].end[0] + 1))
            first = toks[-1].string == ":" and bool(_CYTHON_DOCUMENTED.match(" ".join(t.string for t in toks)))
            toks = []
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return out


def _hunk_lines(c: int, d: int) -> tuple[int, int]:
    """A hunk's new-side lines (1-based, inclusive): `d` lines from `c`, or -- deleting only -- the
    line before the deletion, and line 1 for one at the top of the file (`+0,0`): never (0, 0),
    which is `BUILD_CONSTRAINTS`, a marker that selects the file's whole folder."""
    if d:
        return (c, c + d - 1)
    return (max(c, 1), max(c, 1))


def code_changes(diff_text: str, read_old, read_new,
                 docs: set[str] | None = None) -> dict[str, list[tuple[int, int]]]:
    """parse_unified_diff's {path: new-side changed ranges}, without the hunks that only touch inert
    lines (comments, blank lines, docstrings, lint suppressions; see inert_lines) -- judged on both
    sides, so commenting code out still counts as code. `read_old(path)` / `read_new(path)` give a
    file's text before / after the change (None if absent). Deleted files keep their full-span range.

    `docs`, when given, collects the files where a changed line that is not blank is inert (a
    docstring, a comment), code beside it or not: what tests checking the documentation need."""
    from auryn.core.impact import _FULL_SPAN, diff_header_path

    keep: dict[str, list[tuple[int, int]]] = {}
    deleted: list[str] = []  # by a `+++ /dev/null` header: outside any hunk, like the other headers
    old_path = new_path = None
    hunk = None
    inert_of: dict[tuple[str, str], set[int]] = {}

    def inert(side: str, path: str | None) -> set[int] | None:
        if path is None:
            return None
        if (side, path) not in inert_of:
            inert_of[(side, path)] = inert_lines(path, (read_old if side == "old" else read_new)(path))
        return inert_of[(side, path)]

    doc_of: dict[tuple[str, str], set[int] | None] = {}

    def touches_docs(side: str, path: str | None, at: list[int], texts: list[str]) -> bool:
        """Whether a changed line that is not blank is documentation: a comment or a docstring --
        inert, but not a lint suppression (`#[allow]`, `@SuppressWarnings`, a warning pragma).
        `at`: each changed line's own line number (a diff with context lines puts them apart)."""
        if path is None:
            return False
        if (side, path) not in doc_of:
            text = (read_old if side == "old" else read_new)(path)
            lines = inert(side, path)
            doc_of[(side, path)] = None if lines is None else lines - _lint_lines(path, text.split("\n"))
        lines = doc_of[(side, path)]
        return any(t.strip() and (_inert_line(path, t, n) if lines is None else n in lines)
                   for n, t in zip(at, texts))

    def is_code(side: str, path: str | None, first: int, texts: list[str]) -> bool:
        lines = inert(side, path)
        if lines is None:
            return any(not _inert_line(path or "", t, first + k) for k, t in enumerate(texts))
        return any(first + k not in lines for k in range(len(texts)))

    def flush():
        if hunk is None:
            return
        a, c, d, removed, added = hunk[:5]
        if docs is not None and (touches_docs("old", old_path, hunk[8], removed)
                                 or touches_docs("new", new_path, hunk[9], added)):
            docs.add(new_path or old_path)  # a deleted file's documentation went too
        if new_path is None or new_path in deleted:
            return
        if (min(a, c) <= 2 and old_path and new_path.endswith((".py", ".pyx", ".pxd"))
                and (old := read_old(old_path)) is not None and (new := read_new(new_path)) is not None
                and _encoding(old) != _encoding(new)):  # a comment moved the encoding line in or out of lines 1-2
            keep.setdefault(new_path, []).append(_hunk_lines(c, d))
        elif is_code("old", old_path, a, removed):  # code went (or was commented out): the whole hunk
            keep.setdefault(new_path, []).append(_hunk_lines(c, d))
        elif d and is_code("new", new_path, c, added):
            # only added code: its own lines, not the doc comment or blank line written beside it --
            # outside any function those would count as a change to the file's load-time code
            lines = inert("new", new_path)
            if lines is None:  # no source to place each added line in the hunk (context lines too): all of it
                keep.setdefault(new_path, []).append((c, c + d - 1))
            run = None
            for k in range(c, c + d) if lines is not None else ():
                code_line = k not in lines
                if code_line and run is None:
                    run = k
                elif not code_line and run is not None:
                    keep.setdefault(new_path, []).append((run, k - 1))
                    run = None
            if run is not None:
                keep.setdefault(new_path, []).append((run, c + d - 1))
        if new_path.endswith(".go") and any(_GO_DIRECTIVE.match(t) for t in removed + added):
            keep.setdefault(new_path, []).append(BUILD_CONSTRAINTS)

    header: tuple[str, str] | None = None  # the last `diff --git a/x b/y`'s paths
    created_or_gone: dict[str, bool] = {}  # a file a header says was added (True) or deleted (False)
    for line in diff_text.splitlines():
        # a hunk's own lines first, by its line counts: a removed `-- x` (SQL, Lua) reads `--- x`
        if hunk is not None and line[:1] == "-" and hunk[6] < hunk[5]:
            hunk[3].append(line[1:])
            hunk[8].append(hunk[0] + hunk[6])
            hunk[6] += 1
        elif hunk is not None and line[:1] == "+" and hunk[7] < hunk[2]:
            hunk[4].append(line[1:])
            hunk[9].append(hunk[1] + hunk[7])
            hunk[7] += 1
        elif hunk is not None and line[:1] == " " and hunk[6] < hunk[5] and hunk[7] < hunk[2]:
            hunk[6] += 1  # a context line (a diff without -U0)
            hunk[7] += 1
        elif line.startswith("diff --git "):
            flush(); hunk = None
            # (a path git C-quotes, `"a/caf\\303\\251/__init__.py"`, decoded as the `---` ones are)
            m = re.match(r'diff --git ("(?:[^"\\]|\\.)*"|a/.*) ("(?:[^"\\]|\\.)*"|b/.*)$', line)
            header = (diff_header_path(m[1]), diff_header_path(m[2])) if m else None
        elif header and hunk is None and line.startswith(("new file mode", "deleted file mode")):
            created_or_gone[header[1] if line.startswith("new") else header[0]] = line.startswith("new")
        elif line.startswith("--- "):
            flush(); hunk = None
            old_path = diff_header_path(line[4:])
        elif line.startswith("+++ "):
            new_path = diff_header_path(line[4:])
            if new_path is None and old_path is not None:
                deleted.append(old_path)
        elif line.startswith("@@"):
            flush()
            m = _HUNK.match(line)
            # [old start, new start, new count, removed, added, old count, old seen, new seen,
            #  removed lines' numbers, added lines' numbers]
            hunk = [int(m.group(1)), int(m.group(3)), int(m.group(4) or 1), [], [],
                    int(m.group(2) or 1), 0, 0, [], []] if m else None
    flush()
    for path in deleted:
        keep.setdefault(path, []).append(_FULL_SPAN)
    # an `__init__.py` added or deleted changes what its folder is (a package, or a folder pytest puts on
    # the import path), even empty -- a diff with no hunk for it
    for path, new in created_or_gone.items():
        if posixpath.basename(path) == "__init__.py" and path not in keep:
            keep[path] = [(1, 1) if new else _FULL_SPAN]
    return keep


def _is_submodule(source_root: str | None, path: str) -> bool:
    """`path` is a git submodule of the checkout: a change to it is a new commit of a dependency,
    which can change any test's outcome, like a build file."""
    text = _read(source_root, ".gitmodules")
    if text is None:
        return False
    paths = [m.group(1) for line in _config_lines(text)
             if (m := re.match(r"\s*path\s*=\s*(.+?)\s*$", line, re.I))]
    return path.rstrip("/") in {_config_value(p).rstrip("/") for p in paths}


def _config_comment(line: str) -> bool:
    """Whether a git-config line holds a comment: a `#` or `;` outside double quotes, not escaped."""
    quoted, i = False, 0
    while i < len(line):
        c = line[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            quoted = not quoted
        elif c in "#;" and not quoted:
            return True
        i += 1
    return False


def _config_lines(text: str) -> list[str]:
    """A git-config file's logical lines: a line ending in an odd number of backslashes continues on
    the next (an even number is escaped backslashes), unless a comment (`#` or `;` outside quotes)
    holds that backslash, since a comment ends at its newline. Lines end at newlines only."""
    out: list[str] = []
    cur = ""
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        trailing = len(line) - len(line.rstrip("\\"))
        if trailing % 2 and not _config_comment(cur + line):
            cur += line[:-1]
            continue
        out.append(cur + line)
        cur = ""
    if cur:
        out.append(cur)
    return out


def _config_value(raw: str) -> str:
    """A git-config value as git reads it: double quotes group (`path = "deps/a b"`), a backslash
    escapes the next character, an unquoted `#`/`;` starts a comment, and only whitespace outside
    the quotes is trimmed."""
    out: list[tuple[str, bool]] = []  # (char, kept as is: quoted or escaped)
    quoted, i = False, 0
    while i < len(raw):
        c = raw[i]
        if c == '"':
            quoted = not quoted
        elif c == "\\" and i + 1 < len(raw):
            i += 1
            out.append(({"n": "\n", "t": "\t", "b": "\b"}.get(raw[i], raw[i]), True))
        elif c in "#;" and not quoted:
            break  # a comment
        else:
            out.append((c, quoted))
        i += 1
    while out and out[0][0].isspace() and not out[0][1]:
        out.pop(0)
    while out and out[-1][0].isspace() and not out[-1][1]:
        out.pop()
    return "".join(c for c, _ in out)


def _marked(graph, project: str | None, flag: str | None = None) -> list[list[str]]:
    """The runner ids of every marked test (of `project`), one list per test node; with `flag`
    (`last_failed`, `last_skipped`), only those it is set on."""
    q = ("MATCH (t:Entity) WHERE t.is_test = true" + (f" AND t.{flag} = true" if flag else "")
         + " RETURN t.id, t.test_ids")
    return [list(tids or ()) for tid, tids in graph.ro_query(q).result_set if in_project(tid, project)]


# Value declarations an ingestor gives a line span (a Java field, a Rust const, a C# property): a
# change to one outside every function is a change to what reads it, not to the whole file.
_VALUE_DECLS = ("Field", "Const", "Property")


def declaration_spans(graph, project: str | None = None) -> dict[str, list[Span]]:
    """{repo-relative path: [Span]} of the value declarations with a line span, found through the
    file that defines them or the type that does (as callable_spans finds functions)."""
    is_decl = " OR ".join(f"d:{label}" for label in _VALUE_DECLS)
    ret = "d.id, d.name, {path}, d.line_start, d.line_end"
    queries = (
        f"MATCH (f:File)-[:DEFINES]->(d) WHERE ({is_decl}) AND d.line_start > 0 "
        "RETURN " + ret.format(path="coalesce(f.path, f.file_path)"),
        f"MATCH (f:File)-[:DEFINES]->(t)-[]->(d) WHERE ({is_decl}) AND d.line_start > 0 "
        "RETURN " + ret.format(path="coalesce(f.path, f.file_path)"),
    )
    seen: set[str] = set()
    out: dict[str, list[Span]] = defaultdict(list)
    for q in queries:
        for did, name, path, lo, hi in graph.ro_query(q).result_set:
            if did in seen or not path or lo is None or hi is None or not name or not in_project(did, project):
                continue
            seen.add(did)
            out[path].append(Span(did, name, path, int(lo), int(hi), None, None))
    return dict(out)


_STRING = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')


_NUMBER = re.compile(r"(?<![\w$])(0[xXbB][0-9a-fA-F_]+[lL]?|(\d[\d_]*)?\.?\d[\d_]*([eE][+-]?\d+)?[lLfFdD]?)(?![\w$])")
_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


def _inert_value(text: str) -> bool:
    """Whether a declaration's code runs nothing and nothing acts on it but the code that reads it:
    its value is literals, operators and plain names of other values -- no call or construction, no
    `a.b` (it can load another class, and run its static initializer), no `/` or `%` (a divisor
    turned zero throws as the class loads), no indexing -- and no annotation (`@`: a framework may
    inject it, register it as a test extension, mock it). No value at all is inert too."""
    code = _COMMENT.sub(" ", _STRING.sub('""', text))
    if "@" in code:
        return False
    _, eq, value = code.partition("=")
    if not eq:
        return True
    value = re.sub(r",\s*[A-Za-z_$][\w$]*\s*=", ",", value)  # the next declarator's name: `int A = 1, B = 2`
    if re.search(r"\+\+|--|(?<![=!<>])=(?!=)", value):  # `counter++`, `x = y`, `n += 1`: it writes
        return False
    value = _NUMBER.sub(" ", value.replace('""', " "))
    if re.search(r"(?<![\w$])(new|this|super|switch|throw)(?![\w$])", value):
        return False
    value = re.sub(r"[A-Za-z_$][\w$]*", " ", value)
    return re.fullmatch(r"[\s{},;+\-*~|&^<>!?:=]*", value) is not None


def _inert_statements(text: str) -> bool:
    """Whether every statement in `text` (old lines a change replaced or deleted) is a declaration
    with an inert value (see _inert_value): no call, no method or class body, no block."""
    code = _COMMENT.sub(" ", _STRING.sub('""', text))
    for stmt in code.split(";"):
        if not stmt.strip():
            continue
        head, eq, _ = stmt.partition("=")
        if "(" in stmt or "{" in head or "}" in head or not _inert_value(stmt):
            return False
        # no value: a whole declaration (`static int x`), not a fragment of a longer statement
        if not eq and not re.fullmatch(r"\s*([\w$<>\[\],.?]+\s+)+[A-Za-z_$][\w$]*\s*", stmt):
            return False
    return True


def _old_side_inert(old_lines: list[str], new_lines: list[str], lo: int, hi: int) -> bool:
    """Whether the old lines a change at new lines lo..hi replaced or deleted -- a deletion is
    anchored next to it -- were inert declarations too: `= register()` turned `= 0`, or a deleted
    `static int SIDE = register();` beside an unchanged field, stops a side effect."""
    import difflib
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal" or i1 == i2:
            continue
        near = j1 + 1 <= hi and j2 >= lo if j2 > j1 else lo - 1 <= j1 <= hi  # a deletion: its anchor
        if near and not _inert_statements("\n".join(old_lines[i1:i2])):
            return False
    return True


def _readers(graph, names: set[str], project: str | None) -> list[str]:
    """Ids of the functions whose code names one of `names` (a whole word): what reads a declaration."""
    out: list[str] = []
    for name in sorted(names):
        word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        out += [fid for fid, src in graph.ro_query(
            "MATCH (n) WHERE (n:Function OR n:Method) AND n.source CONTAINS $name RETURN n.id, n.source",
            {"name": name}).result_set if src and word.search(src) and in_project(fid, project)]
    return out


def _select_declarations(graph, sel: "Selection", path: str, ranges: list[tuple[int, int]],
                         file_spans: list[Span], decls: list[Span], source_root, project: str | None,
                         all_decls: dict[str, list[Span]] | None = None, old_root=None,
                         modules: dict[str, str] | None = None,
                         all_spans: dict[str, list[Span]] | None = None,
                         changed_ids: Iterable[str] = ()) -> list[tuple[int, int]]:
    """The changed lines outside every function that lie in value declarations which run nothing
    (see _inert_value): the tests of the functions that read what they declare are selected -- and
    of those that read a declaration whose value names one of them (`LIMIT = BASE * 3`), however
    deep; the other lines are returned, for the rules about code outside any function. Every
    declaration on a line counts (`int A = 1, B = 2;`). Its old value must be inert too (`= register()`
    turned `= 0` stops a side effect), and so must every value computed from it: otherwise its lines
    are returned as well, and the file's own rules run on top of the readers. Without the old side
    (`old_root`), only the new side is checked: what the old value did, nothing tells. `changed_ids`: the
    declarations known to have changed (_on_new_side), whatever lines they have now."""
    text = _read(source_root, path)
    if not decls or text is None:
        return ranges
    lines = text.splitlines()
    old_text = _read(old_root, path) if old_root is not None else None
    old_lines = old_text.splitlines() if old_text is not None else None

    def inert(d: Span) -> bool:
        # a static field only: an instance field is set as each object is made (its constructor's
        # coverage holds it) and a serializer may read it without any code naming it
        decl = "\n".join(lines[d.lo - 1:d.hi])
        # serialization reads serialVersionUID without any code naming it
        return (bool(re.search(r"(?<![\w$])static(?![\w$])", decl)) and d.name != "serialVersionUID"
                and _inert_value(decl))

    rest: list[tuple[int, int]] = []
    hit_decls: dict[str, Span] = {}
    # every declaration a change touches: its readers run, inert or not (javac inlines `6 / 2` too)
    touched = {d.id: d for lo, hi in ranges for d in decls if d.lo <= hi and d.hi >= lo
               and not any(s.lo <= d.lo <= s.hi for s in file_spans)}
    touched.update((d.id, d) for d in decls if d.id in changed_ids)
    for lo, hi in ranges:
        if old_lines is not None and not _old_side_inert(old_lines, lines, lo, hi):
            rest.append((lo, hi))  # what it replaced or deleted ran code: the file's rules
            continue
        run = None
        for k in range(lo, max(hi, lo) + 1):
            inside_fn = any(s.lo <= k <= s.hi for s in file_spans)
            on = [] if inside_fn else [d for d in decls if d.lo <= k <= d.hi]
            if on and all(inert(d) for d in on):
                hit_decls.update((d.id, d) for d in on)
                if run is not None:
                    rest.append((run, k - 1))
                    run = None
            elif run is None:
                run = k
        if run is not None:
            rest.append((run, max(hi, lo)))
    texts: dict[str, list[str] | None] = {}
    java_files = sorted({f for f in (modules or {}) if f.endswith(".java")})
    for d in {**touched, **hit_decls}.values():  # a non-inert one keeps the file's rules too (in rest)
        names, impure = _dependent_names(d, all_decls or {path: decls}, source_root, texts)
        # a reader outside any method -- an annotation (`@Timeout(Config.SECONDS)`), a static block,
        # an initializer that runs code -- runs as its class loads: count its file like an impure value
        impure += [(f, None) for f in _outside_readers(names, all_spans or {path: file_spans},
                                                       all_decls or {path: decls}, source_root, texts, java_files)]
        readers = _readers(graph, names, project)
        via = "" if names == {d.name} else f" (or {', '.join(sorted(names - {d.name}))}, which name it)"
        why = f"{path}:{d.lo} changes {d.name}{via}, read by code they run"
        for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                    "RETURN DISTINCT t.test_ids", readers):
            sel.add(tids, why)
        # a test that reads it itself: coverage holds no edge from a test to itself
        for (tids,) in _rows(graph, "UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t.is_test = true "
                                    "RETURN t.test_ids", readers):
            sel.add(tids, why)
        # a value computed from it runs code as its class loads: the tests that loaded that class
        for dep_path in sorted({dp for dp, _ in impure}):
            if dep_path == path:
                rest.append((d.lo, d.hi))  # the file's own rules
            elif modules and dep_path in modules:
                for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                            "RETURN DISTINCT t.test_ids", [modules[dep_path]]):
                    sel.add(tids, f"{path}:{d.lo} changes {d.name}, which {dep_path} uses as it loads")
                sel.add(_tests_in_files(graph, all_spans or {}, [dep_path], None, project),
                        f"{path}:{d.lo} changes {d.name}, which {dep_path} uses as it loads")
            else:
                rest.append((d.lo, d.hi))
    return sorted(set(rest))


def _jvm_lines(path: str, source_root, texts: dict[str, list[str] | None]) -> list[str] | None:
    if path not in texts:
        text = _read(source_root, path)
        texts[path] = text.splitlines() if text is not None else None
    return texts[path]


def _outside_readers(names: set[str], all_spans: dict[str, list[Span]], all_decls: dict[str, list[Span]],
                     source_root, texts: dict[str, list[str] | None], files: Iterable[str] = ()) -> list[str]:
    """The Java files that name one of `names` outside every method and every inert declaration:
    in an annotation, a static or instance block, an initializer that runs code -- code that runs
    as the class loads or that a framework reads, which no method reader stands for."""
    words = re.compile("(?<![\\w$])(" + "|".join(re.escape(n) for n in sorted(names)) + ")(?![\\w$])")
    out = []
    for path in sorted(set(all_spans) | set(all_decls) | set(files)):  # a file of only a static block too
        if not path.endswith(".java"):
            continue
        lines = _jvm_lines(path, source_root, texts)
        if lines is None:
            continue
        code = _COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), _STRING.sub('""', "\n".join(lines)))
        if not words.search(code):
            continue
        inside = [(s.lo, s.hi) for s in all_spans.get(path, ())]
        inside += [(s.lo, s.hi) for s in all_decls.get(path, ())
                   if _inert_value("\n".join(lines[s.lo - 1:s.hi]))]
        for k, ln in enumerate(code.split("\n"), start=1):
            if words.search(ln) and not any(a <= k <= b for a, b in inside) and not re.match(r"\s*import\b", ln):
                out.append(path)
                break
    return out


def _dependent_names(d: Span, all_decls: dict[str, list[Span]], source_root,
                     texts: dict[str, list[str] | None] | None = None) -> tuple[set[str], list[tuple[str, Span]]]:
    """`d`'s name, and those of the declarations whose value names it, transitively: a constant one
    is computed from (javac inlines it: no class the reader loads shows the dependency); and those
    of them whose value is not inert (see _inert_value), with their files. Declarations are told
    apart by node, not name: `State.VALUE = register(Config.VALUE)` is checked too."""
    names, todo, impure = {d.name}, [d.name], []
    seen = {d.id}
    texts = {} if texts is None else texts
    while todo:
        name = todo.pop()
        word = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
        for path, spans in all_decls.items():
            if path not in texts:
                text = _read(source_root, path)
                texts[path] = text.splitlines() if text is not None else None
            lines = texts[path]
            if lines is None:
                continue
            for s in spans:
                decl = "\n".join(lines[s.lo - 1:s.hi])
                if s.id in seen or not word.search(_STRING.sub('""', decl).partition("=")[2]):
                    continue
                seen.add(s.id)
                # an instance field runs as each object is made; a serializer may read it unnamed
                if not _inert_value(decl) or not re.search(r"(?<![\w$])static(?![\w$])", decl):
                    impure.append((path, s))
                if s.name not in names:
                    names.add(s.name)
                    todo.append(s.name)
    return names, impure


_NOWHERE = 10**9  # more than a file's lines


def _on_new_side(graph, changed: dict[str, list[tuple[int, int]]], spans: dict[str, list[Span]],
                 decls: dict[str, list[Span]], repo: str, sides, source_root, old_root,
                 removed_outside: dict[str, int] | None = None) -> tuple[set[str], set[str], set[str]]:
    """Give the `spans` and `decls` of the changed files the lines they have on the diff's new side, which
    the changed lines and the text read from `source_root` are of: the graph has those of its last sync,
    so an uncommitted edit shifts every function below it (as impact._as_synced says, which turns the
    diff's lines into the graph's instead).

    Returns the ids of those the diff changed (their code, not only a comment or a docstring): lines
    removed from a function's end are on none of its lines there. Then those of them with no sure
    place there (a function deleted, renamed, its header rewritten). Then the files the graph holds a
    version of that isn't known (they had uncommitted edits at the sync, the sync recorded no commit,
    or this clone lacks it) and isn't the new side: their lines are left as the graph has them, and any
    of their code may have changed. A graph that holds the new side keeps its lines, and a change to a
    function's code there is found by them too (a deleted last line, beside a comment, is on none).

    `removed_outside` gets, by file, the first line of the old side a hunk removed that was code
    outside every function and constant of the graph's version, an import aside (#1373): a class's
    header deleted, its methods' lines kept under the class above."""
    from auryn.core import impact

    projects = impact._projects(graph)
    asked, renamed = impact._hunks(sides.diff), impact._old_paths(sides.diff)
    files = {}
    # (also a file where only comments changed: what is read at a constant's lines must be its own)
    for path in {*changed, *asked}:
        owners = {impact._project_of(s.id, projects) for s in (*spans.get(path, ()), *decls.get(path, ()))}
        if owners and changed.get(path) != [impact._FULL_SPAN]:
            files[path] = (path, owners)
    touched: set[str] = set()
    unplaced: set[str] = set()
    unknown: set[str] = set()
    for path, pid, known, from_old, from_new in impact._since_sync(files, projects, repo, sides):
        text, old_text = _read(source_root, path) or "", _read(old_root, renamed.get(path, path)) or ""
        lines = text.split("\n")
        if not known:
            mine = [d for d in decls.get(path, ()) if impact._project_of(d.id, projects) == pid]
            if not (impact._in_place(graph, path, pid, projects, lines) and all(_declared_on(d, lines) for d in mine)):
                if path in changed:
                    unknown.add(path)  # its lines stay the graph's: select_tests counts all of them as changed
                else:  # only comments changed: nothing to select, but a constant is read where it is now
                    decls[path] = [_redeclared(d, lines) if d in mine else d for d in decls.get(path, ())]
                continue
            from_new = []  # its symbols are where the graph has them: it holds the new side
        hunks = asked.get(path, [])
        # (holding the new side, the graph's lines need no moving: its functions and constants will do)
        starts = ({s["lo"] for s in impact._file_symbols(graph, path)} if from_new else {s.lo for s in spans.get(path, ())}
                  ) | {d.lo for d in decls.get(path, ())}
        # no hunks to the new side: the graph holds it, and the old side is the diff's own hunks back
        old = impact._Side(old_text.split("\n"), from_old if from_new else [h.reversed() for h in hunks], path, starts)
        new = impact._Side(lines, from_new, path, starts)
        old_inert = inert_lines(path, old_text)
        changes = impact._translate(hunks, old, new, (old_inert, inert_lines(path, text)))
        if removed_outside is not None and path not in removed_outside:
            held = [{"lo": x.lo, "hi": x.hi} for x in (*spans.get(path, ()), *decls.get(path, ()))
                    if impact._project_of(x.id, projects) == pid]
            # (only a line the graph's version has itself: one it lacks is placed by the lines around
            # it or above it, a deleted method's by its class's header)
            outside = [i for h in hunks for i in range(h.start, h.start + h.count) if i not in (old_inert or ())
                       and i in old.held and (c := old.change(i)) and not any(impact._touches(x, c) for x in held)]
            runs: list[list[int]] = []
            for i in outside:  # (one run across blank and comment lines: an import block is one)
                if runs and all(k in (old_inert or ()) for k in range(runs[-1][1] + 1, i)):
                    runs[-1][1] = i
                else:
                    runs.append([i, i])
            # (an import a change to its functions needs, as on the new side; one parse per run)
            first = next((lo for lo, hi in runs if not _only_imports(old_root, renamed.get(path, path), lo, hi)), None)
            if first is not None:
                removed_outside[path] = first
        for of in (spans, decls):
            moved = []
            for s in of.get(path, ()):
                if impact._project_of(s.id, projects) == pid:
                    if any(impact._touches({"lo": s.lo, "hi": s.hi}, c) for c in changes):
                        touched.add(s.id)
                        if from_new and s.lo not in new.here:
                            unplaced.add(s.id)
                    if from_new:  # else its lines are already the new side's
                        at = new.place(s.lo, s.hi)
                        if not at and of is decls:
                            at = _declared_at(s, lines, from_new)
                        lo, hi = at or (s.lo - _NOWHERE, s.hi - _NOWHERE)  # on no line, but still one in another
                        s = replace(s, lo=lo, hi=hi)
                moved.append(s)
            if moved:
                of[path] = moved
    return touched, unplaced, unknown


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


# a line that starts a decorator, an annotation or an attribute of the declaration below it
_DECORATOR_LINE = re.compile(r"\s*(@|#\[|\[)")


def _bracket_start(lines: list[str], k: int, reach: int = 50) -> int:
    """The line where the bracketed expression ending on line `k` starts (`@d(\n  x,\n)` -> the
    `@d(` line); `k` itself when its brackets balance."""
    depth, j = 0, k
    while j > 0 and k - j < reach:
        line = re.sub(r"(['\"]).*?\1", "", lines[j - 1])  # (brackets in strings don't count)
        depth += sum(line.count(c) for c in ")]}") - sum(line.count(c) for c in "([{")
        if depth <= 0:
            return j
        j -= 1
    return k


def _moved_decorators(changed: dict[str, list[tuple[int, int]]], spans: dict[str, list[Span]], sides, source_root,
                      skip: set[str]) -> set[str]:
    """The functions whose decorators a hunk between them and the function moved to another:
    a function added just above a decorated one, between its decorator and its `def`, which git
    pairs with the new function's own decorator -- or one removed from there, giving its decorator to
    the function below. No line of the function changed, but its header did. On the new side, the
    code line just above the hunk is a decorator, and the first one below it starts a function."""
    from auryn.core import impact

    out: set[str] = set()
    for path, hunks in impact._hunks(sides.diff).items():
        if path not in changed or path in skip or not spans.get(path):
            continue
        text = _read(source_root, path)
        if text is None:
            continue
        lines, inert = text.split("\n"), inert_lines(path, text) or frozenset()
        starts: dict[int, list[Span]] = defaultdict(list)
        for sp in spans[path]:
            starts[sp.lo].append(sp)
        for h in hunks:
            above = h.new_start - 1 if h.new_count else h.new_start
            below = h.new_start + h.new_count if h.new_count else h.new_start + 1
            while above > 0 and (above in inert or not lines[above - 1].strip()):
                above -= 1
            while below <= len(lines) and (below in inert or not lines[below - 1].strip()):
                below += 1
            if above > 0 and below in starts and _DECORATOR_LINE.match(lines[_bracket_start(lines, above) - 1]):
                out.update(sp.id for sp in starts[below])
    return out


def _lost_tails(changed: dict[str, list[tuple[int, int]]], spans: dict[str, list[Span]], sides, source_root,
                old_root, skip: set[str]) -> set[str]:
    """The functions that lost their last lines to a hunk just below them, none of whose new lines
    are theirs. A function with no closing line (Python's) ends at its last statement, so with its
    `return y` removed and a new function added below, the new lines are all outside it -- and git
    may even keep that `return y` as the new function's last line, adding the lines above it.
    Either way, on the old side, the first code line after where the function now ends (not blank,
    not a comment) is indented deeper than the function's header: it was the function's own."""
    from auryn.core import impact

    out: set[str] = set()
    renamed = impact._old_paths(sides.diff)
    for path, hunks in impact._hunks(sides.diff).items():
        if path not in changed or path in skip or not spans.get(path):
            continue
        old_path = renamed.get(path, path)
        text, old_text = _read(source_root, path), _read(old_root, old_path)
        if text is None or old_text is None:
            continue
        lines, old_lines = text.split("\n"), old_text.split("\n")
        ends = defaultdict(list)
        for sp in spans[path]:
            if 0 < sp.lo <= len(lines):
                ends[sp.hi].append(sp)
        inert = inert_lines(old_path, old_text) or frozenset()
        new_inert = inert_lines(path, text) or frozenset()
        for h in hunks:
            # the new line just above the hunk (a removal alone is anchored on it), past comments and blanks
            end = min(h.new_start - 1 if h.new_count else h.new_start, len(lines))
            while end > 0 and not ends.get(end) and (end in new_inert or not lines[end - 1].strip()):
                end -= 1
            if not ends.get(end):
                continue
            # the old side's first line below the function's new end: the removed ones, or after an insertion
            k = h.start if h.count else h.start + 1
            while k <= len(old_lines) and (k in inert or not old_lines[k - 1].strip()):
                k += 1
            if k > len(old_lines):
                continue
            for sp in ends[end]:
                if _indent(old_lines[k - 1]) > _indent(lines[sp.lo - 1]):
                    out.add(sp.id)
    return out


def _declares(d: Span) -> re.Pattern:
    """A line that declares the value `d` (`int LIMIT = 3;`, `A = 1, B = 2`)."""
    return re.compile(rf"(?<![\w$]){re.escape(d.name)}\s*[=;,\[]")


def _declared_at(d: Span, lines: list[str], hunks) -> tuple[int, int] | None:
    """The line a hunk that rewrote the value declaration `d` has it on now."""
    named = _declares(d)
    return next(((i, i) for h in hunks if h.start <= d.lo < h.start + h.count
                 for i in range(h.new_start, h.new_start + h.new_count) if named.search(lines[i - 1])), None)


def _redeclared(d: Span, lines: list[str]) -> Span:
    """`d` on the one line of `lines` that declares it, where that isn't the graph's line."""
    if _declared_on(d, lines):
        return d
    named = _declares(d)
    found = [i for i, line in enumerate(lines, 1) if named.search(line)]
    return replace(d, lo=found[0], hi=found[0] + d.hi - d.lo) if len(found) == 1 else d


def _declared_on(d: Span, lines: list[str]) -> bool:
    """Whether `lines` still declare `d` on the line the graph has it on."""
    return 0 < d.lo <= len(lines) and bool(_declares(d).search(lines[d.lo - 1]))


_DOTNET_SOURCES = (".cs", ".vb", ".fs")


def _repo_files(repo: str, rev: str | None) -> list[str]:
    """Every file of the repository at `rev` (None: the working tree, "": the index), from its top."""
    cmd = (["git", "-C", repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", rev] if rev
           else ["git", "-C", repo, "ls-files", "-z", "--full-name", ":/"])
    try:
        out = subprocess.run(cmd, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return [f for f in out.decode("utf-8", "surrogateescape").split("\0") if f]


def _moved_away(diff: str) -> tuple[list[str], list[str]]:
    """The old paths of the files a diff deletes or renames (`--- a/x` then `+++ /dev/null` or
    another path; `rename from x`, with or without a hunk), and the new paths of those it renames."""
    from auryn.core.impact import diff_header_path

    def renamed(raw: str) -> str:  # no a/ b/ prefix here; quoted as a header path is
        return diff_header_path('"a/' + raw[1:]) if raw.startswith('"') else raw.rstrip("\r")
    gone, came, old = [], [], None
    for line in diff.splitlines():
        if line.startswith("rename from "):
            gone.append(renamed(line[len("rename from "):]))
        elif line.startswith("rename to "):
            came.append(renamed(line[len("rename to "):]))
        elif line.startswith("--- "):
            old = diff_header_path(line[4:])
        elif line.startswith("+++ ") and old is not None:
            new = diff_header_path(line[4:])
            if new != old:
                gone.append(old)
                if new:
                    came.append(new)
            old = None
    return list(dict.fromkeys(p for p in gone if p)), list(dict.fromkeys(p for p in came if p))


def _only_moved(diff: str) -> list[tuple[str, str]]:
    """(old path, new path) of each file a diff renames with no edit."""
    from auryn.core.impact import diff_header_path

    def path(raw: str) -> str:  # no a/ b/ prefix here; quoted as a header path is
        return (diff_header_path('"a/' + raw[1:]) if raw.startswith('"') else None) or raw.rstrip("\r")
    return [(path(old), path(new)) for old, new in re.findall(
        r"^similarity index 100%\r?\nrename from (.+)\nrename to (.+)$", diff, re.M)]


def _git_reader(repo: str, rev: str):
    def read(path: str) -> str | None:
        try:
            return subprocess.run(["git", "-C", repo, "show", f"{rev}:{path}"], capture_output=True,
                                  check=True).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.CalledProcessError):
            return None
    return read


def _build_time_changes(changed, source_root, repo: str | None, sides) -> dict[str, str]:
    """The changed .NET sources compiled into a Roslyn source generator or analyzer
    (dotnet_tools.build_time_files): code the compiler runs, so no test's coverage names it, though
    it changes what every project using it compiles to. Each forces the whole suite, as a build
    file does. A file the diff deletes or moves away counts by its old path, against the old side's
    projects (a generator no longer compiling it changes too). Path -> why."""
    from auryn.core import dotnet_tools
    gone, came = _moved_away(sides.diff if sides else "")
    gone = [p for p in gone if p.endswith(_DOTNET_SOURCES)]
    now = list(dict.fromkeys([*changed, *came]))  # (a rename with no hunk has no changed lines)
    if not repo or not (gone or any(p.endswith(_DOTNET_SOURCES) for p in now)):
        return {}
    why = "a build-time code generator/analyzer"
    out: dict[str, str] = {}
    for paths, rev, read in ((now, sides.new if sides else None, lambda f: _read(source_root, f)),
                             (gone, sides.old if sides else None, None)):
        paths = [p for p in paths if p.endswith(_DOTNET_SOURCES)]
        if not paths or (read is None and rev is None):
            continue
        files = _repo_files(repo, rev)
        projects = [f for f in files if f.endswith(dotnet_tools._PROJECT_FILES)]
        if not projects:
            continue
        found, linked = dotnet_tools.build_time_files(files, read or _git_reader(repo, rev))
        out.update({p: why for p in paths if found and dotnet_tools.build_time_project(p, found, projects, linked)})
    return out


# A pyproject.toml's descriptive metadata: what a package index shows, not what is run or configured
# (PEP 621's `[project]` keys, and Poetry's own under `[tool.poetry]`). A change to these alone changes
# no test's outcome, as a change to documentation doesn't -- but for a test reading them: from the file,
# or installed (the distribution's `Summary`, `Classifier`s...).
_PROJECT_METADATA = frozenset({"description", "readme", "keywords", "classifiers", "authors", "maintainers",
                               "license", "license-files", "urls"})
_POETRY_METADATA = frozenset({"description", "readme", "keywords", "classifiers", "authors", "maintainers",
                              "license", "homepage", "repository", "documentation", "urls"})


def _without_metadata(text: str) -> dict | None:
    """The pyproject.toml's tables less their descriptive metadata (`_PROJECT_METADATA`,
    `_POETRY_METADATA`); None when it doesn't parse."""
    import tomllib

    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError):  # (newer tomllib: a key of over 1,000 parts)
        return None
    project = data.get("project")
    if isinstance(project, dict):
        data["project"] = {k: v for k, v in project.items() if k not in _PROJECT_METADATA}
    poetry = data.get("tool", {}).get("poetry") if isinstance(data.get("tool"), dict) else None
    if isinstance(poetry, dict):
        data["tool"]["poetry"] = {k: v for k, v in poetry.items() if k not in _POETRY_METADATA}
    return data


_METADATA_API = re.compile(r"\bimportlib[._]metadata\b"
                           r"|\bfrom\s+importlib\s+import\s*(?:\([^)]*\bmetadata\b|[^\n]*\bmetadata\b)"  # (a list in brackets too)
                           r"|\bpkg_resources\b|\bPKG-INFO\b|\bMETADATA\b")


def pyproject_dist_names(text: str | None) -> set[str]:
    """The distribution names a pyproject.toml declares (`[project]`'s, Poetry's), normalized (PEP 503:
    lower case, runs of `-`, `_` and `.` one `-`); none when it doesn't parse."""
    import tomllib

    try:
        data = tomllib.loads(text or "")
    except (tomllib.TOMLDecodeError, ValueError, RecursionError):
        return set()
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    out: set[str] = set()
    for table in (data.get("project"), tool.get("poetry")):
        name = table.get("name") if isinstance(table, dict) else None
        if isinstance(name, str) and name.strip():
            out.add(_dist_key(name))
    return out


def _dist_key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _reads_dist_metadata(text: str, dists: set[str]) -> bool:
    """Whether Python source `text` may read a distribution of `dists`' installed metadata (names as
    pyproject_dist_names gives them): an API reading it (`importlib.metadata`, `from importlib import
    metadata`, `pkg_resources`, a `METADATA`/`PKG-INFO` file) and one of the names, spelled any way
    the same distribution is (`My.Pkg`, `my_pkg`, `my-pkg`)."""
    if not dists or not _METADATA_API.search(text):
        return False
    flat = _dist_key(text)
    return any(re.search(rf"(?<![a-z0-9]){re.escape(d)}(?![a-z0-9])", flat) for d in dists)


def pyproject_metadata_only(old: str | None, new: str | None) -> bool:
    """Whether a pyproject.toml changed only in its descriptive metadata (description, classifiers,
    authors, urls...), both sides parsed as TOML: then it changes no test's outcome. Not when either
    side is missing (added, deleted, moved) or doesn't parse, nor for any other key -- a version, a
    dependency, an entry point, `requires-python`, `[build-system]`, any other `[tool.*]` table."""
    if old is None or new is None:
        return False
    before, after = _without_metadata(old), _without_metadata(new)
    return before is not None and after is not None and _same_toml(before, after)


def _same_toml(a, b) -> bool:
    """Two parsed TOML values equal in value and in type, all the way down: `1`, `true` and `1.0`
    differ (Python's `==` says they don't), an unchanged `nan` doesn't. Walked with a stack, not
    recursion: a document nested deeper than Python's recursion limit still compares."""
    stack = [(a, b)]
    while stack:
        x, y = stack.pop()
        if type(x) is not type(y):
            return False
        if isinstance(x, dict):
            if x.keys() != y.keys():
                return False
            stack.extend((x[k], y[k]) for k in x)
        elif isinstance(x, list):
            if len(x) != len(y):
                return False
            stack.extend(zip(x, y))
        elif x != y and not (isinstance(x, float) and x != x and y != y):  # (nan: not equal to itself)
            return False
    return True


# A Python file a framework or the interpreter loads by its name or place, not by an import a graph
# sees: a new one keeps the folder fallback (`_new_module_scope`). The interpreter's and pytest's own
# (`__init__.py` changes what a package is, `__main__.py` runs as `python -m`, a conftest is loaded for
# every test below it), a project's entry scripts, and the modules Django and Celery discover in
# each installed app (`models.py`, `admin.py`, `tasks.py`...) and its migrations, commands and tags.
_LOADED_BY_PLACE = frozenset({"__init__.py", "__main__.py", "conftest.py", "manage.py", "wsgi.py", "asgi.py",
                              "models.py", "admin.py", "apps.py", "signals.py", "receivers.py", "tasks.py",
                              "checks.py", "urls.py", "settings.py"})
_LOADED_BY_PLACE_DIRS = frozenset({"migrations", "versions", "alembic", "management", "commands", "templatetags",
                                   "fixtures", "site-packages"})
# A module that may load others by name: its users may load a new file of its folder too
_LOADS_BY_NAME = re.compile(r"\b(?:import_module|__import__|iter_modules|walk_packages|entry_points|load_module"
                            r"|spec_from_file_location|exec_module|run_path|run_module|autodiscover\w*|listdir"
                            r"|scandir|iterdir|glob|find_spec)\b|__path__")
# ...of them, those that go through a folder's modules (not one named module: a package's own name
# loads its `__init__.py`, not a new module beside it)
_LOADS_A_FOLDER = re.compile(r"\b(?:iter_modules|walk_packages|autodiscover\w*|listdir|scandir|iterdir|r?glob|walk)\b|__path__")
# A call through a module that changes the process's state, whatever module it is (the standard
# library's included): `os.umask`, `os.chdir`, `signal.signal`, `logging.basicConfig`, `random.seed`,
# `sys.setrecursionlimit`, `atexit.register`, `codecs.register`, `importlib.import_module`...
_PROCESS_STATE_CALL = re.compile(r"(?:set\w*|install\w*|register\w*|enable|disable|seed|putenv|unsetenv|chdir|umask"
                                 r"|signal|basicConfig|dictConfig|fileConfig|tzset|captureWarnings|freeze|import_module"
                                 r"|reload|simplefilter|filterwarnings|add_\w+|start|patch|addaudithook)$")
# How a module names its own folder (`select_tests`' folder loaders)
_OWN_FOLDER = re.compile(r"__path__|(?<![\"'.\w])(?:__package__|__name__\s*[+,])"
                         r"|Path\(\s*__file__\s*\)(?:\.\w+\(\))*\.(?:parent\b|parents\[\s*0\s*\])|dirname\(\s*(?:[\w.]+\(\s*)*__file__")
# Standard-library modules whose calls compute and return (no process state of theirs to change), and
# the method names that only read: any other call through the standard library may change the
# process (`gettext.textdomain`, `locale.setlocale`, `threading.excepthook = ...`)
_PURE_STDLIB = frozenset({
    "abc", "array", "base64", "binascii", "bisect", "cmath", "collections", "contextlib", "copy", "dataclasses",
    "datetime", "decimal", "difflib", "enum", "fnmatch", "fractions", "functools", "hashlib", "heapq", "html",
    "ipaddress", "itertools", "json", "keyword", "math", "ntpath", "numbers", "operator", "os.path", "pathlib",
    "posixpath", "re", "shlex", "statistics", "string", "struct", "textwrap", "types", "typing", "unicodedata",
    "urllib.parse", "uuid", "weakref"})
_WRITE_CALL = re.compile(r"write\w*|mkdir|makedirs|touch|unlink|remove\w*|rename\w*|rmdir|rmtree|chmod|lchmod|chown"
                         r"|symlink\w*|hardlink\w*|link\w*|open|dump|copy\w*|move|truncate|replace")
_READ_CALL = re.compile(r"(?:get|is|has|find)\w*|startswith|endswith|join|split\w*|r?partition|format|lower|upper"
                        r"|[lr]?strip|replace|encode|decode|keys|values|items|count|index|exists|resolve|absolute"
                        r"|abspath|realpath|dirname|basename|expanduser|cwd|home|read_text|read_bytes|compile")
# A file naming the current folder (run from the root: `Path(".")`, `os.getcwd()`, `Path.cwd()`), and a
# walk going down from it in one statement (`Path.cwd().rglob(...)`, `os.walk(os.getcwd())`)
_CWD = re.compile(r"\bgetcwd\(|\.cwd\(|Path\(\s*(?:[\"']\.?[\"'])?\s*\)")
_WALKS_CWD = re.compile(r"(?:\bgetcwd\(\s*\)|\.cwd\(\s*\)|Path\(\s*(?:[\"']\.?[\"'])?\s*\))[^\n]*?\b(?:rglob|walk|glob)\b"
                        r"|\b(?:walk|rglob|glob)\([^\n]*?(?:getcwd\(|\.cwd\()")
# A discovery that goes down the folders below the one it lists (`walk_packages`, `rglob`, `os.walk`, `**`)
_DISCOVERS_BELOW = re.compile(r"\b(?:walk_packages|rglob|walk|autodiscover\w*)\b|[\"'][^\"'\n]*\*\*")
# ...and what imports what it finds (a glob alone may only read the files: a corpus, a linter)
_IMPORTS_BY_NAME = re.compile(r"\b(?:import_module|__import__|load_module|spec_from_file_location|exec_module|run_path"
                              r"|run_module|autodiscover\w*|walk_packages|entry_points)\b")


# Methods that change the object they're called on: a call to one at import changes shared state
_MUTATORS = frozenset({"append", "extend", "insert", "update", "setdefault", "add", "pop", "popitem", "remove",
                       "discard", "clear", "register", "connect", "subscribe", "install", "patch", "setattr",
                       "delattr", "filterwarnings", "simplefilter", "basicConfig", "seed", "setdefaulttimeout",
                       "setrecursionlimit", "chdir", "putenv", "unsetenv", "addHandler", "setLevel", "set_start_method"})
_GLOBAL_EFFECT_CALLS = frozenset({"setattr", "delattr", "exec", "eval", "compile", "__import__", "globals", "vars",
                                  "breakpoint", "input", "print", "open"})


def _import_effects(text: str | None) -> str:
    """What a Python module's code does as it is imported, beyond defining its own names: "global" when
    it may change shared state (a call whose value is dropped, an assignment to another object's
    attribute or item, a mutating method -- `sys.path.insert`, `REGISTRY[k] = f`, `warnings.filterwarnings`),
    "calls" when it calls code outside the standard library and builtins (a decorator such as
    `@register`, a base class whose `__init_subclass__` may record it, `make()`), else "none" (imports,
    functions and classes, constants built by builtins and the standard library). A file that doesn't
    parse is "none": it fails wherever it is loaded, as its loader's tests see."""
    import ast
    import builtins
    import sys

    try:
        tree = ast.parse(text or "")
    except (SyntaxError, ValueError):
        return "none"
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    safe = {n for n in dir(builtins) if not n.startswith("_")} - _GLOBAL_EFFECT_CALLS
    origin: dict[str, str] = {}  # a name bound to the standard library -> what it names (`osp` -> `os.path`)
    project_names: set[str] = set()  # names bound to anything else imported
    for node in ast.walk(tree):  # names bound to the standard library, wherever they're imported
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in stdlib:
                    origin[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
                else:
                    project_names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in stdlib:
            origin.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
        elif isinstance(node, ast.ImportFrom):
            project_names |= {a.asname or a.name for a in node.names}
    safe |= set(origin)
    # ...but not a name the module binds to anything else (`from pkg import register as list`, `def open`)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            safe -= {(a.asname or a.name).split(".")[0] for a in node.names if a.name.split(".")[0] not in stdlib}
        elif isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").split(".")[0] not in stdlib):
            safe -= {a.asname or a.name for a in node.names}
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            safe.discard(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            safe.discard(node.id)
    bound: dict[str, int] = defaultdict(int)  # how many times the module binds each name in its own scope
    pending = list(tree.body)
    while pending:
        n = pending.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound[n.name] += 1
            pending += [*n.decorator_list, *getattr(n, "bases", ())]  # (not its body: another scope)
            continue
        if isinstance(n, ast.Lambda):
            continue
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            bound[n.id] += 1
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                bound[(a.asname or a.name).split(".")[0]] += 1
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            for name in n.names:
                bound[name] += 2  # (bound from inside a function too)
        pending.extend(ast.iter_child_nodes(n))
    # (a function or class of its own: what it does, unless the name is bound to something else too)
    local_functions = {n.name: n for n in tree.body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and bound[n.name] == 1}
    local_classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef) and bound[n.name] == 1}
    own_object: set[str] = set()  # (`self` in a constructor of its own run as it loads: a new object)
    entered: set[str] = set()
    reading_nested: list[bool] = []
    # (what building one runs: its constructors, and the attribute hooks they go through)
    constructing = {"__new__", "__init__", "__post_init__", "__setattr__", "__getattribute__", "__getattr__", "__delattr__"}
    # a class of its own whose instances run only generated code (no `__init__`, `__post_init__`,
    # `__new__`... of its own; its bases and decorators the standard library's): building one at
    # import (`TOOLS = (Tool("go"), ...)`) calls nothing of the project's
    hooks = {"__init__", "__new__", "__post_init__", "__init_subclass__", "__set_name__", "__call__",
             "__setattr__", "__getattr__", "__getattribute__", "__hash__", "__eq__", "__class_getitem__"}

    def root_of(e) -> str | None:
        while isinstance(e, (ast.Attribute, ast.Call, ast.Subscript)):
            e = e.func if isinstance(e, ast.Call) else e.value
        return e.id if isinstance(e, ast.Name) else None

    for node in tree.body:
        if (isinstance(node, ast.ClassDef) and not node.keywords
                and all(root_of(b) in safe for b in node.bases) and all(root_of(d) in safe for d in node.decorator_list)
                and not any(isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name in hooks
                            for m in node.body)
                and not any(isinstance(m, ast.Assign) and any(isinstance(t, ast.Name) and t.id in hooks for t in m.targets)
                            for m in node.body)):
            safe.add(node.name)
    effect = "none"

    def root(e) -> str | None:
        while isinstance(e, (ast.Attribute, ast.Call, ast.Subscript)):
            e = e.func if isinstance(e, ast.Call) else e.value
        return e.id if isinstance(e, ast.Name) else None

    def expr(e) -> None:
        """An expression evaluated at import: its calls (not inside a lambda, run later)."""
        nonlocal effect
        stack = [e] if e is not None else []
        while stack:
            n = stack.pop()
            if isinstance(n, ast.Lambda):
                stack += [*n.args.defaults, *[d for d in n.args.kw_defaults if d is not None]]
                continue
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr in _MUTATORS:
                    effect = "global"
                elif isinstance(f, ast.Name) and f.id in _GLOBAL_EFFECT_CALLS:
                    effect = "global"
                elif isinstance(f, ast.Attribute) and _PROCESS_STATE_CALL.match(f.attr):
                    effect = "global"  # (`os.umask(0)`, `signal.signal(...)`, `logging.basicConfig()`)
                elif root(f) in origin and not pure(f):
                    effect = "global"  # (a standard-library call not known only to compute)
                elif isinstance(f, ast.Attribute) and root(f) in local_classes:
                    method(root(f), f.attr)  # (a method of a class of its own: what it does)
                elif isinstance(f, ast.Name) and f.id in local_functions:
                    if f.id not in entered:  # a function of its own run as it loads: what that does
                        entered.add(f.id)
                        read_body(local_functions[f.id])
                elif isinstance(f, ast.Name) and f.id in local_classes and f.id not in safe:
                    # a class of its own built as it loads: its constructors run now (what they do), and
                    # a base's of the project's
                    if f.id not in entered:
                        entered.add(f.id)
                        for m in local_classes[f.id].body:
                            if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name in constructing:
                                read_body(m, method=True)
                    if effect == "none":
                        effect = "calls"
                elif root(f) not in safe and effect == "none":
                    effect = "calls"
                # (a callback handed on may run now -- not one a plain class of its own only stores:
                # `Tool("go", _has_go)` runs only generated code)
                stored = isinstance(f, ast.Name) and f.id in local_classes and f.id in safe
                for a in [] if stored else [*n.args, *[k.value for k in n.keywords]]:
                    r = root(a) if isinstance(a, (ast.Name, ast.Attribute)) else None
                    if isinstance(a, ast.Name) and a.id in local_functions and a.id not in entered:
                        entered.add(a.id)
                        read_body(local_functions[a.id])
                    elif r in local_classes and isinstance(a, ast.Attribute):
                        method(r, a.attr)
                    elif r in project_names and effect == "none":
                        effect = "calls"
            elif isinstance(n, ast.NamedExpr):
                pass
            stack.extend(ast.iter_child_nodes(n))

    def target(t) -> None:
        nonlocal effect
        if isinstance(t, (ast.Tuple, ast.List)):
            for x in t.elts:
                target(x)
        elif isinstance(t, ast.Starred):
            target(t.value)
        elif isinstance(t, (ast.Attribute, ast.Subscript)) and isinstance(t.value, ast.Name) and t.value.id in own_object:
            expr(t.value)  # (`self.x = ...` in a constructor of its own)
        elif not isinstance(t, ast.Name):  # another object's attribute or item
            effect = "global"

    def method(cls: str, name: str) -> None:
        """A method of a class of its own called as it loads (`Registry.add(x)`): its body; one it
        doesn't define (inherited) is a call of code not read."""
        nonlocal effect
        defs = [m for m in ast.walk(local_classes[cls]) if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                and m.name == name]
        other = any((isinstance(m, ast.Name) and isinstance(m.ctx, ast.Store) and m.id == name)
                    or (isinstance(m, (ast.Import, ast.ImportFrom))
                        and any((a.asname or a.name).split(".")[0] == name for a in m.names))
                    for m in ast.walk(local_classes[cls]))
        if (not defs or other) and effect == "none":
            effect = "calls"  # (inherited, or bound otherwise: code not read)
        if f"{cls}.{name}" not in entered:
            entered.add(f"{cls}.{name}")
            for fn in defs:  # (each: an overload's stub, a conditional one -- whichever Python binds)
                read_body(fn)

    def pure(f) -> bool:
        """Whether a call through the standard library only computes: its module's (`re.compile`,
        `os.path.join`) or a method that reads (`os.environ.get`, `sys.platform.startswith`)."""
        attrs = []
        e = f
        while isinstance(e, (ast.Attribute, ast.Call, ast.Subscript)):
            if isinstance(e, ast.Attribute):
                attrs.append(e.attr)
            e = e.func if isinstance(e, ast.Call) else e.value
        dotted = ".".join([origin.get(e.id, e.id)] + attrs[::-1]) if isinstance(e, ast.Name) else ""
        last = dotted.rsplit(".", 1)[-1]
        if _WRITE_CALL.fullmatch(last):
            return False  # (`Path(p).write_text(...)`, `json.dump(x, f)`: whatever module)
        if any(dotted == m or dotted.startswith(m + ".") for m in _PURE_STDLIB):
            return True
        return bool(_READ_CALL.fullmatch(last))

    def decorators(n) -> None:
        nonlocal effect
        for d in n.decorator_list:
            expr(d)
            if isinstance(d, ast.Call):
                continue
            if isinstance(d, ast.Name) and d.id in local_functions:
                if d.id not in entered:  # (a decorator of its own, applied as it loads: what it does, and
                    entered.add(d.id)    # the wrapper it returns, which may run in place of what it wraps)
                    read_body(local_functions[d.id], nested=True)
            elif root(d) in origin and not pure(d):
                effect = "global"  # (`@atexit.register`: applied as it loads, a standard-library call)
            elif root(d) not in safe and effect == "none":
                effect = "calls"  # (a bare `@register` is applied as it loads too)

    def read_body(fn, method: bool = False, nested: bool = False) -> None:
        """A function of its own called as the module loads: its statements as if at the top (its
        own names assigned are its locals; `global` ones aren't). `method`: a constructor, whose
        first parameter is the new object (setting its attributes changes nothing shared). `nested`:
        the functions it defines too (a decorator's wrapper, which runs in place of what it wraps)."""
        nonlocal effect
        if any(isinstance(x, (ast.Global, ast.Nonlocal)) for x in ast.walk(fn)):
            effect = "global"
            return
        a = fn.args
        first = (a.posonlyargs + a.args)[:1]
        outer = set(own_object)  # (each function's own: a callee's `self` is another object)
        own_object.clear()
        if method and first:
            own_object.add(first[0].arg)
        # its parameters and locals are its own names: not the builtins or modules they may shadow
        own = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg] if x is not None}
        own |= {x.id for x in ast.walk(fn) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
        shadowed_safe, shadowed_origin = safe & own, {k: origin.pop(k) for k in own & set(origin)}
        safe.difference_update(own)
        # ...nor the module's functions and classes they may shadow (`def load(compute=activate)`)
        shadowed_fns = {k: local_functions.pop(k) for k in own & set(local_functions)}
        shadowed_cls = {k: local_classes.pop(k) for k in own & set(local_classes)}
        # what it is called through: a decorator's wrapper runs, not only its body
        for d in fn.decorator_list:
            if isinstance(d, ast.Name) and d.id in local_functions and d.id not in entered:
                entered.add(d.id)
                read_body(local_functions[d.id], nested=True)
            elif not (root(d) in shadowed_safe | safe and (root(d) not in origin or pure(d))) and effect == "none":
                effect = "calls"
        reading_nested.append(nested)
        block(fn.body)
        reading_nested.pop()
        safe.update(shadowed_safe)
        origin.update(shadowed_origin)
        local_functions.update(shadowed_fns)
        local_classes.update(shadowed_cls)
        own_object.clear()
        own_object.update(outer)

    def function(n) -> None:
        decorators(n)
        a = n.args
        for d in [*a.defaults, *[x for x in a.kw_defaults if x is not None]]:
            expr(d)
        if not has_future:  # annotations are evaluated as it loads
            for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if x is not None:
                    expr(x.annotation)
            expr(n.returns)

    def block(body) -> None:
        nonlocal effect
        for n in body:
            if effect == "global":
                return
            if isinstance(n, (ast.Import, ast.ImportFrom, ast.Pass, ast.Global, ast.Nonlocal)):
                continue
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function(n)
                if reading_nested and reading_nested[-1]:
                    read_body(n, nested=True)
            elif isinstance(n, ast.ClassDef):
                decorators(n)
                for x in [*n.bases, *[k.value for k in n.keywords]]:
                    expr(x)
                if n.bases or n.keywords:  # a base's __init_subclass__ or metaclass runs as it is defined
                    for x in [*n.bases, *[k.value for k in n.keywords]]:
                        if root(x) not in safe and effect == "none":
                            effect = "calls"
                block(n.body)
            elif isinstance(n, ast.Expr):
                if not isinstance(n.value, ast.Constant):  # (a docstring)
                    effect = "global"  # a call whose value is dropped is run for what it does
            elif isinstance(n, ast.Return):
                expr(n.value)
            elif isinstance(n, ast.AugAssign):  # `HANDLERS += [...]` changes an imported list in place
                effect = "global"
            elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    target(t)
                expr(n.value)
                if isinstance(n, ast.AnnAssign) and not has_future:
                    expr(n.annotation)
            elif isinstance(n, ast.Delete):
                for t in n.targets:
                    target(t)
            elif isinstance(n, (ast.Raise, ast.Assert)):  # (fails its loader, whose tests see it)
                for x in ast.iter_child_nodes(n):
                    expr(x)
            elif isinstance(n, (ast.If, ast.While)):
                expr(n.test)
                block(n.body)
                block(n.orelse)
            elif isinstance(n, ast.Try) or type(n).__name__ == "TryStar":
                block(n.body)
                for h in n.handlers:
                    expr(h.type)
                    block(h.body)
                block(n.orelse)
                block(n.finalbody)
            else:  # for, with, match, raise, assert, ...: code run for what it does
                effect = "global"

    has_future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
                     and any(a.name == "annotations" for a in n.names) for n in tree.body)
    block(tree.body)
    return effect


def _new_module_scope(path: str, read) -> bool:
    """Whether a new Python file is one only an import, or a loader naming its folder, can run
    (`select_tests`' new-module rule): a module of a regular package (its folder has an `__init__.py`,
    so it can't shadow a top-level module), not named as the standard library's, not a test or a
    test suite's file, and not one a framework or the interpreter loads by its name or place
    (`_LOADED_BY_PLACE`, `_LOADED_UNMEASURED`). `read`: path -> text, None when absent."""
    import sys

    folder, name = posixpath.split(path)
    stem = posixpath.splitext(name)[0]
    parts = folder.split("/") if folder else []
    if (not path.endswith(".py") or name in _LOADED_BY_PLACE or name in _LOADED_UNMEASURED
            or any(p in _LOADED_BY_PLACE_DIRS or p.lower() in _DATA_DIRS for p in parts)
            or looks_like_test_file(path) or _TEST_FILE.search(path) or stem.startswith("test")
            or stem in sys.stdlib_module_names or not folder):
        return False
    return read(posixpath.join(folder, "__init__.py")) is not None


def _shadowed_module(graph, path: str, source_root, old_root) -> str | None:
    """A Python file new in the change at the top of an import path (its folder no package: the root,
    `src/`, a scripts or tests folder pytest puts on the path) and named as a module the code may
    import from outside the repository -- the standard library's, one installed here, or one the
    graph has as external: that module's name, else None."""
    import importlib.util
    import sys

    folder, name = posixpath.split(path)
    stem = name[:-3] if name.endswith(".py") else None
    if (not stem or not stem.isidentifier() or old_root is None or _read(old_root, path) is not None
            or _read(source_root, path) is None or _read(source_root, posixpath.join(folder, "__init__.py")) is not None):
        return None
    if stem in sys.stdlib_module_names:
        return f"the standard library's {stem}"
    try:
        if importlib.util.find_spec(stem) is not None:
            return f"the installed {stem}"
    except (ImportError, ValueError):
        return f"the installed {stem}"
    if graph.ro_query("MATCH (m:Module {id: $id}) RETURN m.id LIMIT 1", {"id": f"extern://python/{stem}"}).result_set:
        return f"the external {stem}"
    return None


def select_tests(graph, changed: dict[str, list[tuple[int, int]]], source_root: str | None = None,
                 test_list: Iterable[str] | None = None, project: str | None = None, old_root=None,
                 declared_tests: Iterable[str] = (), test_patterns: Iterable[str] = (),
                 cases: bool = False, repo: str | None = None, sides=None,
                 gone_in: set[str] | None = None) -> Selection:
    """See the module docstring. `source_root`, the checkout the diff's new side is in (or a reader
    of it, see `_read`), lets a change
    to comments outside any function select nothing. `test_list`, the runner's own list of its tests
    (`read_test_list`), says which functions are tests instead of their names and files. `project`:
    the project the diff is of, in a graph shared by several repositories. `old_root`, the diff's
    old side (as `source_root`), lets a JavaScript lockfile change run only the tests of the
    workspaces whose dependencies moved (see lockfiles.py); without it, every test.
    `declared_tests`: the changed files a runner declares as its tests and will take
    (`declared_test_files`). Each runs itself (`add_test_files`), so it is not also a change to
    its folder: the folder's other tests are not selected for it. `test_patterns`: a runner's
    `tests` patterns (.auryn/tests.toml): a deleted file they name was a test, which leaves nothing
    to run -- as does one the resync marked lost (`_lost_tests`).

    `cases`: a pytest test only some parameter cases of which ran a changed function is selected by
    those cases' ids (`path::test_x[a]`), not whole -- for a runner that will also run the cases the
    recording never measured: with the runner's list (`test_list`) they are added by id; else the
    caller hands `Selection.measured_cases` on (the selection plugin's `auryn_cases.txt`). Off, every
    test is selected whole, as before.

    `repo`, the folder the diff was taken in, and `sides`, what it asked for (impact.DiffSides): with
    both, the graph's lines are moved to the diff's new side first (see _on_new_side).

    `gone_in`: only the code removed from these files since the coverage (`_gone_ran`) selects the
    tests that ran it -- the change's own files, when the base's changes since were tested where they
    landed (`tests-for --own-changes`). None: from any file."""
    head = _HEAD_FIXTURES.set((source_root, {}))
    try:
        return _select_tests(graph, changed, source_root, test_list, project, old_root, declared_tests, test_patterns,
                             cases, repo, sides, gone_in)
    finally:
        _HEAD_FIXTURES.reset(head)


def _select_tests(graph, changed: dict[str, list[tuple[int, int]]], source_root: str | None = None,
                  test_list: Iterable[str] | None = None, project: str | None = None, old_root=None,
                  declared_tests: Iterable[str] = (), test_patterns: Iterable[str] = (),
                  cases: bool = False, repo: str | None = None, sides=None,
                  gone_in: set[str] | None = None) -> Selection:
    """select_tests, the fixtures of the new side read from its files (_HEAD_FIXTURES)."""
    import fnmatch

    sel = Selection()
    case_lists: dict[str, list[str]] = {}  # a test selected by some of its cases -> its measured cases

    def by_case(tids, kept, only) -> list[str]:
        """A covering test's ids: with `cases`, those of the cases that ran the code (`_only`), when
        that's not every one of them."""
        tids = list(tids or ())
        if not (cases and kept and only is not None and len(tids) == 1):
            return tids
        kept = list(kept)
        case_lists[tids[0]] = kept
        return [f"{tids[0]}[{kept[i]}]" for i in sorted(_decode_cases(only, len(kept)))]
    declared = set(declared_tests)
    test_patterns = list(test_patterns)
    spans = callable_spans(graph, project)
    modules = module_nodes(graph, project)
    decl_spans = declaration_spans(graph, project)
    touched: set[str] = set()  # changed, by the graph's own lines
    unplaced: set[str] = set()  # those of them with no sure line on the new side
    on_a_line: set[str] = set()  # the functions a changed line of the new side is in
    removed_outside: dict[str, int] = {}  # see _on_new_side
    if repo and sides:
        touched, unplaced, unknown = _on_new_side(graph, changed, spans, decl_spans, repo, sides, source_root, old_root,
                                                  removed_outside)
        sel.stale_files = sorted(unknown)
        touched |= _lost_tails(changed, spans, sides, source_root, old_root, unknown)
        touched |= _moved_decorators(changed, spans, sides, source_root, unknown)
        # which of their lines changed isn't known: all of them did, for every rule below (setup, a
        # test's base class, code no test runs), each function as the graph has it
        # (a Go file's build-constraints marker stays: its package's tests run too)
        changed = {**changed, **{p: [r for r in changed[p] if r == BUILD_CONSTRAINTS]
                                 + [(1, max([len((_read(source_root, p) or "").split("\n"))]
                                            + [s.hi for s in (*spans.get(p, ()), *decl_spans.get(p, ()))]))]
                                 for p in unknown}}
    measured_paths: set[str] | None = None

    def measured_set() -> set[str]:
        """The files any test was seen to run code of (a function, or the file's own node), and
        every folder above them ("" for the root): what the coverage run measured."""
        nonlocal measured_paths
        if measured_paths is None:
            where = {x.id: p for p, xs in spans.items() for x in xs} | {m: p for p, m in modules.items()}
            ran = {i for (i,) in graph.ro_query(f"MATCH ()-[:{COVERS}]->(n:Entity) RETURN DISTINCT n.id").result_set}
            ran |= {i for (i,) in graph.ro_query(  # code that ran as the tests loaded it
                "MATCH (n:Entity) WHERE n._import_time = true RETURN n.id").result_set}
            files = {where[i] for i in ran if i in where}
            out = set(files)
            for f in files:
                while f:
                    f = posixpath.dirname(f)
                    out.add(f)
            measured_paths = out
        return measured_paths

    measured_files: dict[str, bool] = {}

    def measured(path: str) -> bool:
        """Whether a test was seen to run code of `path`: an index seek per node of the file, not
        the whole-graph scan the folder climb needs (measured_set)."""
        if measured_paths is not None:
            return path in measured_paths
        if path not in measured_files:
            ids = [x.id for x in spans.get(path, ())] + ([modules[path]] if path in modules else [])
            measured_files[path] = bool(ids) and bool(graph.ro_query(
                f"UNWIND $ids AS id MATCH (n:Entity {{id: id}}) WHERE n._import_time = true "
                f"OR ()-[:{COVERS}]->(n) RETURN n.id LIMIT 1", {"ids": ids}).result_set)
        return measured_files[path]

    tree: set[str] | None = None

    def untested(path: str) -> bool:
        """A module every runner's coverage measured, no line of which a test ran (`untested_files`):
        no test runs it -- a script nothing imports (#1240). A change to it is code no test runs,
        flagged (`uncovered`), not a file outside what the coverage saw (the folder's tests, or every
        test at the top). Not a file run where coverage doesn't measure it (`_LOADED_UNMEASURED`), nor
        a dependency manifest or a runner's config."""
        nonlocal tree
        if path not in modules or measured(path):
            return False
        if tree is None:
            tree = untested_files(graph, project)
        return path in tree and _may_be_untested(path)

    user_texts: dict[str, str] = {}  # the files tests ran code of, and the tests' own, read once: for select_users
    users_done: set[tuple[str, bool]] = set()
    derived: dict[str, dict[str, set[str]]] = {}  # a language -> {a name -> the names declared from it} (select_users)

    def select_users(path: str, macros: bool = True) -> None:
        if (path, macros) in users_done or (path, True) in users_done:  # (once a file: the same answer)
            return
        users_done.add((path, macros))
        if _declarative(path) is not None:  # read by name, function by function (refer_declarations)
            if path in decl_resolved:
                return
            outside = [p for lo, hi in changed.get(path, ()) for p in _outside_spans(lo, hi, with_bodies(path))]
            if old_side_outside(path):  # (a deletion beside a function too: every range, read by name)
                outside = list(changed.get(path, ()))
            if not outside or refer_declarations(path, outside) is not None:  # (inside functions only: their own names)
                return
        """What a change to declarations of `path` (a constant, a macro: no line coverage measures
        them, and a compiled language puts them in the code that uses them) may change though no
        line of `path` runs. The tests that ran code of the files importing or including `path`;
        and, by a word match of the names of its constants and macros (a graph may have no imports
        between the files: Rust's `use`), the tests that ran code naming one, and the tests whose
        own files name one. `macros`: a change outside its functions, where a macro is defined."""
        users: set[str] = set()
        if mid := modules.get(path):
            users |= {f for (m, f) in graph.ro_query(
                f"MATCH (m)-[:IMPORTS|INCLUDES*1..{_STATIC_DEPTH}]->(:Entity {{id: $id}}) "
                "RETURN DISTINCT m.id, coalesce(m.path, m.file_path)", {"id": mid}).result_set
                if f and in_project(m, project) and f in measured_set()}
        # the constants on a changed line, the graph's moved to the diff's new side (_on_new_side: one
        # with no line there is one the change touched); every one when the lines can't be moved.
        # Every macro (the graph's lines of one are its last sync's)
        ranges = changed.get(path, ())
        consts = [d for d in decl_spans.get(path, ()) if not (repo and sides) or d.lo < 0
                  or any(d.lo <= hi and d.hi >= lo for lo, hi in ranges)]
        consts_by_id = {d.id: d.name for d in consts}
        names = {consts_by_id[i] for (i,) in _rows(  # (a C# `const` is a Field that is_const)
            graph, "UNWIND $ids AS id MATCH (d:Entity {id: id}) WHERE d:Const OR d.is_const = true RETURN d.id",
            list(consts_by_id))}
        if macros:  # the graph's (C's), and by the source (a Rust `macro_rules!`, which the graph lacks)
            names |= {n for (n,) in graph.ro_query(
                "MATCH (f:File)-[:DEFINES]->(d:Macro) WHERE f.path = $p OR f.file_path = $p "
                "RETURN DISTINCT d.name", {"p": path}).result_set if n}
            names |= _macro_names(_read(source_root, path)) | _macro_names(_read(old_root, path))
        new_text, old_text = _read(source_root, path), _read(old_root, path)
        # one added or removed (its users: tests still naming a removed one), wherever the change is
        names |= _macro_names(new_text) ^ _macro_names(old_text)
        # what the changed lines declare, on both sides (a removed or renamed constant, an enum's
        # variant, a type, a re-export), by the text: the graph has the new side's, and not every kind
        names |= _declared_in(new_text, ranges)  # (a whole statement: a line inside a `pub use a::{` ... `};`)
        names |= _removed_declarations(old_text, new_text)
        outside = [(lo, hi) for lo, hi in ranges  # (lines outside every function: a function's own are its code)
                   if any(not any(sp.lo <= n <= sp.hi for sp in spans.get(path, ())) for n in range(lo, hi + 1))]
        # ...and the enum or struct a changed line outside a function is in (a discriminant, a field:
        # `size_of::<T>()`, `offset_of!` in code that runs, though no line of this file does), by the
        # text of each side: the graph's lines are its last sync's
        names |= _enclosing_types(new_text, outside) | _enclosing_types(old_text, _old_changed(old_text, new_text))
        # (one the old side lacks is new: no code the change left alone can name it, and the changed
        # code selects its own tests -- a new file's declarations, all of them)
        old_words = set(_IDENT.findall(old_text)) if old_text else set()  # (no old side given: none is new)
        names = {n for n in (n.rsplit(".", 1)[-1] for n in names if n) if old_root is None or n in old_words} - _KEYWORDS
        direct = set(names)  # (the rest derive from them, declared elsewhere: by their own words)
        if names:  # ...and what any file declares from one, in any file: `pub use search::DEPTH as LEVEL`,
            # `pub const LEVEL: usize = search::DEPTH;` -- and so on (a module no test runs between)
            kin = _language_of(path)  # (in its own language's files: another's names are another's)
            if kin not in derived:
                derived[kin] = _derivations(_read(source_root, f) or "" for f in sorted(set(spans) | set(modules))
                                            if _language_of(f) == kin)
            todo = list(names)
            while todo:
                for d in derived[kin].get(todo.pop(), ()):
                    if d not in names:
                        names.add(d)
                        todo.append(d)
        if names:
            if not user_texts:
                tests = {r.split("::", 1)[0] for tids in _marked(graph, project) for r in tids}
                tests |= _test_sources(graph, project)
                tests |= set(listed.by_file) if listed is not None else set()
                user_texts.update((f, _without_comments(_read(source_root, f) or "", f)) for f in sorted(
                    tests | {f for f in set(spans) | set(modules) if f in measured_set()}))
            # a name another file declares too (a `struct Written` of its own) is this file's only
            # where the code also names this file's module: `vector::insert::Written`, `insert::*`
            shared = {n for (n,) in graph.ro_query(
                "UNWIND $names AS n MATCH (f:File)-[:DEFINES]->(d:Entity {name: n}) "
                "WHERE coalesce(f.path, f.file_path) <> $p RETURN DISTINCT n", {"names": sorted(direct), "p": path}).result_set}
            stem = posixpath.splitext(posixpath.basename(path))[0]
            module = posixpath.basename(posixpath.dirname(path)) if stem in ("mod", "index", "__init__", "lib") else stem
            word = _words(names - shared)
            either = _words(shared) if shared else None
            in_module = _words({module}) if module else None
            naming = {f for f, text in user_texts.items() if f != path and (
                (names - shared and word.search(text))
                or (either is not None and either.search(text) and (in_module is None or in_module.search(text))))}
            users |= {f for f in naming if f in measured_set()}
            sel.add([r for r in _tests_in_files(graph, spans, naming, listed, project) if live(r) and _runnable(r, listed)],
                    f"names a constant of {path}, which no test runs")
        users.discard(path)
        ids = [x.id for f in sorted(users) for x in spans.get(f, ())] + [modules[f] for f in sorted(users) if f in modules]
        for rows in _chunks(ids, 500):
            for (tids,) in graph.ro_query(
                    f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) RETURN DISTINCT t.test_ids",
                    {"ids": rows}).result_set:
                sel.add([r for r in tids or () if live(r)], f"runs code using {path}, which no test runs")

    decl_resolved: set[str] = set()  # files whose changes outside any function were read by name
    const_lines: dict[str, set[int]] = {}
    load_readers: dict[str, Span] = {}  # functions a change outside any function reaches (read by them)  # Python lines of plain data its functions read (resolve_constants)
    headers_removed: set[str] = set()  # ... of those, the files whose base had a function's header changed
    decl_texts: dict[str, tuple[str, list[str], list[frozenset[str]]] | None] = {}

    def decl_text(f: str) -> tuple[str, list[str], list[frozenset[str]]] | None:
        """A declarative source: its text, its lines with comments and literals blanked, each line's words."""
        if f not in decl_texts:
            text = _read(source_root, f)
            if text is None:
                decl_texts[f] = None
            else:
                code = _decl_context(text, f).code
                decl_texts[f] = (text, code, [frozenset(_IDENT.findall(x)) for x in code])
        return decl_texts[f]

    def seen_by_coverage(path: str) -> bool:
        """The coverage saw the file: a test ran code of it, or every report measured it and none ran it."""
        return measured(path) or untested(path)

    def in_artifact(path: str, seen: frozenset[str] = frozenset()) -> bool:
        """Built into what the coverage measured. Seen by the coverage; or, for a file it didn't see (new
        since, or with no function: a `mod.rs`), declared by a file that is (`mod x;`, with no `#[cfg]`
        or `#[path]` on it), or one of whose other modules the coverage saw. Not a target of its own
        (a binary a test may start), not a module built only under a feature."""
        if seen_by_coverage(path):
            return True
        lang = _declarative(path)
        if lang is None:
            return False
        if any(seen_by_coverage(f) for f in lang.modules_of(path, _read(source_root, path))):
            return True  # (it declares a module the coverage saw: it is built, a crate's root too)
        folder, base = posixpath.split(path)
        stem = posixpath.basename(folder) if base == "mod.rs" else posixpath.splitext(base)[0]
        for parent in lang.parent(path):
            text = _read(source_root, parent)
            if text is None or parent in seen or parent == path:
                continue
            declared = lang.declared_modules(text)
            if stem not in declared:
                continue
            if declared[stem] is None:  # (built only under a feature, or from another path)
                return False
            if seen_by_coverage(parent) or any(seen_by_coverage(f) for f in lang.modules_of(parent, text)):
                return True
            return in_artifact(parent, seen | {path})
        return False

    placed: dict[str, tuple[dict[str, tuple[int, int]], list[tuple[int, int]]]] = {}

    def old_side_outside(f: str) -> bool:
        """Whether the change replaced or deleted old lines of `f` outside every function of the old
        side (a declaration deleted right above a function: the new side's line is the function's)."""
        old_text = _read(old_root, f) if old_root is not None else None
        if not old_text:
            return False
        old_fn = _block_function_lines(old_text, f)
        return any(k not in old_fn for lo, hi in _old_changed(old_text, _read(source_root, f)) for k in range(lo, hi + 1))

    def with_bodies(f: str) -> list[Span]:
        """`f`'s function spans, less a trait's functions with no body (`fn f(..);`, by the text at
        the graph's lines): a declaration, read by name -- no test runs it."""
        got = decl_text(f)
        if not got:
            return spans.get(f, [])
        code = _decl_context(got[0], f).code
        return [sp for sp in spans.get(f, ()) if "{" in "".join(code[sp.lo - 1:sp.hi])]

    def place_functions(f: str) -> tuple[dict[str, tuple[int, int]], list[tuple[int, int]]]:
        """Where `f`'s functions the graph holds are in the text read (by name, the nearest block: the
        graph's lines are its last sync's, the text may be another version's), and the function
        blocks of the text the graph may hold no node for (more blocks of a name than nodes: an
        impl's for a tuple, a nested function -- what runs them is the file's coverage)."""
        if f not in placed:
            got = decl_text(f)
            blocks = [b for b in _decl_context(got[0], f).blocks if b.kind == "fn"] if got else []
            by_name: dict[str, list[_Block]] = defaultdict(list)
            for b in blocks:
                by_name[b.name].append(b)
            where: dict[str, tuple[int, int]] = {}
            count: dict[str, int] = defaultdict(int)
            for sp in spans.get(f, ()):
                near = min(by_name.get(sp.name, ()), key=lambda b: abs(b.head - sp.lo), default=None)
                sig = "".join(_decl_context(got[0], f).code[sp.lo - 1:sp.hi]) if got else "{"
                if "{" not in sig and (near is None or (sig.rstrip().endswith(";") and re.search(
                        rf"\bfn\s+{re.escape(sp.name)}\b", sig))):
                    continue  # (a trait's function with no body, `fn f(..);`: a declaration, which no test runs)
                count[sp.name] += 1
                where[sp.id] = (near.head, near.close) if near is not None else (sp.lo, sp.hi)
            loose = [(b.head, b.close) for name, bs in by_name.items() if len(bs) > count[name] for b in bs]
            placed[f] = (where, loose)
        return placed[f]

    def declaration_readers(path: str, names: set[str], local: set[tuple[str, str]],
                            added: frozenset[tuple[str, str]] = frozenset()
                            ) -> tuple[list[Span], set[str], dict[str, dict[str, Span]]]:
        """The functions naming a changed declaration of `path`, in its language's files where the name
        can mean it (`lang.sees`: its own module's, or a file importing the name): by name (and what is
        declared from one, however deep: a field of its type, an alias, a re-export -- each a
        declaration naming it), the functions of an impl block whose header names one, and those of
        `path` reading a name a changed import binds. And the files where an item a macro writes names
        one (what the macro writes holds no function node: its coverage is the file's)."""
        lang = _declarative(path)
        files = sorted(f for f in set(spans) | set(modules) if _declarative(f) is lang)
        texts = {f: got for f in files if (got := decl_text(f)) is not None}
        words_of = {f: frozenset().union(*got[2]) if got[2] else frozenset() for f, got in texts.items()}
        macro_files: set[str] = set()
        bodies: list[tuple[str, int, int]] = []
        outer: dict[str, dict[str, Span]] = {}  # a reader -> the functions around it

        # a trait's function, called on a value (`w.held(1)`): visible where its trait is
        trait_of: dict[str, str] = {}
        if path in texts:
            ctx_home = _decl_context(texts[path][0], path)
            for b in ctx_home.blocks:
                if b.kind == "trait":
                    for k in range(b.open, min(b.close, len(ctx_home.code)) + 1):
                        for fn in re.findall(r"\bfn\s+([A-Za-z_]\w*)", ctx_home.code[k - 1]):
                            trait_of.setdefault(fn, b.name)

        def meant(f: str, pending: set[tuple[str, str]]) -> frozenset[str]:
            """The names of `pending` ((name, declaring file)) that `f`'s code may mean."""
            here = words_of[f]

            def sees(n: str, home: str) -> bool:
                home_text = texts[home][0] if home in texts else ""
                return lang.sees(f, texts[f][0], n, home, home_text) or (
                    home == path and n in trait_of and lang.sees(f, texts[f][0], trait_of[n], home, home_text))
            return frozenset(n for n, home in pending if n in here and sees(n, home))

        every: set[tuple[str, str]] = {(n, path) for n in names}
        # a changed import's name read in its scope by more than a function's code: a declaration
        # naming it (`Op(OrApplyOp<'a>)`: what it declares, in turn), an impl block's header (`impl
        # Optimizer {`: its functions), or code calling a trait's methods (`x.optimize()`, naming no
        # trait: every function of the scope, as for a name nothing in it names)
        scoped: list[tuple[int, int, str | None]] = []
        if local and path in texts:
            text_p, code_p, words_p = texts[path]
            ctx_p = _decl_context(text_p, path)
            where_p, _loose_p = place_functions(path)
            infn = {k for lo, hi in where_p.values() for k in range(lo, hi + 1)}
            holders = [b for b in ctx_p.blocks if b.kind in ("mod", "fn")]
            for scope, name in local:
                ranges = [(1, len(code_p))] if not scope else [(b.open, b.close) for b in holders if b.header == scope]
                for a, z in ranges:
                    if name == "*":
                        scoped.append((a, z, None))
                        continue
                    named = [k for k in range(a, min(z, len(words_p)) + 1) if name in words_p[k - 1]
                             and _names_unqualified([code_p[k - 1]], name)
                             and not re.match(r"\s*(?:pub(?:\([^)]*\))?\s+)?use\b", code_p[k - 1])]
                    trait = re.compile(rf"\bimpl\b[^{{;]*\b{re.escape(name)}\b[^{{;]*\bfor\b|\b(?:dyn|impl)\s+{re.escape(name)}\b"
                                       rf"|(?<!:):\s*{re.escape(name)}\b|\+\s*{re.escape(name)}\b")
                    known_type = re.compile(rf"\b(?:struct|enum|union|type)\s+{re.escape(name)}\b")
                    if not named and ((scope, name) in added or not lang.may_be_trait(name)):
                        pass  # (nothing names it: a new trait's import only lets a call compile, and a
                        # module's or a function's binding no code reads is no one's)
                    elif not named or any(trait.search(code_p[k - 1]) for k in named) or (
                            (scope, name) not in added and lang.may_be_trait(name)
                            and not any(known_type.search("\n".join(_decl_context(t[0], g).code))
                                        for g, t in texts.items())):
                        # (a trait rebound, or what may be one -- not a type the project declares:
                        # code calling its methods names it nowhere, wherever else code does)
                        scoped.append((a, z, None))
                    else:
                        scoped.append((a, z, name))
                    outside_fns = [k for k in named if k not in infn]
                    if outside_fns:
                        eff = _declaration_effect(text_p, outside_fns, path, lang, members=False)
                        if eff.unresolved:
                            macro_files.add(path)
                        every |= {(n, path) for n in eff.names}
                        bodies += [(path, lo, hi) for lo, hi in eff.bodies]
        frontier = set(every)
        while frontier:  # (a declaration naming one names others in turn, however deep: `every` ends cycles)
            if not frontier:
                break
            more: set[tuple[str, str]] = set()
            for f, (text, code, words) in texts.items():
                want = meant(f, frontier)
                if not want:
                    continue
                # a name the file imports one under (`use crate::pool::Workers as Renamed;`): its own
                more |= {(bound, f) for (_scope, bound), target in _scoped_bindings(text, f).items()
                         if bound != "*" and target.rsplit("::", 1)[-1] in want and bound not in want}
                where, loose = place_functions(f)
                inside = {k for lo, hi in where.values() for k in range(lo, hi + 1)}
                if any(lo <= k <= hi for lo, hi in loose for k, w in enumerate(words, 1) if not w.isdisjoint(want)):
                    macro_files.add(f)  # (a function the graph holds no node for names one: its file's coverage)
                for b in _decl_context(text, f).blocks:
                    if b.kind == "impl" and not want.isdisjoint(_IDENT.findall(b.header)):
                        bodies.append((f, b.open, b.close))
                hits = [k for k, w in enumerate(words, 1) if k not in inside and not w.isdisjoint(want)]
                eff = _declaration_effect(text, hits, f, lang, members=False)
                effs = [_declaration_effect(text, [k], f, lang, members=False) for k in hits] if eff.unresolved else [eff]
                for e in effs:  # (one line at a time when one can't be read, to tell which)
                    if e.unresolved:
                        macro_files.add(f)  # (an item a macro writes, naming it)
                        continue
                    more |= {(n, f) for n in e.names}
                    bodies += [(f, a, z) for a, z in e.bodies]
            frontier = more - every
            every |= more
        for f, lo, hi in bodies:  # (an impl's function the graph holds no node for: its file's coverage)
            if any(lo <= a and z <= hi for a, z in place_functions(f)[1]):
                macro_files.add(f)
        found: dict[str, Span] = {}
        for f, (_text, _code, words) in texts.items():
            want = meant(f, every)
            if not want and not (f == path and scoped) and not any(bf == f for bf, _a, _z in bodies):
                continue
            where, _loose = place_functions(f)
            placed_spans = [(sp, *where[sp.id]) for sp in spans.get(f, ()) if sp.id in where]

            def innermost(k: int) -> Span | None:
                """The function whose own code line k is: the innermost holding it (a closure's code,
                `cypher_fn!(.., fn f(..) {..})` in a registering function, is the closure's)."""
                holding = sorted(((hi - lo, sp) for sp, lo, hi in placed_spans if lo <= k <= hi), key=lambda t: t[0])
                if not holding:
                    return None
                # (the ones around it: a recording that measured no inner function credits theirs)
                outer.setdefault(holding[0][1].id, {}).update({sp.id: sp for _n, sp in holding[1:]})
                return holding[0][1]

            for k, w_k in enumerate(words, 1):
                if not w_k.isdisjoint(want) or (f == path and any(
                        a <= k <= z and w is not None and w in w_k and _names_unqualified([_code[k - 1]], w)
                        for a, z, w in scoped)):
                    if (sp := innermost(k)) is not None:
                        found[sp.id] = sp
            for sp, lo, hi in placed_spans:
                if any(bf == f and a <= lo and hi <= z for bf, a, z in bodies) or \
                        (f == path and any(a <= lo and hi <= z and w is None for a, z, w in scoped)):
                    found[sp.id] = sp
        return list(found.values()), macro_files, outer

    def glob_reexport_changed(path: str) -> bool:
        """Whether an existing file of a declarative language changed a glob re-export (`pub use
        a::*;`): what it passes on no name says, nor any edge (`crate::facade::LIMIT` needs no
        import) -- every test runs. A new file's had no reader."""
        old_path = path
        if sides is not None:  # (a renamed file's old text is under its old path)
            from auryn.core import impact

            if not diff_parsed:
                diff_parsed.extend([impact._old_paths(sides.diff), impact._hunks(sides.diff)])
            old_path = diff_parsed[0].get(path, path)
        old = _read(old_root, old_path) if old_root is not None else None
        if old is None or _glob_reexports(_read(source_root, path), path) == _glob_reexports(old, path):
            return False
        if not any(r.startswith(path + " ") for r in sel.run_all):
            sel.run_all.append(f"{path} (a changed glob re-export passes on what no name says)")
        return True

    def refer_declarations(path: str, parts: list[tuple[int, int]]) -> list[tuple[int, int]] | None:
        """A change to code outside any function of a declarative language's file (`_DECLARATIVE`),
        read by name: the tests running code that names what it declares, and the functions of an
        impl block whose header changed, as changed functions. None -- nothing selected -- when it
        can't be read that way (`_declaration_effect`'s `unresolved`, a changed declaration of an
        existing module, a file not built into what the coverage measured): the file's own rules.
        Else what of `parts` is a function's code after all, by the text (the graph's lines are its
        last sync's), and of no function it holds: the file's own rules for those."""
        lang = _declarative(path)
        if lang is None or not parts or not in_artifact(path):
            return None
        new_text, old_text = _read(source_root, path), _read(old_root, path)
        if new_text is None:
            return None
        if glob_reexport_changed(path):
            return []  # (every test: run_all, below)
        file_spans = spans.get(path, [])
        where, loose = place_functions(path)
        by_id = {sp.id: sp for sp in file_spans}
        new_lines: list[int] = []
        leftover: list[tuple[int, int]] = []
        new_code = False
        for k in (k for lo, hi in parts for k in range(lo, hi + 1)):
            holder = [i for i, (lo, hi) in where.items() if lo <= k <= hi]
            if holder:  # a function's own code, at its line in this text
                for i in holder:
                    changed_spans[i] = by_id[i]
            elif any(lo <= k <= hi for lo, hi in loose):
                if old_text is not None or old_root is None:
                    leftover.append((k, k))
                elif lang.by_symbol.search(new_text):  # (run by symbol, `#[ctor]`: no caller names it)
                    return None
                else:  # (a new file's function, which no test ran: flagged; its callers' changes select)
                    new_code = True
            else:
                new_lines.append(k)
        if new_code:
            flag_untested(path)
        old_fn = _block_function_lines(old_text, path)
        old_lines = [k for k in _old_counterparts(old_text, new_text, [k for lo, hi in parts for k in range(lo, hi + 1)])
                     if k not in old_fn]  # (a deletion beside a function lands on its line: the old side says)
        eff_new = _declaration_effect(new_text, new_lines, path, lang)
        eff_old = _declaration_effect(old_text, old_lines, path, lang) if old_text else _DeclEffect()
        if eff_new.unresolved or eff_old.unresolved:
            return None
        for mod in eff_new.modules | eff_old.modules:
            found = lang.module_files(path, mod)
            if any(_read(source_root, f) is not None for f in found) and any(_read(old_root, f) is not None for f in found):
                return None  # an existing module's declaration: whether it is built at all
        names = eff_new.names | eff_old.names
        # a changed impl of a trait: the code generic over the trait -- the project's own; one of the
        # language's or a library's (`Debug`, `From`) is called on the value by code naming its type
        if traits := (eff_new.traits | eff_old.traits) - names:
            names |= {t for f in set(spans) | set(modules) if _declarative(f) is lang and (got := decl_text(f))
                      for t in re.findall(r"\btrait\s+([A-Za-z_]\w*)", "\n".join(got[1])) if t in traits}
        # an import changed: the names whose meaning moved, in the block each is in -- a name it
        # binds now or bound before, to something else; a glob's (or a trait's) change, any name there
        local: set[tuple[str, str]] = set()
        added: frozenset[tuple[str, str]] = frozenset()
        if eff_new.imports or eff_old.imports:
            before, after = _scoped_bindings(old_text, path), _scoped_bindings(new_text, path)
            local = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
            added = frozenset(after.keys() - before.keys())
        for lo, hi in eff_new.bodies:  # an impl's header (or an associated item): its functions changed
            for i, (a, z) in where.items():
                if lo <= a and z <= hi:
                    changed_spans[i] = by_id[i]
        first = new_lines[0] if new_lines else parts[0][0]
        shown = names | {name for _scope, name in local}
        what = ", ".join(sorted(shown)[:3]) + (", ..." if len(shown) > 3 else "")
        why = f"runs code using {path}: line {first} changes {what}, which that code names" if what else \
            f"runs code using {path}: line {first} changes the functions of an impl block"
        readers, macro_files, outer = declaration_readers(path, names, local, added) if names or local else ([], set(), {})
        if any(lo <= a and z <= hi for lo, hi in eff_new.bodies for a, z in loose):
            macro_files.add(path)  # (an impl's function the graph holds no node for: its file's coverage)
        covered: set[str] = set()
        for rows in _chunks([s.id for s in readers], 500):
            for (rid, tids) in graph.ro_query(f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(x:Entity {{id: id}}) "
                                              "RETURN x.id, t.test_ids", {"ids": rows}).result_set:
                covered.add(rid)
                sel.add([r for r in tids or () if live(r)], why)
            for (tids,) in graph.ro_query("UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t.is_test = true "
                                          "RETURN t.test_ids", {"ids": rows}).result_set:
                sel.add([r for r in tids or () if live(r)], why)
        # a reader no test is credited with, inside another function: a recording that measured no
        # inner function credits its lines to the one around it
        # (as _changed_inside: every test credited with one the order check flagged, and each of the
        # others' tests whose recording didn't measure the reader apart)
        around = sorted({i for r in readers for i in outer.get(r.id, {})})
        flagged = {i for (i,) in _rows(graph, "UNWIND $ids AS id MATCH (f:Entity {id: id}) WHERE "
                                              "f._order_dependent = true OR f._order_scope IS NOT NULL RETURN f.id", around)}
        for r in readers:
            for i in outer.get(r.id, {}):
                every = r.id not in covered or i in flagged
                for (tids,) in graph.ro_query(
                        f"MATCH (t)-[c:{COVERS}]->(:Entity {{id: $id}}) WHERE $every OR c._inner IS NULL "
                        "OR NOT $name IN c._inner RETURN t.test_ids", {"id": i, "every": every, "name": r.name}).result_set:
                    sel.add([x for x in tids or () if live(x)], f"{why} (around the function naming it)")
        # what the readers compute may reach other tests: a shared setup's, code run once per process
        # (the order check's flags, as for a changed function -- the functions' around them too)
        shared = shared_by([r.id for r in readers] + around)
        if shared is None:
            if path not in sel.run_all:
                sel.run_all.append(path)
        else:
            sel.add([r for r in shared if live(r) and _runnable(r, listed)], f"{why} (shares its setup)")
        # ...and the tests whose own files name one: a test of the language naming it in its code
        # (`assert_eq!(search::DEPTH, 2)` in a `#[test]` no graph function holds), and any test
        # naming a macro's use (`"spare!()"`, a string a test feeds in)
        macros = _macro_names(new_text) | _macro_names(old_text or "")
        named = {n for n in shown if n != "*"}
        if named:
            kin = _language_of(path)
            word = _words(named)
            used = named & macros
            invoked = re.compile(_words(used).pattern + r"\s*!") if used else None
            for f in test_files_of():
                if f == path:
                    continue
                code = _without_comments(text_of(f), f)
                if (_language_of(f) == kin and word.search(code)) or (invoked is not None and invoked.search(code)):
                    sel.add([r for r in _tests_in_files(graph, spans, {f}, listed, project) if live(r)
                             and _runnable(r, listed)], f"{why} (its own file names it)")
        for f in sorted(macro_files):  # what a macro writes there (or a function with no node) is the file's own code
            if f in modules:
                for (tids,) in graph.ro_query(f"MATCH (t)-[:{COVERS}]->(:Entity {{id: $id}}) RETURN DISTINCT t.test_ids",
                                              {"id": modules[f]}).result_set:
                    sel.add([r for r in tids or () if live(r)], f"{why} (in an item a macro writes in {f})")
        decl_resolved.add(path)
        return leftover

    def cold_folder(path: str, scope: str) -> bool:
        """A file new in the change, or with no function the graph knows of (declarations only: a Rust `mod.rs`),
        in a folder the coverage measured code of -- files of its kind, of which no test ran a line
        (`untested`) -- and no test ran any code under: no test runs that folder's code, so neither
        this file's, which only that code, or a change elsewhere in the diff, can reach (which
        selects its own tests). Flagged (`uncovered`), and the tests importing the folder's code or
        naming the file run, as for an untested file -- not every test above it. A file with
        functions no recording measured (built without coverage) is not: what runs it is unknown."""
        nonlocal tree
        new = old_root is not None and _read(old_root, path) is None  # (a graph synced since has its functions)
        if ((spans.get(path) and not new) or posixpath.dirname(path) != scope or scope in measured_set()
                or not _may_be_untested(path)):
            return False
        if tree is None:
            tree = untested_files(graph, project)
        ext = posixpath.splitext(path)[1]
        cold = [f for f in tree if posixpath.dirname(f) == scope and posixpath.splitext(f)[1] == ext]
        if not ext or not cold:
            return False
        for f in cold + [path]:
            sel.add(live_importers(f), f"imports {f}, in {scope}/, which no test runs")
        select_users(path)
        flag_untested(path)
        return True

    test_texts: list[str] | None = None  # the files of tests, for select_naming

    def test_files_of() -> list[str]:
        """The files of tests: those the recording marked, the graph's test sources, the runner's."""
        nonlocal test_texts
        if test_texts is None:
            files = {r.split("::", 1)[0] for tids in _marked(graph, project) for r in tids}
            files |= _test_sources(graph, project)  # (a Go test's id names its package, not its file)
            files |= set(listed.by_file) if listed is not None else set()
            files |= {p for p in set(spans) | set(modules) if posixpath.basename(p) == "conftest.py"}
            test_texts = sorted(files)
        return test_texts

    def flag_untested(path: str, fid: str | None = None) -> None:
        """Code of an `untested` file changed: flagged, and the tests whose files name it run -- a test
        may read it as data (`open("tools/schema.py")`), which runs none of its lines; a conftest
        naming it, the tests below the conftest."""
        node = fid or modules.get(path) or path  # (a new file the graph doesn't have yet: its path)
        if node not in sel.uncovered:
            sel.uncovered.append(node)
        select_naming(path, f"names {path}, which no test runs", f"run code naming {path}, which no test runs",
                      any_language=True)  # (any language's tests may read a file, of any language)

    def select_naming(path: str, why: str, why_reader: str, any_language: bool = False) -> None:
        """The tests whose files name `path` (by its file name), with those below a conftest naming
        it, and the tests running code of a file that names it: what may read it as data. Python's
        files only, or with `any_language` every test file and every file of code."""
        test_files_of()
        wanted = (lambda f: True) if any_language else (lambda f: f.endswith(".py"))  # noqa: E731
        named_in = [f for f in test_texts if wanted(f)]
        base = posixpath.basename(path)
        hits = [f for f in named_in if base in text_of(f) and names_file(text_of(f), path)]  # (by its path)
        below = [posixpath.dirname(f) for f in hits if posixpath.basename(f) == "conftest.py"]
        files = set(hits) | {p for p in set(spans) | set(modules) | set(named_in)
                             if any(not d or p.startswith(d + "/") for d in below)}
        sel.add([r for r in dict.fromkeys(_tests_in_files(graph, spans, files, listed, project))
                 if live(r) and _runnable(r, listed)], why)
        # ...and the tests running code of a file that names it: a helper may read it for them
        # (`reader.read()` opening `schema.py`), and their own files never name it -- in a function,
        # or in its module-level code (`TEXT = open("release.yml").read()`)
        # (another language's code by its string literals, a path it opens: not its comments, which
        # name files they describe)
        select_reading(path, [f for f in sorted(set(spans) | set(modules)) if wanted(f) and f != path
                              and base in text_of(f) and measured(f)
                              and (f.endswith(".py") or names_file(literals_of(f), path))], why_reader)

    def py_sources() -> list[str]:
        """Every Python file of code or tests the graph or the recording knows."""
        return [f for f in sorted(set(spans) | set(modules) | set(test_files_of())) if f.endswith(".py")]

    def select_reading(path: str, readers: list[str], why_reader: str) -> None:
        """The tests running code of the files `readers`, which read `path`'s data, and the tests
        that what they compute may reach: shared setup, code run once per process, the users of a
        module reading it as it loads (or, when one runs once per process, every test: `path` is
        added to run_all)."""
        ids = [sp.id for f in readers for sp in spans.get(f, ())] + [modules[f] for f in readers if f in modules]
        for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                    "RETURN DISTINCT t.test_ids", ids):
            sel.add([r for r in tids or () if live(r)], why_reader)
        # what they compute may reach other tests: shared setup, code run once per process, and a
        # module reading it as it loads (at import, before any test), whose users read the value
        shared = shared_by(ids)
        where = {x.id: f for f in readers for x in spans.get(f, ())} | {modules[f]: f for f in readers if f in modules}
        loaded = {where[i] for (i,) in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) "
                                                    "WHERE n._import_time = true RETURN n.id", ids) if i in where}
        for f in readers:
            if shared is not None and test_module(f):
                # a test module's own code is credited to its own tests (selected above); a test
                # module importing it may read what it computed as it loaded
                shared = shared + live_importers(f)
            elif shared is not None and f in loaded:
                using = users_of_module(f)
                shared = shared + using if using else None
        if shared is None:
            if path not in sel.run_all:
                sel.run_all.append(path)
        else:
            sel.add([r for r in dict.fromkeys(shared) if live(r) and _runnable(r, listed)], why_reader)

    texts: dict[str, str | None] = {}

    def raw_text(f: str) -> str | None:
        """The file's text, None when it can't be read."""
        if f not in texts:
            texts[f] = _read(source_root, f)
        return texts[f]

    def text_of(f: str) -> str:
        return raw_text(f) or ""

    literals: dict[str, str] = {}

    def literals_of(f: str) -> str:
        """The file's string literals, one a line (`_string_literals`)."""
        if f not in literals:
            literals[f] = "\n".join(_string_literals(text_of(f), f))
        return literals[f]

    def names_module(f: str, stem: str) -> bool:
        """Whether file `f` names module `stem` as a word -- or can't be read, so may."""
        text = raw_text(f)
        return text is None or re.search(rf"\b{re.escape(stem)}\b", text) is not None

    import_names_of: dict[str, set[str] | None] = {}
    diff_parsed: list = []

    def import_names(path: str) -> set[str] | None:
        """What the file's changed import statements bind, on either side (changed_import_names)."""
        if path not in import_names_of:
            from auryn.core import impact

            new_text = _read(source_root, path)
            size = (new_text or "").count("\n") + 1  # (a deleted file's range is (0, 10**9))
            new_lines = {k for r in changed.get(path, ()) if isinstance(r, tuple)
                         for k in range(max(r[0], 0), min(r[1], size) + 1)}
            old_lines: set[int] = set()
            old_path = path
            if sides is not None:  # (by the diff's own hunks: a deletion's anchor is no changed line)
                if not diff_parsed:  # (once: the diff's every file)
                    diff_parsed.extend([impact._old_paths(sides.diff), impact._hunks(sides.diff)])
                old_path = diff_parsed[0].get(path, path)
                hunks = diff_parsed[1].get(path, ())
                if hunks:
                    old_lines = {k for h in hunks for k in range(h.start, h.start + h.count)}
                    new_lines = {k for h in hunks for k in range(h.new_start, h.new_start + h.new_count)}
            old_text = _read(old_root, old_path)
            # (new in the change: the base commit is there to read, without it)
            added = old_root is not None and old_text is None and new_text is not None
            import_names_of[path] = changed_import_names(path, new_text, old_text, new_lines, old_lines,
                                                         added=added)
        return import_names_of[path]

    def keeps_import(path: str, file_spans: list[Span] | None) -> bool:
        """Whether a changed import of `path` is a change to its load-time code: what it binds isn't
        known (a star import), or code outside every function reads it. Else the functions that read
        it changed (import_readers), and the import selects nothing more."""
        names = import_names(path)
        if names is None:
            return True
        if not names:
            return False
        text = _read(source_root, path) or ""
        statements = import_statements(path, text) or []
        skip = {k for lo, hi, _ in statements for k in range(lo, hi + 1)} | set(inert_lines(path, text) or ())
        lines = text.split("\n")
        held = [(s.lo, s.hi) for s in file_spans or ()]
        return any(k not in skip and not any(lo <= k <= hi for lo, hi in held) and reads_name(ln, names)
                   for k, ln in enumerate(lines, 1)) or _header_reads(path, text, names)

    def import_readers(path: str, file_spans: list[Span] | None) -> list[Span]:
        """The functions reading a name a changed import of `path` binds or unbinds."""
        names = import_names(path)
        if not names or not file_spans:
            return []
        lines = (_read(source_root, path) or "").split("\n")
        return [s for s in file_spans if 0 < s.lo <= s.hi <= len(lines)
                and reads_name("\n".join(lines[s.lo - 1:s.hi]), names)]

    def live(rid: str) -> bool:
        """Not a test deleted in this change (by id, or by its file when known only by name)."""
        return rid not in gone and rid.split("::", 1)[0] not in gone

    own_test_ids: dict[str, set[str]] = defaultdict(set)

    def select_direct_tests(runner_ids: Iterable[str] | None, why: str) -> None:
        """Record direct selections by runner file, including inherited tests."""
        for rid in runner_ids or ():
            sel.add([rid], why)
            own_test_ids[rid.split("::", 1)[0]].add(rid)

    def runs_tests_in(path: str, runner_ids: Iterable[str]) -> bool:
        return path in test_files and any(r.split("::", 1)[0] == path and live(r) and _runnable(r, listed)
                                          for r in runner_ids)

    def live_importers(path: str) -> list[str]:
        """The tests importing `path`, less those this change deletes: a deleted importer must
        not stand in for the folder fallback (_drop_gone would leave nothing)."""
        return [r for r in _tests_importing(graph, spans, modules, path, listed, project) if live(r)]

    def users_of_module(path: str, strict: bool = False) -> list[str] | None:
        """The tests that may read what a module defines: those whose files import it (directly or
        through other files) or use a name it defines (a class, a function), and those running any
        code of those files -- their module-level code or a function. `strict`: None, not [], when
        that code runs once per process (any test may read it)."""
        mid = modules.get(path)
        if not mid:
            return []
        # the files pointing at what it defines, and every file importing it or them
        users = {f for (m, f) in graph.ro_query(
            "MATCH (:Entity {id: $id})-[:HAS_TYPE|HAS_FUNCTION]->(s) MATCH (x)-[r]->(s) "
            "WHERE NOT type(r) IN ['HAS_TYPE', 'HAS_FUNCTION', 'HAS_METHOD', 'DEFINES', 'CONTAINS'] "
            "RETURN x.id, coalesce(x.path, x.file_path)", {"id": mid}).result_set if f and in_project(m, project)}
        files = importing_files({path} | users) | users
        files.discard(path)
        out = _tests_in_files(graph, spans, files, listed, project) if files else []
        ids = [s.id for f in files for s in spans.get(f, ())] + [modules[f] for f in files if f in modules]
        out += [r for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                              "RETURN DISTINCT t.test_ids", ids) for r in tids or ()]
        shared = shared_by(ids)
        if shared is None:
            return None if strict else []  # (none: every test)
        return [r for r in dict.fromkeys(out + shared) if live(r) and _runnable(r, listed)]

    spans_by_id: dict[str, Span] = {}


    def add_module_users(path: str, why: str) -> None:
        """The tests using `path` as a module (`users_of_module`), or every test when it can't tell
        (a module run once per process: its empty answer)."""
        using = users_of_module(path)
        sel.add(using, why)
        if not using and path in modules:
            sel.run_all.append(path)
    def span_of() -> dict[str, Span]:
        if not spans_by_id:
            spans_by_id.update((x.id, x) for xs in spans.values() for x in xs)
        return spans_by_id

    def select_memo(anchor: str, why: str) -> None:
        """Every test that can reach a memoized function (see _memo_reach): its coverage names only
        the first test of each process to run it. For it, and each memoized function on the way up
        with no caller known (an attribute's `cached_property`, a call by name), the order check's
        fallback too: every test of the files its coverage names, the tests running the code of its
        file and those using its module -- with none, every test."""
        tests, unknown = _memo_reach(graph, [anchor])[anchor]
        sel.add([r for tids, kept, only in tests for r in by_case(tids, kept, only) if live(r)], why)
        for u in unknown:
            if u not in span_of():
                continue
            path = span_of()[u].path
            files = sorted({r.split("::", 1)[0] for (tids,) in graph.ro_query(
                f"MATCH (t)-[:{COVERS}]->(:Entity {{id: $id}}) RETURN t.test_ids", {"id": u}).result_set
                for r in tids or ()})
            if files:
                prefixes = tuple(f + "::" for f in files)
                sel.add([t for tids in _marked(graph, project) for t in tids if t.startswith(prefixes)]
                        + _tests_in_files(graph, spans, files, listed, project), why)
            users = [r for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) "
                                                   "RETURN DISTINCT t.test_ids", [x.id for x in spans.get(path, ())])
                     for r in tids or ()] + users_of_module(path)
            sel.add([r for r in users if live(r)], why)
            if not users and path not in sel.run_all:
                sel.run_all.append(f"{path} (its code runs once per process)")

    def shared_by(ids: list[str]) -> list[str] | None:
        """The tests sharing what this code computes, beyond those its coverage names: every test of
        the files a shared setup is credited to (`_order_scope`); None for code run once per process
        that the order check flagged, whose coverage names only the first test (any test may read
        it). Code merely run at import is no such flag: its readers are found by its users."""
        if _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_dependent = true "
                        "AND (n._import_time IS NULL OR n._order_check = true) RETURN n.id LIMIT 1", ids):
            return None
        out: list[str] = []
        for _fid, scope in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_scope IS NOT NULL "
                                        "RETURN n.id, n._order_scope", ids):
            prefixes = tuple(f + "::" for f in scope)
            out += [t for tids in _marked(graph, project) for t in tids if t.startswith(prefixes)]
            out += _tests_in_files(graph, spans, scope, listed, project)
        return out

    def importing_files(paths: set[str], depth: int = _STATIC_DEPTH) -> set[str]:
        """The files importing any of `paths`, directly or through other files (up to _STATIC_DEPTH):
        by an import of the module, or of its package naming it (`from pkg import mod`, or a
        subpackage's `__init__.py` as `from pkg import sub`, under any
        local name -- the edge keeps the local one, so the importer's text is checked for the
        module's; one whose text can't be read counts)."""
        def with_package(files: set[str]) -> set[str]:
            """`files` and, for a package's __init__.py, every module under its folder: importing
            one of them runs the __init__.py first."""
            out = set(files)
            for p in files:
                if posixpath.basename(p) == "__init__.py":
                    folder = posixpath.dirname(p)
                    out |= {m for m in modules if m.startswith(folder + "/" if folder else "")}
            return out

        seen = with_package(set(paths))
        frontier = set(seen)
        for _ in range(depth):
            # a package's __init__.py re-exporting the module (`from . import mod as m`), which no
            # edge shows
            for p in list(frontier):
                init = posixpath.join(posixpath.dirname(p), "__init__.py")
                stem = posixpath.splitext(posixpath.basename(p))[0]
                if (init != p and init in modules and init not in seen
                        and names_module(init, stem)):
                    grown = with_package({init}) - seen
                    frontier |= grown
                    seen |= grown
            by_id = {modules[p]: p for p in frontier if p in modules}
            if not by_id:
                break
            found = {f for (m, f) in _rows(graph, "UNWIND $ids AS id MATCH (x)-[:IMPORTS]->(:Entity {id: id}) "
                                                  "RETURN DISTINCT x.id, coalesce(x.path, x.file_path)", list(by_id))
                     if f and in_project(m, project)}
            for mid_, m, f in _rows(graph, "UNWIND $ids AS id MATCH (x)-[:IMPORTS]->(:Package)-[:HAS_MODULE|HAS_SUBPACKAGE]->"
                                           "(:Entity {id: id}) RETURN DISTINCT id, x.id, coalesce(x.path, x.file_path)",
                                    list(by_id)):
                stem = posixpath.splitext(posixpath.basename(by_id[mid_]))[0]
                if stem == "__init__":  # a package: imported by its folder's name
                    stem = posixpath.basename(posixpath.dirname(by_id[mid_]))
                if f and in_project(m, project) and names_module(f, stem):
                    found.add(f)
            # `from mod import *` binds names but leaves no IMPORTS edge: by the importer's text
            stars = star_importers()
            for p in by_id.values():
                stem = posixpath.splitext(posixpath.basename(p))[0]
                if stem == "__init__":
                    stem = posixpath.basename(posixpath.dirname(p))
                pattern = re.compile(rf"^\s*from\s+[\w.]*\b{re.escape(stem)}\s+import\s*\*", re.MULTILINE)
                found |= {f for f in stars if f != p and pattern.search(text_of(f))}
            found = with_package(found)
            frontier = found - seen
            seen |= found
        return seen - set(paths)

    star_files: list[str] | None = None

    def star_importers() -> list[str]:
        """The Python files holding a `from ... import *`."""
        nonlocal star_files
        if star_files is None:
            star = re.compile(r"\bimport\s*\*")
            star_files = [f for f in sorted(set(spans) | set(modules)) if f.endswith(".py") and star.search(text_of(f))]
        return star_files

    def recorded_tests_in(path: str) -> bool:
        """A test of `path` the recording knows: a test module, not one that only looks like it."""
        return bool(_rows(graph, "UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t.is_test = true "
                                 "RETURN t.id LIMIT 1", [s.id for s in spans.get(path, ())]))

    is_test_module: dict[str, bool] = {}

    def test_module(path: str) -> bool:
        """A file defining tests: its own import-time code is credited to its tests alone (see
        read_pytest_json), so the test modules importing it are selected with them."""
        if path not in is_test_module:
            is_test_module[path] = path in test_files or bool(_tests_in_files(graph, spans, [path], listed, project))
        return is_test_module[path]

    layouts: dict[tuple[str, bool], _PythonLayout | None] = {}

    def layout(path: str, old: bool = False) -> _PythonLayout | None:
        """The file's _PythonLayout on the new side, or with `old` the base's (at its old path)."""
        if (path, old) not in layouts:
            if old:
                from auryn.core import impact

                if not diff_parsed:
                    diff_parsed.extend([impact._old_paths(sides.diff), impact._hunks(sides.diff)])
                text = _read(old_root, diff_parsed[0].get(path, path))
            else:
                text = raw_text(path)
            layouts[(path, old)] = _PythonLayout.of(text)
        return layouts[(path, old)]

    def may_name(f: str, name: str, path: str) -> bool:
        """Whether file `f` may reach `name` of module `path`: it names it, and it imports the
        module (directly or through others) or names the module as a word (`monkeypatch.setattr(
        "pkg.mod.NAME", ...)`, an import by a string)."""
        if not re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text_of(f)):
            return False
        stem = posixpath.basename(posixpath.dirname(path) if path.endswith("/__init__.py") else path[:-3])
        return f in importers_of(path) or names_module(f, stem)

    def reflects(f: str, path: str) -> bool:
        """Whether file `f` looks names of module `path` up by a name it computes -- `getattr(mod, key)`,
        `vars(mod)`, `mod.__dict__`, `inspect.getmembers(mod)` -- on the module under its own name.
        (`monkeypatch.setattr(mod, "NAME", ...)` spells the name: may_name sees it.)"""
        import ast

        stem = posixpath.basename(posixpath.dirname(path) if path.endswith("/__init__.py") else path[:-3])
        if not re.search(rf"\b{re.escape(stem)}\b", text_of(f)):
            return False
        lay = layout(f)
        if lay is None:
            return True

        aliases = {a.asname for n in ast.walk(lay.tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                   for a in n.names if a.asname and a.name.split(".")[-1] == stem}
        for _ in range(3):  # (and a name assigned the module: `subject = lib`)
            aliases |= {t.id for n in ast.walk(lay.tree) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                        and n.value is not None and isinstance(n.value, (ast.Name, ast.Attribute))
                        and (getattr(n.value, "id", None) in aliases | {stem} or getattr(n.value, "attr", None) == stem)
                        for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)}
        def is_mod(n) -> bool:
            return (isinstance(n, ast.Name) and (n.id == stem or n.id in aliases)) or (
                isinstance(n, ast.Attribute) and n.attr == stem)

        def spelled(c) -> bool:  # (a literal written as the name it is: `"LI" "MIT"` is not)
            seg = ast.get_source_segment(text_of(f), c) or ""
            return seg[1:-1] == c.value and seg[:1] == seg[-1:] and seg[:1] in ("'", '"')

        for n in ast.walk(lay.tree):
            if isinstance(n, ast.Attribute) and n.attr == "__dict__" and is_mod(n.value):
                return True
            if not isinstance(n, ast.Call) or not n.args or not is_mod(n.args[0]):
                continue
            fn = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else ""
            if fn in ("vars", "getmembers", "dir"):
                return True
            if fn in ("getattr", "setattr", "hasattr", "delattr") and not (
                    len(n.args) > 1 and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str)
                    and spelled(n.args[1])):
                return True
        return False

    importers_cache: dict[str, set[str]] = {}

    def importers_of(path: str) -> set[str]:
        if path not in importers_cache:
            importers_cache[path] = importing_files({path})
        return importers_cache[path]

    def python_files() -> list[str]:
        return sorted(f for f in set(spans) | set(modules) if f.endswith(".py"))

    def resolve_constants(path: str, outside: list[tuple[int, int]]) -> list[tuple[int, int]] | None:
        """Of a Python file's changed code outside any function, what's left once the lines that hold
        only plain data some of its functions read are taken out -- those functions changed instead
        (see _PURE_BUILTINS) -- with its blank lines: None when that doesn't hold on both sides of
        the diff (every changed line of the base outside its functions is such an assignment too), or
        the name may be read by code outside those functions (_PythonLayout.readers), or by another
        file (may_name). What is left (a function's header) is for the rules that follow."""
        if (not path.endswith(".py") or sides is None or old_root is None or posixpath.basename(path) == "conftest.py"
                or test_module(path)):
            return None  # (pytest reads names of these by name: `pytestmark`, `collect_ignore`, `pytest_plugins`)
        new, old = layout(path), layout(path, old=True)
        if new is None or old is None:  # (a file new in the change, or one that doesn't parse)
            return None
        new_text, heads = raw_text(path) or "", _python_header_lines(raw_text(path))
        new_lines = new_text.split("\n")
        inert = inert_lines(path, new_text) or frozenset()
        names: set[str] = set()
        keep: list[tuple[int, int]] = []
        for lo, hi in outside:
            for ln in range(lo, hi + 1):
                if ln in heads:
                    keep.append((ln, ln))
                elif ln in inert or not new_lines[ln - 1:ln] or not new_lines[ln - 1].strip():
                    continue
                elif ln in new.pure:
                    names |= new.pure[ln]
                else:
                    return None
        old_text = _read(old_root, diff_parsed[0].get(path, path)) or ""
        old_lines = old_text.split("\n")
        old_inert, old_heads = inert_lines(path, old_text) or frozenset(), _python_header_lines(old_text)
        headers = False  # a function's header (a decorator) changed or removed on the base's side
        for h in diff_parsed[1].get(path, ()):
            if any(ln in old_heads for ln in range(h.start, h.start + h.count)) and not any(
                    ln in heads for ln in range(h.new_start, h.new_start + h.new_count)):
                return None  # (a header the base had, which the new side shows no line of: a decorator removed)
            for ln in range(h.start, h.start + h.count):
                if ln in old_heads:
                    headers = True
                elif ln in old_inert or ln in old.in_def or not old_lines[ln - 1:ln] or not old_lines[ln - 1].strip():
                    continue  # (a function's own line: a change to it, which the function rules see)
                elif ln not in old.pure:
                    return None
                else:
                    names |= old.pure[ln]
        lines = new.readers(names) if names else []
        if lines is None or any(n.startswith("__") and n.endswith("__") or not new.readers({n}) for n in names):
            return None
        if names and any(may_name(f, n, path) for f in python_files() if f != path for n in names):
            return None
        if names and any(reflects(f, path) for f in python_files() if f != path):
            return None  # (a file reaching the module by a name it computes: `getattr(lib, key)`)
        file_spans = spans.get(path, ())
        readers = {s.id: s for ln in lines for s in file_spans if s.lo <= ln <= s.hi}
        if any(not any(s.lo <= ln <= s.hi for s in file_spans) for ln in lines):
            return None  # (a function the graph doesn't hold)
        changed_spans.update(readers)
        # (the lines read this way, which the rules for a hunk through a function and for code removed
        # outside any function need not see again)
        const_lines[path] = {ln for lo, hi in outside for ln in range(lo, hi + 1)} - {ln for ln, _ in keep}
        if headers:
            headers_removed.add(path)
        return sorted(set(keep))

    def import_time_users(s: Span) -> list[str] | None:
        """The tests that may see what a Python function did as modules were imported, when it ran
        then (`_import_time`: no test's coverage holds that run) because a test module's import ran
        it (`AVAILABLE = tool.find()`, a `skipif` condition): the tests of that module and of the
        modules importing it, and those of every function calling it -- its callers found by its
        name, as a word, in the files that may reach it (may_name); a caller that ran at import too,
        or whose file no coverage measures, or a test module's helper, by what calls it in turn.
        None when that can't be told: a decorated function or a hook a framework calls by name, a
        method, a call by another name, one at the top level of a module that is not a test module
        (a process a fixture starts may load it), a file reaching the module that looks names up as
        it loads (`getattr(tool, "fi" + "nd")()`), or no call found that explains the run."""
        walked = walk_import_time(s, 0, set())
        if walked is None or not walked[1]:
            return None
        return [r for r in dict.fromkeys(walked[0]) if live(r) and _runnable(r, listed)]

    def walk_import_time(s: Span, depth: int, seen: set[str]) -> tuple[list[str], bool] | None:
        """import_time_users for one function: (the tests, whether a call explaining an import-time
        run was found), or None for unknown."""
        import ast

        if s.id in seen:
            return [], False  # (a call back into one being walked explains nothing)
        name = s.name.rsplit(".", 1)[-1]
        if (depth > 3 or not s.path.endswith(".py") or _nested(s, spans.get(s.path, ()))
                or (name.startswith("__") and name.endswith("__"))
                or name.startswith(("pytest_", "setup", "teardown", "setUp", "tearDown"))):
            return None
        seen.add(s.id)
        own = layout(s.path)
        if own is None:
            return None
        defs = [n for n in own.tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
        if len(defs) != 1 or defs[0].decorator_list:
            return None  # (a method, a definition under `if`, or one a decorator may call or register)
        if not effect_free(s, set()):
            return None  # (what it changed as modules loaded, tests that never call it may read)
        out: list[str] = []
        cause = False  # what ran it as modules loaded: none found, and something did -- unknown
        for f in python_files():
            if f != s.path and not may_name(f, name, s.path):
                if f in importers_of(s.path) and (lay := layout(f)) and dynamic_at_load(lay):
                    return None  # (a module importing it that looks names up as it loads)
                continue
            tree = own.tree if f == s.path else (layout(f).tree if layout(f) else None)
            if tree is None or any(isinstance(n, ast.ImportFrom) and any(a.name == name and a.asname not in (None, name)
                                                                         for a in n.names) for n in ast.walk(tree)):
                return None  # (one that doesn't parse, or calls it by another name: `import f as g`)
            if dynamic_at_load(layout(f)):
                return None
            in_body = {id(x) for b in ast.walk(tree) if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))
                       for st in b.body for x in ast.walk(st)}
            hits = [n for n in ast.walk(tree)
                    if (isinstance(n, ast.Name) and n.id == name) or (isinstance(n, ast.Attribute) and n.attr == name)
                    or (isinstance(n, ast.Constant) and n.value == name)]
            for hit in hits:
                ln = hit.lineno
                inner = [g for g in spans.get(f, ()) if g.lo <= ln <= g.hi]
                if f == s.path and any(g.id == s.id for g in inner):
                    continue  # (it calls itself)
                if test_module(f):
                    # what the module computed as it loaded: every test of it and of the test modules
                    # importing it -- when the call is in its code outside any function, or in a
                    # helper that code runs (a `skipif` condition's)
                    prefixes = (f + "::",)
                    out += [t for tids in _marked(graph, project) for t in tids if t.startswith(prefixes)]
                    out += _tests_in_files(graph, spans, [f], listed, project) + live_importers(f)
                    if id(hit) not in in_body:
                        cause = True
                    for g in inner:
                        if at_test_time(f, g):
                            continue  # (a test or a fixture: it runs as a test does, under its coverage)
                        more = walk_import_time(g, depth + 1, seen)
                        if more is None:
                            return None
                        out += more[0]
                        cause = cause or more[1]
                    continue
                if id(hit) not in in_body:
                    # another module's load-time code: a process a fixture starts may load it too, its
                    # import credited to no test (every test that used the fixture): not known
                    return None
                if not inner:
                    return None
                ids = [g.id for g in inner]
                out += [r for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                                      "RETURN DISTINCT t.test_ids", ids) for r in tids or ()]
                flagged = {i for (i,) in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) "
                                                      "WHERE n._import_time = true RETURN n.id", ids)}
                for g in inner:
                    if g.id in flagged or not measured(f):
                        more = walk_import_time(g, depth + 1, seen)
                        if more is None:
                            return None
                        out += more[0]
                        cause = cause or more[1]
        return out, cause

    def effect_free(s: Span, seen: set[str], depth: int = 0) -> bool:
        """Whether a Python function changes no state outside itself, on both sides of the change, nor
        does any function of the project it calls (CALLS, to a depth) -- _changes_nothing."""
        import ast

        if s.id in seen:
            return True
        seen.add(s.id)
        callees = [span_by_id().get(cid) for (cid,) in _rows(
            graph, "UNWIND $ids AS id MATCH (:Entity {id: id})-[:CALLS]->(c:Entity) RETURN DISTINCT c.id", [s.id])]
        project = [c for c in callees if c is not None]
        names = {c.name.rsplit(".", 1)[-1] for c in project}
        short = s.name.rsplit(".", 1)[-1]
        if not s.path.endswith(".py") or sides is None or old_root is None:
            return False  # (the base side can't be read)
        for old in (False, True):
            lay = layout(s.path, old=old)
            if lay is None and old and _read(old_root, diff_parsed[0].get(s.path, s.path)) is None:
                continue  # (no base side: a new file)
            if lay is None:
                return False
            nodes = [n for n in ast.walk(lay.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name == short]
            if not old and not nodes:
                return False
            trusted = _std_roots(lay.tree)
            for node in nodes:  # (every definition of the name on that side: conservative)
                if not _changes_nothing(node, names, trusted):
                    return False
        return depth < 6 and all(effect_free(c, seen, depth + 1) for c in project)  # (a chain of helpers: to a depth)

    by_id_cache: dict[str, Span] = {}

    def span_by_id() -> dict[str, Span]:
        if not by_id_cache:
            by_id_cache.update({g.id: g for ss in spans.values() for g in ss})
        return by_id_cache

    def at_test_time(f: str, g: Span) -> bool:
        """Whether a test module's function runs only as a test does: a test, or a fixture."""
        import ast

        if g.name.rsplit(".", 1)[-1].startswith("test") or (g.receiver or "").startswith("Test"):
            return True
        lay = layout(f)
        node = next((n for n in ast.walk(lay.tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.lineno == g.lo), None) if lay else None
        return node is not None and any("fixture" in ast.unparse(d) for d in node.decorator_list)

    def dynamic_at_load(lay: _PythonLayout | None) -> bool:
        """Whether a module looks a name up dynamically in code that runs as it loads (outside every
        function body): `getattr(mod, name)`, `vars(mod)`, `mod.__dict__`."""
        import ast

        if lay is None:
            return True
        in_body = {id(x) for b in ast.walk(lay.tree) if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))
                   for st in b.body for x in ast.walk(st)}
        return any(id(n) not in in_body and (
            (isinstance(n, ast.Call) and isinstance(n.func, (ast.Name, ast.Attribute))
             and (n.func.id if isinstance(n.func, ast.Name) else n.func.attr) in ("getattr", "vars", "attrgetter",
                                                                                   "methodcaller", "__import__"))
            or (isinstance(n, ast.Attribute) and n.attr == "__dict__")) for n in ast.walk(lay.tree))

    def by_folder(path: str, scope: str, builds: bool = True) -> bool:
        """The tests of the changed file's folder. A folder with none but with code the tests run
        (an app's stylesheet or data file, which that code may load, its tests kept apart in tests/
        or e2e/), or within a test suite's own tree (its data, a helper it runs as a process),
        widens to the nearest folder holding tests -- every test, when only the root does. A folder
        with neither (CI scripts, deployment files) stops it: no test run reads it. True when it
        selected something. Not `builds`: the file isn't one that builds or configures the code
        around it (a function of a script changed), so no more than the tests of that folder."""
        if path in declared:
            return True  # a test that runs itself (add_test_files), not a change to its folder
        while scope:
            found = folder_tests(scope)
            if not found and cold_folder(path, scope):
                return True
            if found:
                sel.add(found, f"{path} changed")
                if builds and scope in measured_set():
                    # the folder's code is what the file builds or configures (src/Makefile): every
                    # test that runs code under it too, wherever that test lives (tests/ beside src/),
                    # as for a change to all of that code -- what runs once per process, at import, or
                    # as shared setup included
                    _select_workspace(graph, sel, spans, modules, scope, listed, project,
                                      f"{path} changed (runs code under {scope}/)", path)
                return True
            up = posixpath.dirname(scope)
            if up and up not in measured_set() and up not in test_dirs():
                return False  # neither code the tests run nor tests there that could read it
            if not up and scope not in measured_set():
                return False
            scope = up
        sel.run_all.append(path)
        return True

    tests_of_folder: dict[str, list[str]] = {}
    folder_candidates: list[set[str]] = []

    def folder_tests(scope: str) -> list[str]:
        """The tests in a folder, as the runner will take them, of tests still there: once per
        folder (a change adding thousands of files to one folder asks for it for each)."""
        if scope not in tests_of_folder:
            if not folder_candidates:
                folder_candidates.append(set(spans) | set(modules)
                                         | ({r.split("::", 1)[0] for r in listed.ids} if listed else set()))
            found = [r for tids in _marked(graph, project) for r in tids
                     if r == scope or r.startswith(scope + "/") or r.startswith(scope + "::")]
            found += _tests_in_files(graph, spans, [p for p in folder_candidates[0] if p.startswith(scope + "/")],
                                     listed, project)
            tests_of_folder[scope] = [r for r in dict.fromkeys(found) if live(r) and _runnable(r, listed)]
        return tests_of_folder[scope]

    tests_at: set[str] | None = None

    def test_dirs() -> set[str]:
        """Every folder holding a test (a file of tests, as marked or listed), and those above it:
        a test suite's own data and helpers (tests/assets, tests/helpers) are read by its tests,
        whatever the coverage measured (a C server's coverage names no Tcl or Python test code)."""
        nonlocal tests_at
        if tests_at is None:
            files = {r.split("::", 1)[0] for tids in _marked(graph, project) for r in tids}
            files |= {r.split("::", 1)[0] for r in (listed.ids if listed else ())}
            files |= {f for f in set(spans) | set(modules) if looks_like_test_file(f) or _TEST_FILE.search(f)}  # named as tests
            out: set[str] = set()
            for f in files:
                while f:
                    f = posixpath.dirname(f)
                    out.add(f)
            tests_at = out
        return tests_at

    new_module_done: dict[str, bool] = {}
    loaded_at_start: dict[str, bool] = {}

    def at_start(f: str) -> bool:
        """Whether a file's module-level code ran as the tests were loaded (`_import_time`): by every
        test process, not under any one test."""
        if f not in loaded_at_start:
            loaded_at_start[f] = f in modules and bool(_rows(
                graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._import_time = true RETURN n.id",
                [modules[f]]))
        return loaded_at_start[f]

    def imported_files(path: str) -> list[str]:
        """The repository's modules a file imports (a package: its `__init__.py`), by the graph's edges."""
        out = []
        for (f,) in _rows(graph, "UNWIND $ids AS id MATCH (:Entity {id: id})-[:IMPORTS]->(t) "
                                 "RETURN DISTINCT coalesce(t.path, t.file_path)", [modules[path]]):
            if f and not f.endswith(".py"):
                f = posixpath.join(f, "__init__.py")
            if f in modules and f != path:
                out.append(f)
        return sorted(out)

    def is_new(f: str) -> bool:
        """A file the diff adds: on its new side, not on its old one (so never measured)."""
        return old_root is not None and _read(old_root, f) is None and raw_text(f) is not None

    def test_code(f: str) -> bool:
        return looks_like_test_file(f) or bool(_TEST_FILE.search(f)) or f in test_files or test_module(f)

    def new_module(path: str) -> bool:
        """A Python module new in the change, which no coverage measured: whatever runs it loads it,
        by an import or by its name -- not every test above its folder (`by_folder`). The tests
        running what imports it, and those running what loads its folder by name; True when that
        is known (it selected them), else False: the folder fallback, as before. See
        `_new_module_scope` for the files it keeps out."""
        if path not in new_module_done:
            new_module_done[path] = _new_module(path)
        return new_module_done[path]

    def script_runners(f: str, seen: frozenset[str] = frozenset()) -> list[str] | None:
        """The tests of the test files naming file `f` (by its path, or its module's name -- a
        `__main__.py` by its package's), which may run it, and those running a script naming it the
        same way that is itself no recording's (`setup.sh` running `ask.py`); None when measured
        code names it by its path or dotted module (or a test helper, a conftest: who runs that isn't
        known), or a manifest above it does (an entry point runs it)."""
        stem = posixpath.splitext(posixpath.basename(f))[0]
        if stem == "__main__":
            stem = posixpath.basename(posixpath.dirname(f)) or stem
        # a manifest above it naming it (an entry point, a console script): run as installed
        d = posixpath.dirname(f)
        word = re.compile(rf"(?<![\w-]){re.escape(stem)}(?![\w-])")
        while True:
            for m in ("pyproject.toml", "setup.cfg", "setup.py"):
                if word.search(_read(source_root, posixpath.join(d, m)) or ""):
                    return None
            if not d:
                break
            d = posixpath.dirname(d)
        parent = posixpath.basename(posixpath.dirname(f))
        dotted = re.compile(rf"(?<![\w.]){re.escape(stem)}(?![\w])" if posixpath.basename(f) == "__main__.py"  # (`-m pkg`)
                            else rf"(?<![\w]){re.escape(parent)}\.{re.escape(stem)}(?![\w])" if parent else "(?!)")
        naming: list[str] = []
        found_above: list[str] = []
        for t in sorted(set(spans) | set(modules) | set(test_files_of())):
            if t == f or (stem not in text_of(t) and posixpath.basename(f) not in text_of(t)):
                continue
            test = (looks_like_test_file(t) or test_module(t)) and posixpath.basename(t) != "conftest.py"
            # a test by its path or name as a word (it adds its own tests); code by its path in a
            # string, or its dotted module (`"pkg.tool"`, `-m pkg.tool`) -- not a common word in passing
            if names_file(literals_of(t), f) or (test and names_module(t, stem)) or (not test and dotted.search(literals_of(t))):
                if test:
                    naming.append(t)
                    continue
                if t in seen or len(seen) >= 3 or measured(t) or test_code(t) or importing_files({t}, depth=1):
                    return None
                above = script_runners(t, seen | {f})
                if above is None:
                    return None
                found_above.extend(above)
        return (_tests_in_files(graph, spans, naming, listed, project) if naming else []) + found_above

    def spelled_importers(path: str) -> set[str]:
        """The Python files whose import statements spell module `path` (by its folder and name:
        `from pkg.events import celery`, `import pkg.events.celery`, `from .celery import x`, or
        `from . import celery` beside it)."""
        folder, stem = posixpath.dirname(path), posixpath.splitext(posixpath.basename(path))[0]
        base = re.escape(posixpath.basename(folder))
        s_ = re.escape(stem)
        absolute = re.compile(rf"^\s*(?:from\s+[\w.]*\b{base}\s+import\s+(?:\([^)]*|[^\n]*)\b{s_}\b"
                              rf"|from\s+[\w.]*\b{base}\.{s_}\s+import\b|import\s+[^\n]*\b{base}\.{s_}\b)", re.M)
        relative = re.compile(rf"^\s*(?:from\s+\.\s+import\s+(?:\([^)]*|[^\n]*)\b{s_}\b|from\s+\.{s_}\s+import\b)", re.M)
        out: set[str] = set()
        for f in sorted(set(spans) | set(modules) | set(test_files_of())):
            if f == path or not f.endswith(".py") or stem not in text_of(f):
                continue
            text = text_of(f)
            if absolute.search(text) or (posixpath.dirname(f) == folder and relative.search(text)):
                out.add(f)
        return out

    def own_coverage(f: str) -> list[str] | None:
        """The tests running file `f`'s own code (its functions, its module-level code), and those
        sharing a setup that ran it (`shared_by`); None when some of it runs once per process (only the
        first test of each process is credited: any test may depend on it)."""
        ids = [sp.id for sp in spans.get(f, ())] + ([modules[f]] if f in modules else [])
        shared = shared_by(ids)
        if shared is None:
            return None
        return [r for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                              "RETURN DISTINCT t.test_ids", ids) for r in tids or ()] + shared

    loader_files: list[str] = []

    def dynamic_loaders() -> list[str]:
        """The Python files that import modules by a name they compute (_LOADS_BY_NAME, _IMPORTS_BY_NAME)."""
        if not loader_files:
            loader_files.append("")  # (computed: no file is an answer too)
            loader_files.extend(f for f in sorted(set(spans) | set(modules) | set(test_files_of()))
                                if f.endswith(".py") and _LOADS_BY_NAME.search(text_of(f))
                                and _IMPORTS_BY_NAME.search(text_of(f)))
        return loader_files[1:]

    def loaders_up(folder: str, skip: str) -> list[str] | None:
        """`folder_loaders` for `folder`, and those going down from each folder above it, the root's too."""
        found = folder_loaders(folder, skip)
        up = folder
        while found is not None and up:
            up = posixpath.dirname(up)
            deeper = folder_loaders(up, skip, below=True)
            found = None if deeper is None else found + deeper
        return found

    def folder_loaders(folder: str, skip: str, below: bool = False) -> list[str] | None:
        """The tests that may load a module of `folder` by name -- a loader iterating it (pkgutil,
        importlib, a plugin folder, a glob of its files) would load a new one too: the tests running
        each file of code (`skip` aside) that loads modules by name (_LOADS_BY_NAME) and names the
        folder -- the package's own `__init__.py`, a module beside it through `__file__`, `__path__`
        or `__name__`, any file through a string naming its path (`"pkg.plugins"`, `"pkg/plugins"`,
        `pkg.plugins.__path__`, a name built under it: `f"pkg.plugins.{name}"`), a file beside the
        folder through its bare name (`"plugins"`), or under another name it imports the package as.
        [] with no such loader; None when one isn't measured, is loaded by name as the tests start,
        or runs once per process (for every test, unseen). `below`: only the loaders that go down
        its subfolders too (for a module deeper down)."""
        base = posixpath.basename(folder)
        parent = posixpath.basename(posixpath.dirname(folder))
        names = re.compile(rf"(?<![\w]){re.escape(parent)}[./]{re.escape(base)}(?![\w])" if parent else "(?!)")
        # a name built under it (`import_module(f"pkg.plugins.{name}")`): a prefix ending in a separator
        under = re.compile(rf"(?<![\w]){re.escape(parent)}[./]{re.escape(base)}[./](?![\w])" if parent
                           else rf"(?<![\w./]){re.escape(base)}[./](?![\w])")
        exact = {f'"{base}"', f"'{base}'", f'"{base}/"', f"'{base}/'"}
        # the folder's package imported under a name (`from pkg import plugins as p`, `import pkg.plugins as p`)
        # whose `__path__` or `__name__` is then iterated or built on
        # (`from . import plugins as p` beside it, `import pkg as p` for a top-level one)
        imported = re.compile((rf"\bfrom[ \t]+(?:[\w.]*\.)?{re.escape(parent)}[ \t]+import\b(?:[^\n(]*|[ \t]*\([^)]*)\b{re.escape(base)}\b"
                               rf"|\bimport[ \t]+(?:[\w.]*\.)?{re.escape(parent)}\.{re.escape(base)}\b|" if parent else "")
                              + rf"\bfrom[ \t]+\.[\w.]*[ \t]+import\b(?:[^\n(]*|[ \t]*\([^)]*)\b{re.escape(base)}\b"
                              + rf"|\bimport[ \t]+{re.escape(base)}\b")
        found: list[str] = []
        for f in dynamic_loaders():
            if f == skip:
                continue
            text = text_of(f)
            if below and not _DISCOVERS_BELOW.search(text):
                continue
            # (a name built under it: in its text, not only its plain literals -- an f-string builds it)
            lits = literals_of(f) if base in text else ""
            if not folder:  # the root: a file there going down from its own folder (`Path(__file__).parent.rglob`)
                # (or any file going down from the working directory: `Path.cwd().rglob`, `os.walk(os.getcwd())`)
                loads = bool(_WALKS_CWD.search(text)) or (posixpath.dirname(f) == "" and bool(
                    _CWD.search(text) or
                    _OWN_FOLDER.search(text) or re.search(r"[\"']\.[\"']", text)))
            elif base in text and under.search(text):
                loads = True
            elif base in text and names.search(lits):
                loads = True  # (its dotted or slashed path in a string: `import_module(f".{n}", "pkg.plugins")`)
            elif base in text and imported.search(text) and re.search(r"\.__name__\b", text):
                loads = True  # (a name built on the package's, imported under another name: `f"{h.__name__}.{n}"`)
            elif posixpath.dirname(f) == folder:
                # the package's own `__init__.py` listing it, or a module naming its own folder: `__path__`,
                # `__package__`, a package `__name__` handed on (`import_module(__name__ + "." + n)`), or the
                # folder of its `__file__` (`Path(__file__).parent`, `os.path.dirname(__file__)`)
                loads = ((posixpath.basename(f) == "__init__.py" and bool(_LOADS_A_FOLDER.search(text)))
                         or bool(_OWN_FOLDER.search(text)))
            elif not _LOADS_A_FOLDER.search(text):
                loads = False
            else:
                # (its bare name only from beside the folder -- `Path(__file__).parent / "plugins"` --
                # elsewhere a word such as "events" names anything)
                loads = base in text and (bool(re.search(rf"\b{re.escape(base)}\.__path__", text))
                                          or (bool(imported.search(text))
                                              and bool(re.search(r"\.__(?:path|name)__\b", text)))
                                          or (posixpath.dirname(f) == posixpath.dirname(folder)
                                              and any(lit in exact for lit in lits.split("\n"))))
            if not loads:
                continue
            if test_code(f):  # a test discovering the folder's modules runs a new one: its own tests
                if not (looks_like_test_file(f) or test_module(f)) or posixpath.basename(f) == "conftest.py":
                    return None  # (a helper, a conftest: whose tests load it isn't known)
                found += _tests_in_files(graph, spans, [f], listed, project)
                continue
            if untested(f):
                continue
            if not measured(f) or (at_start(f) and not importing_files({f}, depth=1)):
                return None
            using, own = users_of_module(f, strict=True), own_coverage(f)
            if using is None or own is None:
                return None
            found += using + own
        return found

    def _new_module(path: str) -> bool:
        if path not in modules or not is_new(path) or not _new_module_scope(path, raw_text):
            return False
        folder = posixpath.dirname(path)
        stem = posixpath.splitext(posixpath.basename(path))[0]
        # loaded by its name from another file -- a dotted string (`import_module("pkg.mod")`, a
        # settings list, `pytest_plugins`) or its path (`run_path`, a subprocess): who runs that is
        # not what imports it
        # -- a test file naming it (`monkeypatch.setattr("pkg.mod.f", ...)`) loads it for its own tests
        named = re.compile(rf"(?<![\w]){re.escape(posixpath.basename(folder))}[./]{re.escape(stem)}(?![\w])")
        naming_tests: list[str] = []
        for f in sorted(set(spans) | set(modules) | set(test_files_of())):
            if f != path and f.endswith(".py") and stem in text_of(f) and named.search(literals_of(f)):
                if not (looks_like_test_file(f) or test_module(f)) or posixpath.basename(f) == "conftest.py":
                    return False  # (code, or a helper of tests: who runs it isn't known)
                naming_tests.append(f)
        found: list[str] = _tests_in_files(graph, spans, naming_tests, listed, project) if naming_tests else []
        # 1. what imports it, directly or through other files (new ones too): its tests, and the
        # tests running code of those files, as for a change to the module's own load-time code
        importers = set(importers_of(path))
        # ...and the files whose imports name it though the graph didn't link them (a namespace
        # package spread over several roots: `from auryn.ingestors.events import celery`)
        spelled = spelled_importers(path) - importers
        for f in spelled:
            importers |= {f} | importers_of(f)
        measured_importer = False
        for f in sorted(importers):
            if measured(f) or test_code(f):
                measured_importer = True
            if importing_files({f}, depth=1):
                continue  # (not where loading starts: what imports it is in `importers` too)
            # where loading starts: a test file, a new file this selection handles itself, a file no
            # test runs, or one a test loads by name -- with the tests that load its folder by name
            if (test_code(f) and posixpath.basename(f) != "conftest.py") or (is_new(f) and f in changed) or untested(f):
                continue
            if at_start(f):
                return False  # loaded by name as the tests start (a conftest, a plugin)
            if not measured(f):
                # a script no recording measured (a benchmark): run by nothing in the suite unless a
                # file names it -- a test running it, whose tests run; code doing so, unknown
                by = script_runners(f)
                if by is None:
                    return False
                found += by
                continue
            loading = loaders_up(posixpath.dirname(f), f)
            if loading is None:
                return False
            found += loading
        # 2. what loads its folder by name (a plugin folder's loader) loads it too
        # ...and what goes down the folders below one further up (`walk_packages(pkg.__path__)`, `rglob`)
        beside = loaders_up(folder, path)
        if beside is None:
            return False
        if not measured_importer and not beside:
            return False
        if importers:
            using = users_of_module(path, strict=True)
            if using is None:
                return False
            found += using
        for f in sorted(spelled):  # (what the graph doesn't link to it: their users, and what runs them)
            using, own = users_of_module(f, strict=True), own_coverage(f)
            if using is None or own is None:
                return False
            found += using + own
        found += beside
        # what its own code does as it loads: changing shared state, anyone may see it; calling into
        # the project (a registering decorator, a base class's hook), the users of what it imports
        effects = _import_effects(raw_text(path))
        if effects == "global":
            return False
        if effects == "calls":
            for t in imported_files(path):
                using, own = users_of_module(t, strict=True), own_coverage(t)
                if using is None or own is None:
                    return False
                found += using + own
        found = [r for r in dict.fromkeys(found) if live(r) and _runnable(r, listed)]
        if not found:
            return False  # no test known to reach it: the folder fallback, as before
        why = (f"may load new {path}" + (" (imports it)" if importers else "")
               + (f" (runs what loads {folder}/ by name)" if beside else ""))
        sel.add(found, why)
        return True

    listed = (TestList(test_list, _TestResolver(graph, spans, source_root, project, modules), spans)
              if test_list is not None else None)
    # a test file a runner runs as a whole (its Module node is the test): any change to it runs it,
    # and so does a new one, by its name
    file_tests = {mid: tids for mid, tids in _rows(
        graph, "UNWIND $ids AS id MATCH (m:Entity {id: id}) WHERE m.is_test = true RETURN m.id, m.test_ids",
        [modules[p] for p in changed if p in modules])}
    # tests the change removed (deleted or renamed), as a resync marked them on the functions they
    # ran -- read first: a deleted file whose tests the resync took is a deleted test file below
    lost_fns: dict[str, list[str]] = {fid: rids for fid, rids in graph.ro_query(
        "MATCH (n:Entity) WHERE n._lost_tests IS NOT NULL RETURN n.id, n._lost_tests").result_set
        if in_project(fid, project)}
    lost_by_file: dict[str, dict[str, None]] = defaultdict(dict)  # a test file -> its lost runner ids, in order
    for rids in lost_fns.values():
        for r in rids or ():
            lost_by_file[r.split("::", 1)[0]][r] = None
    test_files, gone = set(), set()
    file_fixtures = _pytest_fixture_ids(graph, [x for path in changed if _TEST_FILE_NAME.search(path)
                                                for x in spans.get(path, ()) if looks_like_test(x)])
    for path in changed:
        tids = file_tests.get(modules.get(path))
        deleted = source_root is not None and _read(source_root, path) is None
        named = path in (listed.by_file if listed is not None else {})  # a stale list may still name it
        lost = list(lost_by_file.get(path, ()))  # the resync took its tests (its Module, its functions)
        # named like a test (test_x.py, x_test.go) counts only with code in it: a fixture so named isn't one
        if deleted and (tids or named or lost or looks_like_test_file(path)
                        or any(fnmatch.fnmatchcase(path, p) for p in test_patterns)
                        or (_TEST_FILE_NAME.search(path) and bool(spans.get(path)))):
            # a deleted test file (the graph not yet resynced or since, a list or a runner's `tests`
            # naming it): nothing to run -- not its folder's other tests; the code it ran is reported,
            # as a resync reports a removed test
            # (by its path too: a mark may name only some of its tests, a stale list the others)
            gone.update(tids or [*lost, path])
            ran = [r[0] for r in graph.ro_query(f"MATCH (:Entity {{id: $id}})-[:{COVERS}]->(f) RETURN f.id",
                                                {"id": modules[path]}).result_set] if path in modules else []
            for rid in tids or lost or [path]:
                sel.removed_tests.setdefault(rid, []).extend(ran)
        elif tids:
            select_direct_tests(tids, "changed test file")
        elif listed is not None and modules.get(path) in listed.by_node:
            select_direct_tests(listed.by_node[modules[path]], "new test file")
        elif looks_like_test_file(path) and (listed is None or not listed.covers(path)):
            select_direct_tests([path], "new test file")
        elif not (_TEST_FILE_NAME.search(path) and any(looks_like_test(x) and x.id not in file_fixtures
                                                       for x in spans.get(path, ()))):
            continue
        # (a test module no coverage run has seen, test_x.py: its tests are selected one by one below)
        test_files.add(path)
    if listed is not None:
        sel.unlisted_tests = listed.unresolved
        # a test the runner lists but the graph has no function for (a test framework whose tests
        # are not named functions): it runs when its file changes
        for path in changed:
            for rid in listed.by_file.get(path, ()):
                if rid in listed.unresolved:
                    select_direct_tests([rid], f"{path} changed")
    # code a resync removed since the coverage was recorded (a function deleted, or renamed to new
    # code), which the graph no longer has: the tests that ran it still call it (`_gone_ran`, #1342).
    # Not only when the diff names its file: a diff from the coverage commit has the removal in it
    # wherever the file has since moved
    for tid, test_ids, entries in graph.ro_query(
            "MATCH (t:Entity) WHERE t.is_test = true AND t._gone_ran IS NOT NULL "
            "RETURN t.id, t.test_ids, t._gone_ran").result_set:
        if entries and gone_in is not None:
            entries = [e for e in entries if e.rpartition(GONE_SEP)[0] in gone_in]
        if entries and in_project(tid, project):
            path, _, fid = sorted(entries)[0].rpartition(GONE_SEP)
            sel.add([r for r in test_ids or () if live(r) and _runnable(r, listed)],
                    f"ran {fid}, since removed from {path}")
    changed_spans: dict[str, Span] = {}
    dropped: set[tuple[Span, Span]] = set()  # see _changed_inside
    # code no test reaches, in a file no coverage run measured: decided once every new test is
    # selected (a test file's new helper comes before its new tests, which run it already) --
    # (function id or None for the file's top-level code, its file, whether anything imports it)
    unreached: list[tuple[str | None, str, bool]] = []
    # methods of a test class recorded per test (_class_of_tests): its tests run them, so no folder
    # fallback for them -- unless something outside the class calls them (their files, `called_out`:
    # the fallback runs as before, the class's tests selected or not)
    class_only: set[str] = set()
    called_out: set[str] = set()
    class_why: set[str] = set()  # the reasons it selects them by: they show no other function runs

    def outside_readers(path: str, outside: list[tuple[int, int]], file_spans) -> list[Span]:
        """The functions of a Python file that may read what changed outside them (_readers_of_change);
        every one when the file doesn't parse, or the change only removes code there."""
        lay = layout(path) if path.endswith(".py") else None
        if lay is None or path in removed_outside:
            return list(file_spans)
        return _readers_of_change(lay.tree, _read(old_root, path) if old_root is not None else None,
                                  {ln for lo, hi in outside for ln in range(lo, hi + 1)}, file_spans)

    def once_per_process(group: dict[str, Span]) -> None:
        """Of these functions, those that run once per process (`_order_dependent`): their coverage
        names only the first test to reach them -- the tests of what ran them as modules were imported
        (import_time_users), else every test."""
        for fid, at_import, checked in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) "
                                                    "WHERE n._order_dependent = true "
                                                    "RETURN n.id, n._import_time, n._order_check", list(group)):
            if group[fid].path in sel.run_all:  # once per file, not per function
                continue
            # (only run as modules were imported, not flagged by the order check: what it did then is seen
            # by the code that called it, which its name finds)
            users = import_time_users(group[fid]) if at_import and not checked else None
            if users is not None:
                sel.add(users, f"loads code that runs {group[fid].name} as it is imported")
            else:
                sel.run_all.append(group[fid].path)

    def finish() -> Selection:
        # Snapshot the selection before these fallbacks run, as one must not affect the next.
        # (not by a test class's tests alone, selected for a method of it: another function changed in
        # its file may run elsewhere)
        basis = [r for r, whys in sel.tests.items() if any(w not in class_why for w in whys)]
        already_runs = {path: runs_tests_in(path, basis) for _, path, _ in unreached}
        # (a test file's own tests, or tests inherited into it: what makes its helpers run)
        directly_runs = {path for path in already_runs if runs_tests_in(path, own_test_ids.get(path, ()))}
        folded: set[str] = set()  # the folder fallback, once per file
        for fid, path, imported in unreached:
            if untested(path):  # no test runs it: flagged, its importers (if any) selected already
                flag_untested(path, fid)
                continue
            if fid in class_only:
                pass
            elif (not already_runs[path] or path in called_out) and not imported and path not in folded:
                folded.add(path)
                # (a function of a Python script: code the script runs, which builds or configures nothing
                # -- unless the script is one a build or a test run loads by its name, setup.py)
                if not new_module(path):  # (a new module: what imports it or loads its folder, when known)
                    by_folder(path, _non_code_scope(path), builds=not (
                        fid is not None and path.endswith(".py") and posixpath.basename(path) not in _BUILD_SCRIPTS))
            # Imports and folder fallbacks select candidates without showing the helper runs.
            if fid is not None and path not in directly_runs:
                sel.uncovered.append(fid)
        # A new Python module, though a test imports it or runs its code: that test, its own, doesn't show what
        # else loads it (what lists its folder, an import of it that failed until now). Those not looked at yet.
        for path in sorted(changed):
            if not path.endswith(".py") or path not in modules or path in new_module_done or path in folded or (
                    not is_new(path) or test_code(path) or untested(path)):
                continue
            if _new_module_scope(path, raw_text):
                if not new_module(path):
                    by_folder(path, _non_code_scope(path))
            # (a file kept out of that rule, `models.py`: what imports it is selected already, not what lists its folder)
            elif (loading := loaders_up(posixpath.dirname(path), path)) is None:
                by_folder(path, _non_code_scope(path))
            else:
                sel.add([r for r in loading if live(r) and _runnable(r, listed)], f"runs what loads the folder of {path}, which is new, by name")
        return _drop_unlisted(_settle_cases(_drop_gone(sel, gone), case_lists, listed), listed)

    def at_load(path: str, file_spans: list[Span], why: str) -> None:
        """A change to a file's code that runs as it loads: the tests that run any of its
        functions, the tests it defines, and with no test seen to load it, the tests importing it."""
        for rows in _chunks([s.id for s in file_spans], 500):
            for tids in graph.ro_query(
                    f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN DISTINCT t.test_ids",
                    {"ids": rows}).result_set:
                sel.add(tids[0], why)
        # tests defined in (or inherited into) a test file whose module-level code changed
        select_direct_tests(_tests_in_files(graph, spans, [path], listed, project), why)
        if not measured(path):  # no test was seen to load it: the tests importing it
            importing = live_importers(path)
            sel.add(importing, f"imports {path}, which no coverage run measured")
            if not _is_doc(path) and (not importing or untested(path)):  # a process -- unless its own tests run
                unreached.append((None, path, bool(importing)))

    # a JavaScript lockfile whose root workspace's dependencies moved (a single-package repository,
    # a bump of shared tooling): the tests loading a file that imports a moved package -- when every
    # file naming one is code the tests load
    deps_moved: dict[str, tuple[set[str], list[str], str]] = {}  # lockfile -> (other workspaces, users, why)
    inventory: list[str] | None = None  # every file of the new side, read once
    if old_root is not None:
        changed = dict(changed)
        for path in [p for p in changed if posixpath.basename(p) in lockfiles.LOCKFILES]:
            moved = lockfiles.affected_dependencies(path, _read(old_root, path), _read(source_root, path))
            if not moved or not moved.get(""):
                continue
            base = posixpath.dirname(path)
            if inventory is None:
                inventory = _file_inventory(source_root, repo, sides)
            users = _dependency_users(graph, sorted(moved[""]), base, source_root, inventory or None, modules,
                                      project, lambda f: measured(f) or test_module(f) or looks_like_test_file(f))
            if users is None:  # a package no loaded code imports (a tool, a build step's): everything
                continue
            names = ", ".join(sorted(moved[""])[:3]) + (", ..." if len(moved[""]) > 3 else "")
            deps_moved[path] = ({w for w in moved if w}, users, f"{path}: {names} moved")
            manifest = posixpath.join(base, "package.json") if base else "package.json"
            if manifest in changed and _only_dependencies_changed(_read(old_root, manifest),
                                                                  _read(source_root, manifest)):
                del changed[manifest]  # the lockfile says what its new versions moved

    for path, why in _build_time_changes(changed, source_root, repo, sides).items():
        sel.run_all.append(f"{path} ({why})")

    for old, path in _only_moved(sides.diff) if sides is not None else ():
        # moved with no edit: no changed line shows what it breaks (an import of its old path, a config
        # naming it, a tool finding it by its place), so every test -- but for documentation, none
        if not only_docs([old, path]):
            sel.run_all.append(f"{path} (moved from {old})")

    for path, ranges in changed.items():
        if (posixpath.basename(path) == "pyproject.toml" and old_root is not None
                and not any(d.lower() in _DATA_DIRS for d in path.split("/")[:-1])  # (test data: as before)
                and pyproject_metadata_only(_read(old_root, path), _read(source_root, path))
                and all(raw_text(f) is not None for f in sorted(set(spans) | set(modules)))):
            # (a file of the graph's that can't be read, in any language, may read it: as before)
            # its description, classifiers, urls...: what an index shows, as documentation -- but for
            # what may read it: the tests whose files name it (a check that each summary fits PyPI),
            # and those running code that names it (a helper reading the manifest for them)
            select_naming(path, f"names {path}, whose metadata changed",
                          f"run code naming {path}, whose metadata changed", any_language=True)
            # ...and what reads it installed (`importlib.metadata.metadata("pkg")["Summary"]`): the
            # files naming its distribution beside an API reading installed metadata
            # (a conftest's fixture reading it, measured or not: every test below it), unless a file
            # that may be one can't be read -- then as before
            dists = pyproject_dist_names(_read(old_root, path)) | pyproject_dist_names(_read(source_root, path))
            candidates = py_sources()
            reads = [f for f in candidates if _reads_dist_metadata(text_of(f), dists)]
            why = f"reads the installed metadata {path} gives"
            below = [posixpath.dirname(f) for f in reads if posixpath.basename(f) == "conftest.py"]
            in_files = {f for f in reads if f in test_texts} | {
                f for f in candidates if any(not d or f.startswith(d + "/") for d in below)}
            sel.add([r for r in dict.fromkeys(_tests_in_files(graph, spans, in_files, listed, project))
                     if live(r) and _runnable(r, listed)], why)
            select_reading(path, [f for f in reads if measured(f)], why)
            continue
        if (shadowed := _shadowed_module(graph, path, source_root, old_root)) is not None:
            # a new top-level module named as one the code imports from outside the repository (the
            # standard library's `json.py`): whatever imports that may now load this, the test runner
            # itself included
            sel.run_all.append(f"{path} (a new module named as {shadowed}, which it may shadow)")
        if BUILD_CONSTRAINTS in ranges:  # a Go file now compiled, or no longer: its package's tests
            pkg = os.path.dirname(path) or "."
            for tids in _marked(graph, project):
                sel.add([r for r in tids if r.startswith(pkg + "::")], f"{path}: build constraints changed")
            sel.add(_tests_in_files(graph, spans, [p for p in spans if (os.path.dirname(p) or ".") == pkg],
                                    listed, project), f"{path}: build constraints changed")
            ranges = [r for r in ranges if r != BUILD_CONSTRAINTS]
        if _CI_PIPELINE.search(path) and not _is_submodule(source_root, path):
            # a CI pipeline's definition: it may change what every test runs in, whatever it holds.
            # (The tests naming it too: one may read it as data, and a recording that keeps the
            # others' coverage -- a CI file is no code, see run_all_code -- re-records them.)
            sel.run_all.append(path)
            select_naming(path, f"names {path}", f"run code naming {path}", any_language=True)
            continue
        if _CYTHON_SOURCE.search(path) and path not in spans:
            # a compiled module's source changed inside its functions: as if the Python code running
            # it had changed (its order and setup rules apply as to any change); else as before
            users = _cython_users(graph, path, source_root, old_root, spans, project)
            if users is not None:
                for s in users:
                    changed_spans[s.id] = s
                continue
        file_spans = spans.get(path)
        if file_spans and _RUNNER_CONFIG.search(posixpath.basename(path)) and not _is_doc(path):
            # a runner's config is loaded for every test of its folder, whatever it defines
            by_folder(path, _non_code_scope(path))
        if path in decl_spans and ranges and path.endswith(".java"):  # Java's rules, see _inert_value
            ranges = _select_declarations(graph, sel, path, ranges, file_spans or [], decl_spans[path],
                                          source_root, project, decl_spans, old_root, modules, spans, touched)
            if not ranges:
                continue
        # a function new in a test module, a test or what only new tests use: its header (and,
        # before the graph has it, its body) is its own, not the module's load-time code (#1239)
        new_defs = (_new_test_definitions(path, source_root, old_root)
                    if path.endswith(".py") and ranges and recorded_tests_in(path) else None)
        own: set[int] = new_defs.own if new_defs is not None else set()
        if new_defs is not None:
            guessed = {"::".join([path, *q.split(".")]) for q in new_defs.tests}
            if guessed and listed is not None and listed.covers(path):  # the ids it runs them under
                select_direct_tests([r for r in listed.by_file.get(path, ()) if _PARAMS.sub("", r) in guessed],
                                    "new test")
            elif guessed:
                select_direct_tests(sorted(guessed), "new test")
            if own:  # a test module importing this one may inherit a new test method
                sel.add(live_importers(path), f"imports {path}, which has new tests")
            for name, first in new_defs.implicit:  # one the module's tests may run (a hook, a fixture)
                at_load(path, file_spans or [], f"{path}:{first} new {name or 'definition'}, which its tests may run")

        def not_own(parts: list[tuple[int, int]]) -> list[tuple[int, int]]:
            """`parts` less the lines of new definitions that are their own; a part those split keeps
            only its pieces that hold code."""
            if not own:
                return parts
            out = []
            for lo, hi in parts:
                if not any(ln in own for ln in range(lo, hi + 1)):
                    out.append((lo, hi))
                    continue
                pieces: list[list[int]] = []
                for ln in range(lo, hi + 1):
                    if ln in own:
                        continue
                    if pieces and pieces[-1][1] == ln - 1:
                        pieces[-1][1] = ln
                    else:
                        pieces.append([ln, ln])
                out += [(a, b) for a, b in pieces if not _only_comments(source_root, path, a, b)]
            return out
        # a function header's decorators, defaults, annotations run as the file loads, as code
        # outside any function does: a change to them is one to that code (and to the function)
        # (a decorator is above the `def` line a function's span starts on: outside it already)
        header_at = _definition_change(path, ranges, source_root, old_root, own) if any(
            s.lo <= hi and s.hi >= lo for lo, hi in ranges for s in file_spans or ()) else None
        if ranges and _declarative(path) is not None:  # declarations, read by name (refer_declarations)
            bodied = with_bodies(path)
            outside = [p for lo, hi in ranges for p in _outside_spans(lo, hi, bodied)]
            if old_side_outside(path):
                outside = list(ranges)  # (a declaration deleted beside a function: its line is the function's)
            if outside and (leftover := refer_declarations(path, outside)) is not None:
                ranges = sorted([p for lo, hi in ranges for p in _inside_spans(lo, hi, bodied)] + leftover)
                if not measured(path):  # (a test may read the file as data: `open("src/error.rs")`)
                    select_naming(path, f"names {path}", f"run code naming {path}", any_language=True)
                if not ranges:
                    continue
        if path in modules:  # code outside any function, run as the file loads: the tests that loaded it
            # (the hunks code_changes kept hold code on one side or the other: commenting a
            # constant out is a change; and a hunk's lines outside its functions count)
            outside = [part for lo, hi in ranges for part in _outside_spans(lo, hi, file_spans or ())]
            touches = any(s.lo <= hi and s.hi >= lo for lo, hi in ranges for s in file_spans or ())
            # (a range of only comments now held code before -- code_changes kept it -- so it stays)
            outside = [(lo, hi) for lo, hi in not_own(outside) if not (
                touches and _only_imports(source_root, path, lo, hi) and not _only_comments(source_root, path, lo, hi)
                and not keeps_import(path, file_spans))]
            if header_at is not None:
                outside = sorted(outside + [(header_at, header_at)])
            if path in removed_outside and not outside:  # removed, by its old line (see _on_new_side)
                outside = [(removed_outside[path], removed_outside[path])]
            if outside and (rest := resolve_constants(path, outside)) is not None:
                outside = rest  # plain data its functions read: they changed (above), not its load-time code
            loaded_by = graph.ro_query(
                f"MATCH (m:Entity {{id: $id}}) OPTIONAL MATCH (t)-[c:{COVERS}]->(m) "
                "RETURN m._order_dependent, collect(DISTINCT CASE WHEN t IS NULL THEN NULL "
                "ELSE [t.test_ids, null, null] END), m._order_check, m._order_scope",
                {"id": modules[path]}).result_set
            at_import, covering, once, shared = loaded_by[0] if loaded_by else (None, [], None, None)
            if outside and once and path not in sel.run_all:
                # the order check saw it load under different tests in two runs (imported lazily):
                # its coverage names only whichever test loaded it first
                sel.run_all.append(path)
            if outside and shared:  # loaded by the tests of these files together: all of them
                prefixes = tuple(f + "::" for f in shared)
                sel.add([t for tids in _marked(graph, project) for t in tids if t.startswith(prefixes)]
                        + _tests_in_files(graph, spans, shared, listed, project),
                        f"{path}:{outside[0][0]} is set up once for the tests of {', '.join(shared)}")
            if outside and at_import and covering and path not in sel.run_all and (not file_spans or _rows(
                    graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._import_time = true RETURN n.id LIMIT 1",
                    [s.id for s in file_spans])):
                # its load-time code ran in every test and under some tests' own coverage too (a
                # process loading it again: a child a fixture every test uses starts, and a test's
                # own), and a function of it runs in every test (`_import_time`, which no COVERS edge
                # names), or it has no function at all (all it does is that code): what of its code
                # outside any function runs, every test may -- a change there not only to a function's
                # header (the header rules)
                removed_only = path in removed_outside and outside == [(removed_outside[path], removed_outside[path])]
                heads = _python_header_lines(_read(old_root if removed_only else source_root, path))
                if any(ln not in heads for lo, hi in outside for ln in range(lo, hi + 1)):
                    sel.run_all.append(path)
            if outside and at_import and covering and path not in sel.run_all:
                # every test ran its load-time code (a child process each loads it again), some under
                # their own coverage too: those, below, and the tests running its functions, which read it
                for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) "
                                            "RETURN DISTINCT t.test_ids", [s.id for s in file_spans or ()]):
                    sel.add(tids, f"{path}:{outside[0][0]} outside any function, read by its functions")
                load_readers.update({s.id: s for s in outside_readers(path, outside, file_spans or ())})
            if outside and at_import and not covering and path not in sel.run_all:
                # its constants ran at import: the tests running the file's functions read them;
                # none known, every test module may import them (see ingest_coverage)
                users = _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) "
                                     "RETURN DISTINCT t.test_ids", [s.id for s in file_spans or ()])
                for (tids,) in users:
                    sel.add(tids, f"{path}:{outside[0][0]} outside any function, read by its functions")
                load_readers.update({s.id: s for s in outside_readers(path, outside, file_spans or ())})
                if not users:
                    # nothing of its own to run (dataclasses, constants): what uses it does -- the
                    # tests importing it, and those running code of the files using it; with no
                    # such file (loaded by name, a plugin), any test may
                    using = users_of_module(path)
                    sel.add(using, f"{path}:{outside[0][0]} outside any function, used by these tests' code")
                    if not using:
                        sel.run_all.append(path)
            if outside:
                # (whole: a module's code runs once, under the first case that imports it -- the
                # others read its values too)
                for tids, _kept, _only in covering:
                    sel.add(tids, f"{path}:{outside[0][0]} outside any function")
                # what a function of it caches may be read by tests its coverage doesn't name
                for (fid,) in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) "
                                           f"WHERE {process_cached('n')} "
                                           "RETURN n.id", [x.id for x in file_spans or ()]):
                    select_memo(fid, f"{path}:{outside[0][0]} outside any function, beside {span_of()[fid].name}, "
                                     "which caches its result")
                if test_module(path):  # its own import ran it, once: another test module may read it too
                    sel.add(live_importers(path), f"imports {path}, whose code outside any function changed")
            if file_spans is None and (covering or at_import):  # its load-time code is all there is
                continue
            # no test loads it (a runner's config, a script): the fallbacks below, as for a non-code file
        if file_spans is None and path in test_files:  # selected as a whole above
            continue
        if (file_spans is None and _CI_CONFIG.search(path) and not _DEPENDENCY_NAME.search(posixpath.basename(path))
                and not _is_submodule(source_root, path)):
            # a CI service's own config (a workflow, Dependabot's): the service reads it, not a test
            # run -- the tests naming it, which may read it as data, and not its folder's: code the
            # tests run beside it (.github/scripts) doesn't load it, and above that is every test
            select_naming(path, f"names {path}", f"run code naming {path}", any_language=True)
            continue
        if file_spans is None:
            symbols = [x for x in symbols_in_ranges(graph, {path: [_FULL]})[0] if in_project(x["id"], project)]
            if symbols and path.endswith(CLASS_SOURCES):  # a class with no method of its own may inherit tests
                sel.add(jvm_inherited_test_ids(graph, [path], project), f"{path} changed (inherited tests)")
            if symbols and path in modules and not measured(path):  # an enum, a type: unmeasured
                importing = live_importers(path)
                if untested(path):  # measured, and no test ran it: code no test runs
                    flag_untested(path)
                    select_users(path)
                if importing:
                    sel.add(importing, f"imports {path}, which no coverage run measured")
                elif new_module(path):  # new: what imports it or loads its folder by name
                    pass
                elif not untested(path) and not _is_doc(path):  # no importer: its folder's tests, or all at the top
                    scope = _non_code_scope(path)
                    if scope:
                        by_folder(path, scope)
                    elif path not in declared:  # a declared test at the root runs itself (add_test_files)
                        sel.run_all.append(path)
            if not symbols and path in modules and not measured(path) and not _is_doc(path):
                # code no test was seen to load (a module of constants, a script): as for unmeasured
                # code in a function, the tests whose files import it -- and with none (a runner's
                # or a framework's config, loaded by a tool), the folder rules below
                importing = live_importers(path)
                if untested(path):  # measured, and no test ran it (a script): code no test runs
                    flag_untested(path)
                    select_users(path)
                    sel.add(importing, f"imports {path}, which no coverage run measured")
                    continue
                if importing:
                    sel.add(importing, f"imports {path}, which no coverage run measured")
                    if not _RUNNER_CONFIG.search(posixpath.basename(path)):
                        continue  # a runner's config (jest.config.ts) also reaches its folder's tests
            if not symbols and not _is_doc(path):
                if path in modules and new_module(path):  # new: what imports it or loads its folder by name
                    continue
                scope = _non_code_scope(path)
                if os.path.basename(path) in lockfiles.LOCKFILES and old_root is not None:
                    if path in deps_moved:  # its root's moved dependencies: the tests loading their users
                        ws, users, why = deps_moved[path]
                        _select_files(graph, sel, spans, modules, users, listed, project, why, path)
                    else:
                        ws = lockfiles.affected_workspaces(path, _read(old_root, path), _read(source_root, path))
                    if ws is not None and "" not in ws:
                        base = os.path.dirname(path)
                        for w in sorted(ws):
                            _select_workspace(graph, sel, spans, modules, posixpath.join(base, w) if base else w,
                                              listed, project, f"{path}: the dependencies of {w} changed", path)
                        continue
                if not scope and path in declared:
                    continue  # a declared test at the root runs itself (add_test_files): not "anything"
                if (not scope or _is_submodule(source_root, path)  # (a JavaScript lockfile: its folder's tests)
                        or (_DEPENDENCY_NAME.search(os.path.basename(path))
                            and os.path.basename(path) not in lockfiles.LOCKFILES)):
                    # the root's, a submodule's new commit, dependencies: anything. Dependencies of
                    # code under their folder that runs once per process: named as code, as
                    # _select_workspace does (`tests-for`'s run_all_code)
                    name = os.path.basename(path)
                    if (_DEPENDENCY_NAME.search(name) or name in lockfiles.LOCKFILES) and _runs_once_under(
                            graph, spans, modules, os.path.dirname(path), project):
                        sel.run_all.append(f"{path} (its code runs once per process)")
                    else:
                        sel.run_all.append(path)
                    continue
                by_folder(path, scope)
            continue
        if path.endswith(CLASS_SOURCES) and old_root is not None and _read(old_root, path) is None:
            sel.add(jvm_inherited_test_ids(graph, [path], project), f"{path} is new (inherited tests)")
        # (a range wholly within new definitions of their own touches no existing function: in the
        # base commit's graph, a function below it has its old lines, which the new code now holds)
        hits = {(lo, hi): [s for s in file_spans if s.lo <= hi and s.hi >= lo]
                if not own or not set(range(lo, hi + 1)) <= own else [] for lo, hi in ranges}
        on_a_line.update(s.id for hit in hits.values() for s in hit)
        if path.endswith(".rs"):
            hits = _changed_inside(graph, hits, file_spans, _read(source_root, path), _read(old_root, path), dropped)
        file_changed = any(hits.values())
        # a changed import rebinds what the file's functions read: those that read it changed (and with
        # no function changed, the import is load-time code below too -- unless the diff anchors a
        # deleted import on a blank line, as at a file's top: then only its readers say who it reaches)
        for s in import_readers(path, file_spans):
            changed_spans[s.id] = s
        # (a declarative language's import -- Rust's `use super::*;` -- runs nothing as the file loads,
        # and no code reads it through the module as it runs: it is read by name, refer_declarations)
        if not ranges:
            pass
        elif _declarative(path) is not None:
            glob_reexport_changed(path)
        elif import_names(path) is None:
            # what a changed import binds isn't known (a star import): load-time code, wherever the
            # diff puts the change -- a deleted first line is on the function or blank line below it
            why = f"{path}: a changed import binds what no one knows"
            at_load(path, file_spans, why)
            # ...and a test reading a name of the module (`lib.sep`) may have read one it bound
            add_module_users(path, why)
        elif path in modules and (names := import_names(path)) and any(
                _reads_through(_read(source_root, f), path, names) for f in importing_files({path})):
            # a name it bound (or binds) read through the module by a file importing it (`lib.sep`,
            # `from lib import sep`): the tests using the module
            add_module_users(path, f"{path}: a changed import binds a name its importers read")
        if file_changed and test_module(path):
            # a test module's function may run at its import (`LIMIT = make_limit()`), credited to
            # its own tests: a test module importing it found it loaded, so coverage can't show it
            sel.add(live_importers(path), f"imports {path}, which changed")
        if untested(path) and (file_changed or _macro_names(_read(source_root, path)) != _macro_names(_read(old_root, path))
                               or _removed_declarations(_read(old_root, path), _read(source_root, path))):
            # a constant (a macro) changed beside a function changed (its tests: none), one removed
            select_users(path, macros=any(not any(s.lo <= n <= s.hi for s in file_spans)
                                          for (lo, hi), hit in hits.items() if hit for n in range(lo, hi + 1)))
        for (lo, hi), hit in hits.items():
            for s in hit:
                changed_spans[s.id] = s
            # (a hunk through a function can hold code outside every function too: a class's
            # header renamed above the methods it keeps, a constant beside a new function)
            parts = [p for p in _outside_spans(lo, hi, file_spans) if _holds_code(source_root, path, *p)] \
                if hit else [(lo, hi)]
            for lo, hi in not_own(parts):
                if _only_comments(source_root, path, lo, hi) or set(range(lo, hi + 1)) <= const_lines.get(path, set()):
                    continue
                # imports a change to this file's functions needs: those functions' tests are selected,
                # with those reading what the imports bind (below)
                if file_changed and _only_imports(source_root, path, lo, hi) and not keeps_import(path, file_spans):
                    continue
                # module-level code, a Go var initializer, an import
                at_load(path, file_spans, f"{path}:{lo} outside any function")
                if untested(path):  # declarations of code no test runs: the code using them
                    select_users(path)
                header_at = None  # the file's load-time code is selected for, once
                break
        if header_at is not None:  # the same, for the code a function's header runs at import
            at_load(path, file_spans, f"{path}:{header_at} in a function's header, run at import")
    # code outside any function the change removed, in a hunk through a function: as the same added (#1373)
    for path, line in sorted(removed_outside.items()):
        if path in changed and path not in decl_resolved and (path not in const_lines or path in headers_removed):
            at_load(path, spans.get(path, []), f"{path}: code outside any function removed (line {line} before)")
    # tests the change removed (deleted or renamed, read above), and the functions no test runs any more
    if lost_fns:
        for fid, rids in lost_fns.items():
            for r in rids or ():
                sel.removed_tests.setdefault(r, []).append(fid)
        still = {r[0] for r in _rows(graph, f"UNWIND $ids AS id MATCH ()-[:{COVERS}]->(f:Entity {{id: id}}) "
                                            "RETURN DISTINCT f.id", list(lost_fns))}
        sel.uncovered += sorted(f for f in lost_fns if f not in still)
    # a test whose last run failed runs again until it passes (with `cases`, the cases that failed)
    for tid, tids, kept, failed_cases, fids in graph.ro_query(
            "MATCH (t:Entity) WHERE t.is_test = true AND t.last_failed = true "
            "RETURN t.id, t.test_ids, t._cases, t._failed_cases, t._failed_ids").result_set:
        if in_project(tid, project):
            if cases and kept and failed_cases and len(tids or ()) == 1:  # the failed cases, by id
                case_lists[tids[0]] = list(kept)  # (one since removed names nothing the runner has)
                sel.add([f"{tids[0]}[{c}]" for c in failed_cases], "failed last run")
            else:  # the ids that failed, not an inherited test's every class
                sel.add(failing_ids(tids, fids), "failed last run")
    # nor has one whose every case was skipped when recorded: what it tests never ran
    for tid, tids, sids in graph.ro_query("MATCH (t:Entity) WHERE t.is_test = true AND t.last_skipped = true "
                                          "RETURN t.id, t.test_ids, t._skipped_ids").result_set:
        if in_project(tid, project):  # (of an inherited test, the ids that were, if known)
            sel.add([i for i in tids or () if i in (sids or ())] or tids, "skipped when recorded")
    # nor has a case that ran code, then skipped: it alone, with `cases`
    for tid, tids, kept, late in graph.ro_query(
            "MATCH (t:Entity) WHERE t.is_test = true AND t._skipped_cases IS NOT NULL "
            "RETURN t.id, t.test_ids, t._cases, t._skipped_cases").result_set:
        if in_project(tid, project):
            if cases and kept and len(tids or ()) == 1:
                case_lists[tids[0]] = list(kept)
                sel.add([f"{tids[0]}[{c}]" for c in late], "skipped when recorded")
            else:
                sel.add(tids, "skipped when recorded")
    # nor has one the recording saw but found no node for: no coverage of it is stored. Not one the
    # change deletes (its file gone from the new side), nor one the runner's list no longer has.
    unknown = [r for r in unknown_tests(graph, project) if live(r)
               and not (listed is not None and r not in listed.id_set and _speaks_for(listed, r))]
    # a file-based id only, by a suffix the graph knows files by: a Go id names its package's folder
    file_suffixes = {os.path.splitext(p)[1] for p in spans} - {""}
    files_gone = {f for f in {r.split("::", 1)[0] for r in unknown}
                  if os.path.splitext(f)[1] in file_suffixes and source_root is not None
                  and _read(source_root, f) is None}
    sel.add([r for r in unknown if r.split("::", 1)[0] not in files_gone], "no node in the graph")
    # nor has a test class no runner lists (a test project no runner covers): what it runs is unknown.
    # Its runner id goes on even when the runner's list lacks it -- that runner leaves it out, which
    # is the point: another job runs it (see _drop_unlisted)
    # (not one whose file the change deletes: the exemption would keep it past the runner's list)
    never = [r for r in never_listed_tests(graph, project) if live(r)]
    never_files = {r.split("::", 1)[0] for r in never}
    never_gone = {f for f in never_files if source_root is not None and _read(source_root, f) is None}
    sel.add([r for r in never if r.split("::", 1)[0] not in never_gone], NEVER_LISTED)
    # nor has one that started a process whose coverage wasn't recorded: what it ran there is unknown
    sel.add([r for r in sorted({_PARAMS.sub("", r) for r in unrecorded_children(graph, project)}) if live(r)
             and not (listed is not None and r not in listed.id_set and _speaks_for(listed, r))],
            "starts processes whose coverage wasn't recorded")
    changed_spans.update((s.id, s) for path in changed for s in spans.get(path, ()) if s.id in touched - on_a_line)
    sel.changed = sorted(changed_spans)
    # (a function reading what changed outside any function of its file, its COVERS selected above:
    # one run once per process too)
    once_per_process(load_readers)
    for fid, files in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_scope IS NOT NULL "
                                   "RETURN n.id, n._order_scope", [k for k in load_readers if k not in changed_spans]):
        prefixes = tuple(f + "::" for f in files)  # (setup shared by a class's or module's tests: all of them)
        sel.add([t for tids in _marked(graph, project) for t in tids if t.startswith(prefixes)]
                + _tests_in_files(graph, spans, files, listed, project),
                f"shares {load_readers[fid].name}'s setup with the test that ran it first")
    if not changed_spans:
        return finish()
    ids = list(changed_spans)
    props = dict((r[0], (r[1], r[2])) for r in graph.ro_query(
        "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id, n.is_test, n.test_ids", {"ids": ids}).result_set)
    # what a changed Rust function holds (functions written in its macro calls) depends on it: a test may
    # have run only one of those, the enclosing function having run before the test was measured (a
    # registration at start-up)
    held: dict[str, list[Span]] = defaultdict(list)  # inner function -> the changed ones around it
    affected = dict(changed_spans)
    for s in changed_spans.values():
        for i in spans.get(s.path) or () if s.path.endswith(".rs") else ():
            if _nested(i, (s,)):
                held[i.id].append(s)
                affected[i.id] = i
    # code that runs once per process: its coverage names only the first test to reach it
    once_per_process({k: v for k, v in affected.items() if k not in load_readers})
    # setup shared by the tests of a class or module: every test in the files it is credited to
    scoped = dict(_rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_scope IS NOT NULL "
                               "RETURN n.id, n._order_scope", list(affected)))
    if scoped:
        all_ids = [tid for tids in _marked(graph, project) for tid in tids]
        for fid, files in scoped.items():
            prefixes = tuple(f + "::" for f in files)
            sel.add([t for t in all_ids if t.startswith(prefixes)] + _tests_in_files(graph, spans, files, listed, project),
                    f"shares {affected[fid].name}'s setup with the test that ran it first")
    # code a cache runs once per process (a memoized function, or what only one calls): like the code
    # above, its coverage names only the first test to reach it -- every test that can reach it
    memo = _memo_anchors(graph, list(affected))
    for fid, anchors in sorted(memo.items()):
        for a in sorted(anchors):
            name = span_of()[a].name if a in span_of() else a
            select_memo(a, f"can reach {name}, which caches its result" if a == fid
                        else f"can reach {name}, which caches what {affected[fid].name} computes")
    covered: set[str] = set()
    for fid, tids, kept, only in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[c:{COVERS}]->(f:Entity {{id: id}}) "
                                              "RETURN f.id, t.test_ids, t._cases, c._only", ids):
        covered.add(fid)
        sel.add(by_case(tids, kept, only), f"covers {changed_spans[fid].name}")
    for fid, tids, kept, only in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[c:{COVERS}]->(f:Entity {{id: id}}) "
                                              "RETURN f.id, t.test_ids, t._cases, c._only", list(held)):
        covered.update(s.id for s in held[fid])
        if fid not in changed_spans:
            sel.add(by_case(tids, kept, only), f"covers {affected[fid].name}, inside {held[fid][0].name}")
    for outer, inner in sorted(dropped, key=lambda pair: (pair[0].id, pair[1].id)):
        for tids, kept, only in graph.ro_query(
                f"MATCH (t)-[c:{COVERS}]->(f:Entity {{id: $id}}) WHERE c._inner IS NULL OR NOT $name IN c._inner "
                "RETURN t.test_ids, t._cases, c._only", {"id": outer.id, "name": inner.name}).result_set:
            sel.add(by_case(tids, kept, only), f"covers {outer.name}, recorded before {inner.name} was measured apart")
    # a test whose coverage is taken per class (one server or fixture per class): an edit to any
    # of its methods changes that test
    in_test_class = dict(graph.ro_query(
        "UNWIND $ids AS id MATCH (k:Entity)-[:HAS_METHOD]->(:Entity {id: id}) WHERE k.is_test = true "
        "RETURN id, k.test_ids", {"ids": ids}).result_set)
    # ... and one whose coverage is taken per test, its methods the tests: an edit to its other
    # methods (setup, teardown, helpers) changes the tests of the class and of those extending it
    class_tests = _class_of_tests(graph, [f for f in ids if f not in in_test_class and f not in covered])
    # a pytest fixture named like a test is never collected as one (#1444)
    changed_fixtures = _pytest_fixture_ids(graph, [x for x in changed_spans.values() if looks_like_test(x)])
    annotations = dict(_rows(graph, "UNWIND $ids AS id MATCH (m:Entity {id: id}) WHERE m.annotations IS NOT NULL "
                                    "RETURN m.id, m.annotations", [f for f, x in changed_spans.items()
                                                                  if x.path.endswith(CLASS_SOURCES)]))
    # C# (a test is its class): the kind of each changed method, a constructor being xUnit's setup
    cs_kind = dict(_rows(graph, "UNWIND $ids AS id MATCH (m:Entity {id: id}) RETURN m.id, m.kind",
                         [f for f, x in changed_spans.items() if x.path.endswith(_CLASS_LEVEL)]))
    for fid, s in changed_spans.items():
        is_test, test_ids = props.get(fid, (None, None))
        if is_test:
            if fid in unplaced and not re.search(rf"(?<!\w){re.escape(s.name.rsplit('.', 1)[-1])}(?!\w)",
                                                 _read(source_root, s.path) or s.name):
                continue  # deleted or renamed
            select_direct_tests(test_ids, "changed test")
            if listed is not None:
                select_direct_tests(listed.by_node.get(fid), "changed test")
            continue
        if fid in in_test_class:
            select_direct_tests(in_test_class[fid], "changed test (method of a test class)")
            if not s.path.endswith(_CLASS_LEVEL):
                continue
            # C#: a test class may be another's base, whose tests run this method too (below)
        if fid in unplaced and not re.search(rf"(?<!\w){re.escape(s.name.rsplit('.', 1)[-1])}(?!\w)",
                                             _read(source_root, s.path) or ""):
            continue  # deleted or renamed: what is in its place now is a change to the file's own code, selected above
        if s.path.endswith(_CLASS_LEVEL) and _jvm_test_annotated(annotations.get(fid)):
            # a C# test method, its own class's or a base class's: the classes that run it, whatever
            # the coverage saw (a test filtered out where the recording ran may run in another job)
            rids = jvm_test_ids(graph, [fid], project).get(fid)
            if rids:
                select_direct_tests(rids, "changed test")
                continue
        if listed is not None and fid in listed.by_node:
            select_direct_tests(listed.by_node[fid], "new test")  # every id the runner runs it under
            continue
        guess = listed is None or not listed.covers(s.path)
        if guess and s.path.endswith(".rs"):
            rid = rust_test_id(s.path, _read(source_root, s.path), s.lo, s.name)
            if rid:
                select_direct_tests([rid], "new test")
                continue
        if guess and s.path.endswith(CLASS_SOURCES):
            rids = jvm_test_ids(graph, [fid], project).get(fid)
            if rids:
                select_direct_tests(rids, "new test")
                continue
        # (a function defined inside a test is code that test runs: as any new code, below)
        # (not C#'s: a test is an attributed method, and `TestBase()` a constructor, below)
        if (guess and looks_like_test(s) and not s.path.endswith(_CLASS_LEVEL)
                and not _nested(s, spans.get(s.path, ()))
                and fid not in changed_fixtures):
            rids = _guessed_test_ids(s, spans.get(s.path, ()))
            if rids:
                select_direct_tests(rids, "new test")
            else:  # a test with no runner id would be dropped without a word: flag it
                sel.uncovered.append(fid)
            select_direct_tests(_inherited_runner_ids(graph, fid, s.name), "new test (inherited)")
            continue
        if s.path.endswith(CLASS_SOURCES) and (_jvm_lifecycle(annotations.get(fid)) or (
                s.path.endswith(_CLASS_LEVEL) and (s.name in _XUNIT_LIFECYCLE or str(cs_kind.get(fid) or "").upper() == "CONSTRUCTOR"))):
            # setup or teardown, new or with no coverage yet: every test of its class runs it
            # its class's, and those of every class that extends or implements it (an abstract base's hook)
            files = [s.path] + [f for (f,) in _rows(
                graph, "UNWIND $ids AS id MATCH (k)-[:HAS_METHOD]->(:Entity {id: id}) "
                       "MATCH (sub)-[:EXTENDS|IMPLEMENTS*1..8]->(k) MATCH (top)-[:HAS_NESTED_TYPE*0..6]->(sub) "
                       f"MATCH {_FILE_OF_TOP} WHERE f.path IS NOT NULL OR f.file_path IS NOT NULL "
                       "RETURN DISTINCT coalesce(f.path, f.file_path)", [fid]) if f]
            sel.add(_tests_in_files(graph, spans, sorted(set(files)), listed, project),
                    f"{s.name} sets up its class's tests")
            continue
        if fid in covered:
            continue
        if (not _is_new(s, changed.get(s.path, []), inert_lines(s.path, _read(source_root, s.path)))
                and measured(s.path)):
            # existing code no test ran: the tests that ran its (unchanged) callers did not enter it
            # before and do not now -- what could make them (an edited caller, a changed constant)
            # is in the diff too and selects its own tests. Flagged, not walked.
            sel.uncovered.append(fid)
            continue
        if fid in class_tests:
            # a method of a test class recorded per test (#1399): its class's tests run it, and those
            # of the classes extending it -- not every test above its folder. Those no recording
            # marked too (skipped, or none of their own lines ran), by the runner's list or by name.
            ct = class_tests[fid]
            files = sorted({f for f, _ in ct.keys})
            rids = ct.rids + [r for r in _tests_in_files(graph, spans, files, listed, project)
                              if _test_class_of(r) in ct.keys or r in files]  # (a whole file, by name)
            why = f"{s.name} is a method of the test class {ct.name}"
            class_why.add(why)
            sel.add([r for r in dict.fromkeys(rids) if live(r)], why)
            # a call the fast pass didn't resolve, outside those classes' methods (a module's
            # function, a fixture), to it or to a method of theirs calling it -- in the classes'
            # files, the files importing them (a conftest's fixture, a helper module), and the
            # conftest.py files above them (comments and docstrings aside). A dynamic lookup there
            # (getattr) may name anything; a file that can't be read, anything too.
            homes = {f for f, _ in ct.keys} | {s.path} | ct.above | {f for f, _ in ct.unresolved}
            importers = importing_files(homes) - homes
            scan = homes | importers
            for f in homes:
                d = posixpath.dirname(f)
                while True:
                    scan.add(posixpath.join(d, "conftest.py") if d else "conftest.py")
                    if not d:
                        break
                    d = posixpath.dirname(d)
            scan_lines: dict[str, list[str]] = {}
            skips: dict[str, set[int]] = {}
            unread = False
            for f in sorted(scan):
                t = _read(source_root, f)
                if t is None:
                    unread = unread or f in homes or f in modules  # (no such conftest.py)
                    continue
                scan_lines[f], skips[f] = t.splitlines(), set(inert_lines(f, t) or ())
            mine = [x for f in scan_lines for x in spans.get(f, ()) if x.id in ct.members]
            above = [x for f in scan_lines for x in spans.get(f, ()) if x.id in ct.inherited]

            def plain_bases(f: str) -> set[str]:
                import ast
                try:
                    return _plain_bases(ast.parse("\n".join(scan_lines[f])))
                except (SyntaxError, ValueError):
                    return set()

            def calls(body: str, names: set[str]) -> bool:
                """A use of one of `names` (a call, an attribute, an alias, quoted) -- not its own `def`."""
                return any(re.search(rf"(?<!def )(?<!\w){re.escape(n)}(?!\w)", body) for n in names)

            def on_self(body: str, names: set[str]) -> bool:
                return any(re.search(rf"\b(?:self|cls)\.{re.escape(n)}(?!\w)", body) for n in names)

            def body(x) -> str:
                return "\n".join(ln for n, ln in enumerate(scan_lines[x.path][x.lo - 1:x.hi], x.lo) if n not in skips[x.path])

            dynamic = re.compile(r"\b(?:getattr|methodcaller|attrgetter|vars|getmembers)\s*\(|__dict__\s*\[")
            # by name too, through the classes' own methods (in any of those files): one using it (a
            # call no pass resolved), or looking a name up, passes it on to whatever calls it. A method
            # of a class they extend passes it on when it calls it on itself (a template method);
            # naming it otherwise (`TestX().helper()`), it runs it for its other subclasses too.
            names, grew, outside = set(ct.names), True, ct.outside or unread
            # a base no pass resolved (a mixin from elsewhere) may call it on itself, unseen -- but
            # `object` and unittest's test cases, when the module binds the name to nothing else
            for f, b in ct.unresolved:
                outside = outside or f not in scan_lines or b.replace(" ", "") not in plain_bases(f)
            while grew and not outside:
                grew = False
                for x in mine + above:
                    short = x.name.rsplit(".", 1)[-1]
                    b = body(x)
                    if x.id in ct.inherited and calls(re.sub(  # a use of it other than on itself
                            r"\b(?:self|cls)\.(?:" + "|".join(map(re.escape, sorted(names))) + r")(?!\w)", "_", b), names):
                        outside = True
                        break
                    if short in names:
                        continue
                    if (on_self(b, names) if x.id in ct.inherited else calls(b, names)) or dynamic.search(b):
                        names.add(short)
                        grew = True
            # a special method (`__call__`, `__eq__`) runs with no name written at all
            outside = outside or any(n.startswith("__") and n.endswith("__") for n in names)
            for f in sorted(scan_lines):
                if outside:
                    break
                inside = [(x.lo, x.hi) for x in mine + above if x.path == f]
                rest = "\n".join(ln for n, ln in enumerate(scan_lines[f], 1)
                                 if n not in skips[f] and not any(lo <= n <= hi for lo, hi in inside))
                outside = calls(rest, names) or bool(dynamic.search(rest))
                # a fixture handing out an instance (made there, or by a module it imports): its
                # consumers needn't import anything
                outside = outside or (posixpath.basename(f) == "conftest.py" and f not in homes
                                      and (f in importers or calls(rest, {n for _, n in ct.keys})))
            # what reaches it otherwise still selects (its callers, its file's importers: a call the
            # fast pass didn't resolve); called from outside, the folder fallback too
            if outside:
                called_out.add(s.path)
            else:
                class_only.add(fid)
        # new code, or code in a file no test was ever seen to run a line of: that file was most
        # likely outside what the coverage measured (a helper running in the test runner's own
        # process, while the run recorded the application's) -- so its callers say who runs it
        # only tests that will run count as reaching it: a deleted or unlisted caller must not stand
        # in for the fallbacks below
        walked = [(kept, real) for tids, real in _tests_reaching(graph, fid)
                  if (kept := [r for r in tids if live(r) and _runnable(r, listed)])]
        for tids, real in walked:
            sel.add(tids, f"reaches {s.name} over CALLS" if real else f"may reach {s.name} (handed on as a value)")
        # a test reached only through a function handed on as a value selects, but doesn't show
        # `fid` runs: like an import, it leaves the flag on -- and the folder fallback below
        reached = [tids for tids, real in walked if real]
        if not measured(s.path) and not (_declarative(s.path) is not None and old_root is not None
                                         and _read(old_root, s.path) is None and in_artifact(s.path)):
            # (a new file of a declarative language the measured build holds -- its module declared
            # by one it measured -- is measured code no test ran yet: flagged, as below)
            # calls through a value the fast pass can't type are missing from CALLS; an import
            # isn't: every test whose file imports this one, directly or through others
            importing = live_importers(s.path)
            sel.add(importing, f"imports {s.path}, which no coverage run measured")
            # unless a caller shows it runs, it stays flagged uncovered (--fail-on-uncovered): see finish
            if not reached:
                unreached.append((fid, s.path, bool(importing)))
                continue
        if not reached:
            sel.uncovered.append(fid)
    return finish()


_MEMO_DEPTH = 4  # CALLS hops searched up from a changed function for the memoized ones it runs under


def _memo_anchors(graph, ids: list[str]) -> dict[str, set[str]]:
    """The memoized functions (a node marked `memoized`, see the Python ingestor's
    `file_parser._mark_memoized`, and not `_per_object`: process_cached) each of `ids` may compute
    for: itself when memoized, and every one calling it within _MEMO_DEPTH calls, on any path -- another caller, a test's included, doesn't
    stop a cache from keeping what it computed. A cache keeps that for the rest of the process, so
    its coverage, and that of what runs under it, names only the first test to run it. Walked down
    from the memoized functions (few) rather than up from `ids` (a diff's, maybe thousands); below
    another memoized function, that one stands for them (its callers: _memo_reach)."""
    if not ids:
        return {}
    memo = [i for (i,) in graph.ro_query(f"MATCH (n:Entity) WHERE {process_cached('n')} RETURN n.id").result_set]
    if not memo:
        return {}
    under: dict[str, set[str]] = defaultdict(set)  # function -> the memoized functions above it
    frontier: dict[str, set[str]] = {m: {m} for m in memo}
    for _ in range(_MEMO_DEPTH):
        nxt: dict[str, set[str]] = defaultdict(set)
        for f, c, cached in _rows(graph, "UNWIND $ids AS id MATCH (f:Entity {id: id})-[:CALLS]->(c:Entity) "
                                         f"RETURN f.id, c.id, {process_cached('c')}", sorted(frontier)):
            if cached:
                continue
            new = frontier[f] - under[c]
            if new:
                under[c] |= new
                nxt[c] |= new
        if not nxt:
            break
        frontier = nxt
    marked = set(memo)
    out = {i: ({i} if i in marked else set()) | under.get(i, set()) for i in ids}
    return {i: a for i, a in out.items() if a}


def _memo_reach(graph, anchors: list[str]) -> dict[str, tuple[list, list[str]]]:
    """For each memoized function, the tests that can reach it, as (test_ids, _cases, _only) rows: the
    tests its coverage names, those calling it, and those running code that calls it, through any
    caller within _MEMO_DEPTH calls (a caller run only under another cache is credited to that
    one's first test too) -- and the memoized functions on the way no caller of which is known (an
    attribute's `cached_property`, a call by name): who reads them, coverage alone can't say."""
    def covering(ids: list[str]) -> list:
        return _rows(graph, f"UNWIND $ids AS id MATCH (t)-[c:{COVERS}]->(f:Entity {{id: id}}) "
                            "RETURN t.test_ids, t._cases, c._only", ids)
    out: dict[str, tuple[list, list[str]]] = {}
    for a in anchors:
        rows: list = []
        level, seen, memo_of, unknown = [a], {a}, {a: True}, []
        for depth in range(_MEMO_DEPTH + 1):
            rows += covering(level)
            if depth == _MEMO_DEPTH:
                break
            callers: dict[str, list] = defaultdict(list)
            for f, c, memo, test, tids in _rows(graph, "UNWIND $ids AS id MATCH (c:Entity)-[:CALLS]->(f:Entity {id: id}) "
                                                       f"RETURN f.id, c.id, {process_cached('c')}, c.is_test = true, c.test_ids",
                                                level):
                callers[f].append((c, bool(memo), bool(test), tids))
            up = []
            for f in level:
                if not callers[f] and memo_of.get(f):
                    unknown.append(f)
                for c, memo, test, tids in callers[f]:
                    if test:
                        rows.append((tids, None, None))  # a test calling it
                    elif c not in seen:
                        seen.add(c)
                        memo_of[c] = memo
                        up.append(c)  # the tests running a caller reach it, cached or not
            level = up
            if not level:
                break
        out[a] = (rows, unknown)
    return out


def _runs_once_under(graph, spans: dict[str, list[Span]], modules: dict[str, str], folder: str,
                     project: str | None) -> bool:
    """Whether code under `folder` (the repository's root: "") runs once per process, or is setup
    shared by a class's or module's tests: either's coverage names only the first test to run it."""
    inside = (lambda p: True) if not folder else (lambda p: p.startswith(folder + "/"))  # noqa: E731
    ids = [s.id for p, ss in spans.items() if inside(p) for s in ss] + [m for p, m in modules.items() if inside(p)]
    return any(_rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_dependent = true "
                            "OR n._order_scope IS NOT NULL RETURN n.id LIMIT 1", chunk) for chunk in _chunks(ids, 5000))


_DECLARATION_FILE = re.compile(r"\.d\.[mc]?ts$")
_DEPENDENCY_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def _only_dependencies_changed(old: str | None, new: str | None) -> bool:
    """Two versions of a package.json that differ only in the versions their dependency sections ask
    for, or the packages they list: what that installs is the lockfile's to say."""
    try:
        a, b = json.loads(old or ""), json.loads(new or "")
    except ValueError:
        return False
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    rest = lambda d: {k: v for k, v in d.items() if k not in _DEPENDENCY_SECTIONS}  # noqa: E731
    return rest(a) == rest(b)


_JS_SOURCE = re.compile(r"\.[cm]?[jt]sx?$")
# configuration whose values need no quotes: YAML, TOML, INI, and the dot-files tools read (.mocharc,
# .npmrc, .babelrc), which may be any of those
_UNQUOTED_CONFIG = re.compile(r"\.(?:ya?ml|toml|ini|cfg|conf)$|^\.[\w.-]+$")


def _file_inventory(source_root, repo: str | None, sides) -> list[str]:
    """Every file of the diff's new side: a checkout's (git's list, else its folders less
    node_modules), or the revision's when the new side is read from git. Empty: unknown."""
    if isinstance(source_root, str) and os.path.isdir(source_root):
        found = _repo_files(source_root, None)
        if found:
            return found
        out = []
        for dirpath, dirnames, filenames in os.walk(source_root):
            dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules")]
            rel = os.path.relpath(dirpath, source_root).replace(os.sep, "/")
            out += [f if rel == "." else f"{rel}/{f}" for f in filenames]
        return out
    if repo and sides is not None:
        return _repo_files(repo, sides.new)
    return []


def _dependency_users(graph, names: list[str], base: str, source_root, files: list[str] | None,
                      modules: dict[str, str], project: str | None, loaded) -> list[str] | None:
    """The files (under the lockfile's folder `base`) that use the packages `names`: import them
    (`IMPORTS`), or name them in quotes in their text -- `require()`, `import()`, a plugin a file passes
    to a tool, which are no `IMPORTS` edges. `files` is the repository's every file, so that a use
    outside the graph's code is seen too. None when one of them can't be followed so: used by no
    file; by one no test loads (`loaded`: a build script); by a runner's config, which every test of
    its folder runs under; or by a file that is not code the graph has (a JSON or YAML config, a
    `.vue` component, `package.json`'s scripts). A TypeScript declaration file (`.d.ts`) never runs:
    it needs no test. Documentation and lint/format configuration don't count."""
    if files is None:
        return None
    by_id = {m: p for p, m in modules.items() if in_project(m, project)}
    under = (lambda f: f.startswith(base + "/")) if base else (lambda f: True)  # noqa: E731
    users: dict[str, set[str]] = {n: set() for n in names}
    for name in names:
        users[name] |= {by_id[m] for (m,) in _rows(
            graph, "UNWIND $ids AS s MATCH (m)-[:IMPORTS]->(x) WHERE x.id = s OR "
                   "(s ENDS WITH '/' AND x.id STARTS WITH s) RETURN DISTINCT m.id",
            [f"extern://typescript/{name}", f"extern://typescript/{name}/"]) if m in by_id}
    alt = "|".join(re.escape(n) for n in names)
    quoted = re.compile(r"""["'`](""" + alt + r""")(?:/[^"'`\s]*)?["'`]""")
    word = re.compile(r"(?<![\w@.-])(" + alt + r")(?![\w-])")  # (after a `/` too: node_modules/jest/bin)
    for f in files:
        base_name = posixpath.basename(f)
        if (not under(f) or "node_modules/" in f or base_name in lockfiles.LOCKFILES or _is_doc(f)):
            continue
        text = _read(source_root, f)
        if text is None:  # can't be read: a use there can't be ruled out, unless it's no file (a submodule)
            if isinstance(source_root, str) and not os.path.isfile(os.path.join(source_root, f)):
                continue
            return None
        if _UNQUOTED_CONFIG.search(base_name) and word.search(text):  # YAML/TOML/rc: names go unquoted
            return None
        if base_name == "package.json":  # its dependency lists are the lockfile's; anything else is a use
            try:
                rest = {k: v for k, v in json.loads(text).items() if k not in _DEPENDENCY_SECTIONS}
            except (ValueError, AttributeError):
                return None
            if word.search(json.dumps(rest)):
                return None
            continue
        hits = {m.group(1) for m in quoted.finditer(text)}
        if not hits:
            continue
        if f not in modules or not _JS_SOURCE.search(f):  # a config, a component: not code the graph has
            return None
        for n in hits:
            users[n].add(f)
    out: set[str] = set()
    for name in names:
        found = {f for f in users[name] if under(f)}
        if not found:
            return None
        found = {f for f in found if not _DECLARATION_FILE.search(f)}  # types only: never runs
        if any(_RUNNER_CONFIG.search(posixpath.basename(f)) for f in found) or not all(loaded(f) for f in found):
            return None
        out |= found
    return sorted(out)


def _select_files(graph, sel: Selection, spans: dict[str, list[Span]], modules: dict[str, str], files: list[str],
                  listed: TestList | None, project: str | None, why: str, lockfile: str) -> None:
    """What these files run changed (the packages they use moved, see _select_workspace): their own
    tests, and every test that runs or loads their code, including what runs once per process or is
    shared setup."""
    inside = set(files)
    for tids in _marked(graph, project):
        sel.add([r for r in tids if r.split("::", 1)[0] in inside], why)
    sel.add(_tests_in_files(graph, spans, files, listed, project), why)
    # its test files that are tests as a whole (Jest, Vitest) though coverage hasn't marked them yet
    sel.add([p for p in files if looks_like_test_file(p) and (listed is None or not listed.covers(p))], why)
    if listed is not None:
        sel.add(sorted({rid for f, rids in listed.by_file.items() if f in inside for rid in rids}), why)
    ids = [s.id for p in files for s in spans.get(p, ())] + [modules[p] for p in files if p in modules]
    if _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_dependent = true RETURN n.id LIMIT 1", ids):
        # run once per process: its coverage names only the first test. Named as the code it locks
        # (`tests-for`'s run_all_code): a recording can't keep the coverage of the tests it doesn't select
        why_all = f"{lockfile} (its code runs once per process)"
        if why_all not in sel.run_all:
            sel.run_all.append(why_all)
    for _fid, scope in _rows(graph, "UNWIND $ids AS id MATCH (n:Entity {id: id}) WHERE n._order_scope IS NOT NULL "
                                    "RETURN n.id, n._order_scope", ids):
        prefixes = tuple(f + "::" for f in scope)
        sel.add([t for tids in _marked(graph, project) for t in tids if t.startswith(prefixes)]
                + _tests_in_files(graph, spans, scope, listed, project), why)
    for (tids,) in _rows(graph, f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(:Entity {{id: id}}) "
                                "RETURN DISTINCT t.test_ids", ids):
        sel.add(tids, why)


def _select_workspace(graph, sel: Selection, spans: dict[str, list[Span]], modules: dict[str, str], folder: str,
                      listed: TestList | None, project: str | None, why: str, lockfile: str) -> None:
    """A workspace's dependencies moved: its own tests, and every test that runs its code -- as for
    a change to all of that code, including what runs once per process or is shared setup."""
    inside = lambda p: p.startswith(folder + "/")  # noqa: E731
    for tids in _marked(graph, project):
        sel.add([r for r in tids if inside(r) or r.startswith(folder + "::")], why)
    files = sorted({p for p in spans if inside(p)} | {p for p in modules if inside(p)}
                   | ({f for f in listed.by_file if inside(f)} if listed is not None else set()))
    _select_files(graph, sel, spans, modules, files, listed, project, why, lockfile)


def fold_cases(sel: Selection) -> Selection:
    """A test selected whole and by some of its cases too: whole (its cases' reasons join its own)."""
    for rid in [r for r in sel.tests if _case_of(r) is not None and _PARAMS.sub("", r) in sel.tests]:
        whole = sel.tests[_PARAMS.sub("", rid)]
        whole.extend(w for w in sel.tests.pop(rid) if w not in whole)
    sel.measured_cases = {b: ids for b, ids in sel.measured_cases.items() if b not in sel.tests}
    return sel


def _settle_cases(sel: Selection, case_lists: dict[str, list[str]], listed: TestList | None) -> Selection:
    """The tests selected by some of their parameter cases (`select_tests`' `cases`): whole when
    selected whole too; with the runner's list, by the cases it lists -- those it no longer has
    left out (reported), those no recording measured added (a new case, one skipped then, an id that
    changes from run to run), and the test whole when the list names it without cases. What's left
    keeps its measured cases in `measured_cases`, for the selection plugin."""
    if not case_lists:
        return sel
    picked: dict[str, list[str]] = defaultdict(list)
    for rid in sel.tests:
        b = _PARAMS.sub("", rid)
        if rid != b and b in case_lists:
            picked[b].append(rid)
    for b, rids in picked.items():
        if b not in sel.tests and listed is not None and listed.covers(b.split("::", 1)[0]):
            have = listed.cases.get(b)
            if not have:  # listed without cases (or not at all): the test, which the list decides on
                sel.tests[b] = []
            else:
                for rid in rids:
                    if rid not in have:
                        sel.not_listed.append(rid)
                        del sel.tests[rid]
                recorded = {f"{b}[{c}]" for c in case_lists[b]}
                sel.add(sorted(have - recorded), "a case no recording measured (new, or skipped then)")
        if b not in sel.tests:
            sel.measured_cases[b] = [f"{b}[{c}]" for c in case_lists[b]]
    return fold_cases(sel)


def _drop_gone(sel: Selection, gone: set[str]) -> Selection:
    """Test files deleted in the change: no path of the selection may name them (by test id, or by
    the file's path when the file was known only by its name)."""
    for rid in [r for r in sel.tests if r in gone or r.split("::", 1)[0] in gone]:
        del sel.tests[rid]
    return sel


# a test runner's or a build tool's configuration file: loaded for every test of its folder
_RUNNER_CONFIG = re.compile(r"\.config\.[cm]?[jt]sx?$")
# Python files run where a recording's coverage doesn't see them: before it starts (a site hook), by
# the runner as it starts (a conftest, though its import is measured), or by the build and the tools
# that set the tests up -- never "no test runs it" (#1240)
_LOADED_UNMEASURED = {"conftest.py", "sitecustomize.py", "usercustomize.py", "setup.py", "noxfile.py"}
# Python scripts a tool runs to build, package or test the code around them: a change to one of their
# functions is a change to that build
_BUILD_SCRIPTS = _LOADED_UNMEASURED | {"hatch_build.py", "build.py", "fabfile.py", "tasks.py", "dodo.py", "pavement.py"}


def _may_be_untested(path: str) -> bool:
    """Not a file run where coverage doesn't see it (`_LOADED_UNMEASURED`), nor a dependency
    manifest or a runner's config: such a file is never "code no test runs"."""
    base = posixpath.basename(path)
    return base not in _LOADED_UNMEASURED and not _DEPENDENCY_NAME.search(base) and not _RUNNER_CONFIG.search(base)


_PATH_CHAR = re.compile(r"[\w.\-/]")
# String literals and comments, by a language's syntax (`_string_literals`): C-like languages, whose
# single quotes are characters and lifetimes, JavaScript-like ones, and those commented with `#`
_DQ, _SQ, _BQ = r'"(?:\\.|[^"\\\n])*"', r"'(?:\\.|[^'\\\n])*'", r"`(?:\\.|[^`\\])*`"
_TRIPLE = r'"""(?:\\.|[^\\])*?"""' + "|" + r"'''(?:\\.|[^\\])*?'''"  # a Python docstring, whole
_CHAR = r"'(?:\\.|[^'\\\n])'"  # a C-like character ('"'), not a string; a Rust lifetime ('a) isn't closed
# a JavaScript regex ("/"/), where an expression starts -- not a division
_REGEX = r"(?<=[(,=:\[!&|?{};])[ \t]*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/"  # (no overlap: linear)
_C_COMMENTS, _HASH_COMMENT = r"//[^\n]*|/\*.*?\*/", r"#[^\n]*"
# raw strings, read whole before a quoted one: C#'s `"""..."""` and `@"..."`, Rust's `r#"..."#`
_RAW = r'"""[^"]*(?:"{1,2}[^"]+)*"""|@"(?:""|[^"])*"|\br(?P<h>#*)".*?"(?P=h)'  # (no overlap: linear)

_TOKENS = {
    "c": re.compile("|".join((_C_COMMENTS, _RAW, _CHAR, _DQ, _BQ)), re.S),
    "js": re.compile("|".join((_C_COMMENTS, _REGEX, _DQ, _SQ, _BQ)), re.S),
    "hash": re.compile("|".join((_TRIPLE, _DQ, _SQ, _BQ, _HASH_COMMENT)), re.S),
    "other": re.compile("|".join((_DQ, _SQ, _BQ)), re.S),
}
_MACRO_DEF = re.compile(r"\bmacro_rules!\s*([A-Za-z_]\w*)|^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)", re.M)
# a declaration's name: the word before its `=`, `:`, `;`, `{` or `<` (Rust's `const LIMIT: usize`, C#'s
# `const int LIMIT = 3`, `struct Slot<T>`), or a macro's
_DECLARES = re.compile(
    r"\btype\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"  # (Go's `type Slot struct {`)
    r"|\b(?:const|static|enum|struct|union|type|typedef)\s+(?:mut\s+)?(?:[\w<>\[\],.?*&]+\s+)*?[*&]*([A-Za-z_]\w*)\s*(?=[=:;{<\[]|$)"
    r"|\b(?:define|macro_rules!)\s*([A-Za-z_]\w*)"
    r"|\b(?:struct|union)\s+([A-Za-z_]\w*)\s*\(")  # (a tuple struct: `struct Slot(pub u32);`)
_GO_VALUE = re.compile(r"\b(?:var|const)\s+([A-Za-z_]\w*)\b(?:\s+([A-Za-z_]\w*)(?=\s*=))?(?=\s*=|\s+[\w*\[]|\s*$)")
_REEXPORT = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+use|export)\b")
_RENAMES = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:use|export|import|from)\b")  # a line that may rename
_NOT_NAMES = frozenset("use pub crate self super as mod export from default type".split())


def _declared_names(line: str) -> set[str]:
    """The names a source line declares for other files: a constant, a type, a macro, and the names
    a re-export passes on (`pub use a::{B, C as D}`: B, C, D -- not the modules on the way)."""
    out = {next(g for g in m if g) for m in _DECLARES.findall(line)}
    # Go's `var Limit = 3`, `var x int = 3`, `const Limit int = 3` (and C#'s `const int LIMIT = 3`: both words)
    out |= {w for m in _GO_VALUE.findall(line) for w in m if w} - _KEYWORDS
    if _REEXPORT.match(line):
        out |= {m.group(1) for m in re.finditer(r"([A-Za-z_]\w*)(?!\w|\s*::)", line)} - _NOT_NAMES
    return out


_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_ALIAS_OPEN = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?type\s+[A-Za-z_]\w*\b[^;]*=\s*$")  # `type W =` / `  X;`
_VALUE_DECL = re.compile(  # a value another derives from (its name, as _DECLARES reads it)
    r"\b(?:const|static)\s+(?:mut\s+)?(?:[\w<>\[\],.?*&]+\s+)*?[*&]*([A-Za-z_]\w*)\s*(?=[=:;\[])|\bdefine\s+([A-Za-z_]\w*)")
# words no declaration is named: a language's keywords and placeholders
_KEYWORDS = frozenset("_ fn dyn impl mut ref Self self super crate where as true false None Some Ok Err "
                      "new let var int char bool void auto unsigned signed long short float double usize isize "
                      "u8 u16 u32 u64 u128 i8 i16 i32 i64 i128 f32 f64 str String sizeof struct enum".split())
_AS = re.compile(r"([\w$]+)\s+as\s+([A-Za-z_]\w*)")


_LANGUAGES = {**dict.fromkeys((".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".cu", ".cuh"), "c"),
              **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"), "js")}


def _language_of(path: str) -> str:
    """A file's language, for which files share names: C and C++ (headers), JavaScript and TypeScript."""
    ext = posixpath.splitext(path)[1].lower()
    return _LANGUAGES.get(ext, ext)


def _statements(text: str, most: int = 40):
    """A source's lines, with a declaration or an import/export that spans several joined (`_spans`)."""
    for _lo, _hi, joined in _spans(text, most):
        yield joined


def _spans(text: str, most: int = 40):
    """(first line, last line, text) of a source's lines (1-based), with a declaration or an
    import/export that spans several (`pub use a::{` ... `};`, `const W: usize =` / `    X * 2;`)
    joined into one: up to its `;`, or its brackets' close."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not (_RENAMES.match(line) or _VALUE_DECL.search(line) or _ALIAS_OPEN.match(line)):
            yield i, i, line
            continue
        first = i
        joined, n = line, 0
        while i < len(lines) and n < most:
            depth = sum(joined.count(c) for c in "({[") - sum(joined.count(c) for c in ")}]")
            if ";" in joined and depth <= 0 or depth == 0 and joined.rstrip().endswith((")", "}", "]")) \
                    or depth == 0 and not joined.rstrip().endswith(("=", ",", "{", "(", "[", "::", "+", "-", "*", "|", "&")):
                break
            joined += " " + lines[i].strip()
            i += 1
            n += 1
        yield first, i, joined


def _derivations(texts: Iterable[str]) -> dict[str, set[str]]:
    """{a name: the names lines declare from it}: `X as Y` on an import or export line (Y, from X),
    `const Y: T = X * 2` (Y, from X) -- what changing X may change, by another name."""
    out: dict[str, set[str]] = defaultdict(set)
    for text in texts:
        for line in _statements(text):
            if " as " in line and _RENAMES.match(line):
                for a, b in _AS.findall(line):
                    out[a].add(b)
            if m := _VALUE_DECL.search(line):
                name = m.group(1) or m.group(2)
                eq = line.find("=", m.end()) if m.group(1) else m.end()  # (its value: not its type)
                for w in (set(_IDENT.findall(line, eq + 1)) - _KEYWORDS) if eq >= 0 else ():
                    if w != name:
                        out[w].add(name)
    return out


_TYPE_HEAD = re.compile(r"\b(?:enum|struct|union)\s+([A-Za-z_]\w*)|\btype\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b")
_VALUE_BLOCK = re.compile(r"^\s*(?:var|const)\s*\(\s*$")  # Go's `var (` ... `)`: each line declares one
_ATTRIBUTE = re.compile(r"^\s*(?:#!?\[|@[A-Za-z]|\[[A-Za-z])")  # Rust's `#[repr(C)]`, Java's `@Ann`, C#'s `[Flags]`


def _enclosing_types(text: str | None, ranges: Iterable[tuple[int, int]], most: int = 400) -> set[str]:
    """The enums and structs whose braces hold a line of `ranges` (1-based), by the text alone."""
    lines = (text or "").splitlines()
    out: set[str] = set()
    for lo, hi in ranges:
        for n in range(max(lo, 1), min(hi, len(lines)) + 1):
            depth = 0
            for k in range(n - 1, max(n - 1 - most, -1), -1):
                line = lines[k] if k != n - 1 else ""  # (a tuple struct's fields: in parentheses)
                depth += line.count("}") + line.count(")") - line.count("{") - line.count("(")
                if depth < 0:  # the block this line is in opens here: its header may start lines above
                    head = line
                    for j in range(k - 1, max(k - 6, -1), -1):  # (`pub struct Slot<T>` / `where ...` / `{`)
                        if _TYPE_HEAD.search(head) or lines[j].rstrip().endswith((";", "}", "{")):
                            break
                        head = lines[j] + " " + head
                    if m := _TYPE_HEAD.search(head):
                        out.add(m.group(1) or m.group(2))
                        break
                    if _VALUE_BLOCK.match(line):
                        if w := re.match(r"\s*([A-Za-z_]\w*)", lines[n - 1]):
                            out.add(w.group(1))
                        break
                    if re.search(r"\bfn\b|\)\s*(?:->[^{]*)?\{?\s*$", head):  # a function's body: no type's field
                        break
                    depth = 0  # a block inside the type (a variant's fields): go on out
    return out


# -- declarations: what a change outside any function reaches, in a language that runs nothing there --
#
# In some languages the code outside every function runs nothing as a file loads: a type, a field,
# an enum's variant, a constant, an import, an impl block's header only change the code that names
# what they declare (and an impl's own functions). A change there selects the tests that run that
# code -- not every test running any function of the file, nor (when no test ran the file) every
# test. Only what can't be named this way keeps the file's rules: an item a macro writes, code a
# linker or loader runs by symbol (`#[no_mangle]`, `#[used]`, a constructor attribute), a module
# declaration of an existing module, an inner attribute. Each such language says how in
# `_DECLARATIVE`; the rest of the reading is shared (`_declaration_effect`).


@dataclass(frozen=True)
class _DeclarativeLanguage:
    """How a language's code outside its functions reads (`_declaration_effect`)."""
    # lines that make a file's declarations unreadable by name: code run by symbol or by a loader
    by_symbol: re.Pattern[str]
    # a statement or a block header that is a macro's item: what it writes, no name says
    item_macro: re.Pattern[str]
    # the file whose module declaration brings `path` into its crate or package (None: a root)
    parent: object  # Callable[[str], list[str]]
    # a module declaration's statement, and the module it names
    module_decl: re.Pattern[str]
    # whether a file's (path, text) code may mean by a name what another file (path, text) declares
    sees: object  # Callable[[str, str, str, str, str], bool]
    # the modules a file's text declares: name -> how (None: only under a condition, or by another path)
    declared_modules: object  # Callable[[str], dict[str, str | None]]

    # the files a module declared in a file may be: (the declaring file, the module's name) -> paths
    module_files: object = None  # Callable[[str, str], tuple[str, ...]]
    # whether an imported name may be a trait's, whose methods code calls without naming it (Rust's
    # are UpperCamelCase, as its compiler's lint holds them: `iter`, `mem` are a module's)
    may_be_trait: object = lambda name: True  # Callable[[str], bool]

    def modules_of(self, path: str, text: str | None) -> list[str]:
        """The files of the modules `path` declares unconditionally."""
        return [f for name, how in self.declared_modules(text or "").items() if how is not None
                for f in self.module_files(path, name)]


def _rust_parents(path: str) -> list[str]:
    """The files that may declare `path`'s module (`mod x;`): `a/b.rs` or `a/b/mod.rs` for `a/b/x.rs`
    (and `a/b/x/mod.rs`), the crate root (`src/lib.rs`, `src/main.rs`) for a file beside it. None for a
    crate root itself, nor for a file Cargo builds as a target of its own (`src/bin/`, `tests/`,
    `benches/`, `examples/`, `build.rs`)."""
    folder, base = posixpath.split(path)
    if base in ("lib.rs", "main.rs", "build.rs") or re.search(r"(^|/)(bin|tests|benches|examples)(/|$)", folder):
        return []
    if base == "mod.rs":
        folder, base = posixpath.split(folder)
        if not base:
            return []
    up, name = posixpath.split(folder)
    out = [posixpath.join(up, name + ".rs")] if name else []
    return out + [posixpath.join(folder, f) for f in ("mod.rs", "lib.rs", "main.rs")]


def _rust_module_dir(path: str) -> str:
    """The folder a Rust file's child modules live in: `a/b` for `a/b.rs` and for `a/b/mod.rs`."""
    folder, base = posixpath.split(path)
    return folder if base in ("mod.rs", "lib.rs", "main.rs") else posixpath.splitext(path)[0]


def _rust_sees(f: str, text: str, name: str, home: str, home_text: str = "") -> bool:
    """Whether Rust code in `f` may mean by `name` the item `home` declares: in `home` itself or a
    module under it (which may reach it by `super::`), or anywhere that imports the name (`use`
    binding it, a glob, a re-export) or spells a path through its module (`rounds::Run`, an inline
    module's of `home`: `si_type::T_DURATION`) -- unless it declares an item
    of that name itself (another `Run`)."""
    if f == home or f.startswith(_rust_module_dir(home) + "/"):
        return True
    stems = {posixpath.basename(_rust_module_dir(home)), *re.findall(r"\bmod\s+([A-Za-z_]\w*)\s*\{", home_text)}
    # the modules from `home`'s up: a glob of one may bring the name (re-exported on the way)
    chain = set(_rust_module_dir(home).split("/"))
    bindings = _scoped_bindings(text, f)
    # ...and a name the file gives one of those modules (`use crate::pool as p;`: `p::Workers`)
    stems |= {bound for (_scope, bound), target in bindings.items()
              if bound != "*" and target.rsplit("::", 1)[-1] in stems | chain}
    if re.search(r"\b(?:" + "|".join(map(re.escape, sorted(stems))) + r")\s*::\s*" + re.escape(name) + r"\b", text):
        return True  # (a path through its module: no item of the file's own hides it)
    ctx = _decl_context(text, f)
    own = re.compile(r"\b(?:struct|enum|union|trait|type|const|static|fn|mod|macro_rules!)\s*" + re.escape(name) + r"\b")
    if any(own.search(line) and not any(b.head < k <= b.close or (b.head == k and b.kind != "other" and b.name != name)
                                         for b in ctx.blocks)
           for k, line in enumerate(ctx.code, 1)):
        return False  # (its own item of that name at the top of the file -- in its code, not a comment or
        # a string -- which hides any a glob brings; one in a block hides it only there)
    for (scope, bound), target in bindings.items():
        if bound == name or (bound != "*" and target.rsplit("::", 1)[-1] == name):  # (`{Workers as W}`)
            return True
        if bound == "*":
            for glob in target.split(","):
                last = glob.removesuffix("::*").rsplit("::", 1)[-1]
                # (`use super::*` in an inline `mod tests`: the file's own names, checked above; a
                # type's -- `use kinds::Kind::*`, its variants -- may be one `home` declares)
                if last in chain or (last in ("super", "self", "crate") and not scope) or last[:1].isupper():
                    return True
    return False


def _rust_modules(text: str) -> dict[str, str | None]:
    """The modules a Rust file declares (`mod x;`): name -> its attributes, or None for one built only
    under a condition (`#[cfg]`, a `#[cfg(\\n ..\\n)]` over lines too) or from another path (`#[path]`)."""
    flat = _blank_literals(text, "lib.rs")
    ends: dict[int, int] = {}  # an attribute's end -> its start
    for m in re.finditer(r"#!?\[", flat):
        depth, i = 0, m.end() - 1
        while i < len(flat):
            depth += (flat[i] == "[") - (flat[i] == "]")
            if depth == 0:
                break
            i += 1
        ends[i + 1] = m.start()
    out: dict[str, str | None] = {}
    for m in re.finditer(r"(?:^|(?<=\]))[ \t]*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;", flat, re.M):
        start, attrs = m.start(), []
        while (begin := ends.get(len(flat[:start].rstrip()))) is not None:
            attrs.append(text[begin:len(flat[:start].rstrip())])
            start = begin
        joined = "\n".join(reversed(attrs))
        out[m.group(1)] = None if re.search(r"#\[\s*(?:cfg|cfg_attr|path)\b", joined) else joined
    return out


_DECLARATIVE: dict[str, _DeclarativeLanguage] = {
    ".rs": _DeclarativeLanguage(
        by_symbol=re.compile(r"#!\[|#\[\s*(?:cfg_attr\s*\([^\]]*?[(,]\s*)?(?:unsafe\s*\(\s*)?(?:ctor|dtor|used|link_section|"
                             r"no_mangle|export_name|linkme|distributed_slice|global_allocator|panic_handler|"
                             r"alloc_error_handler)\b"),
        item_macro=re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?!macro_rules\b)[A-Za-z_][\w:]*\s*!\s*(?:[A-Za-z_]\w*\s*)?[(\[{]"),
        parent=_rust_parents,
        module_decl=re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;"),
        sees=lambda f, text, name, home, home_text: _rust_sees(f, text, name, home, home_text),
        declared_modules=lambda text: _rust_modules(text),
        module_files=lambda path, name: (posixpath.join(_rust_module_dir(path), name + ".rs"),
                                         posixpath.join(_rust_module_dir(path), name, "mod.rs")),
        may_be_trait=lambda name: name[:1].isupper(),
    ),
}


def _declarative(path: str) -> _DeclarativeLanguage | None:
    return _DECLARATIVE.get(posixpath.splitext(path)[1].lower())


@dataclass(frozen=True)
class _Block:
    """A `{ ... }` block of a C-like source, by its text: its kind (impl, struct, enum, union, trait,
    mod, fn, macro_rules, macro, extern, other), its name, the lines of its header and braces (1-based)."""
    kind: str
    name: str
    head: int
    open: int
    close: int
    header: str


_BLOCK_KINDS = (
    ("macro_rules", re.compile(r"\bmacro_rules!\s*([A-Za-z_]\w*)")),
    ("fn", re.compile(r"\bfn\s+([A-Za-z_]\w*)")),  # (before impl: `work: impl Fn()` in a signature)
    ("impl", re.compile(r"^\s*(?:unsafe\s+)?impl\b")),
    ("trait", re.compile(r"\btrait\s+([A-Za-z_]\w*)")),
    ("enum", re.compile(r"\benum\s+([A-Za-z_]\w*)")),
    ("struct", re.compile(r"\bstruct\s+([A-Za-z_]\w*)")),
    ("union", re.compile(r"\bunion\s+([A-Za-z_]\w*)")),
    ("mod", re.compile(r"\bmod\s+([A-Za-z_]\w*)\s*$")),
    ("extern", re.compile(r"\bextern\b(?:\s*\"[^\"]*\")?\s*$")),
)
_IMPL_TYPES = re.compile(
    r"\bimpl\b\s*(?:<(?:[^<>]|<[^<>]*>)*>)?\s*(?:!?\s*(?P<trait>[A-Za-z_][\w:]*)(?:<(?:[^<>]|<[^<>]*>)*>)?\s+for\s+)?"
    r"[&\s]*(?:dyn\s+|mut\s+)?(?P<ty>[A-Za-z_][\w:]*)")


def _blank_literals(text: str, path: str) -> str:
    """`text` with its comments and literals blanked (their newlines kept), so braces and words in
    them don't count."""
    family = _TOKEN_FAMILY.get(posixpath.splitext(path)[1].lower(), "other")
    return _TOKENS[family].sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _block_kind(header: str) -> tuple[str, str]:
    """A block's kind and name, by its header (`_Block`)."""
    bare = re.sub(r"#!?\[[^\]]*\]", " ", header).replace("->", " ")  # (its attributes: `#[derive(..)] pub enum X`)
    for kind, pat in _BLOCK_KINDS:
        if m := pat.search(bare):
            if kind == "impl":
                m = _IMPL_TYPES.search(bare)
                return kind, (m.group("ty").rsplit("::", 1)[-1] if m else "")
            return kind, (m.group(1) if m.groups() else "")
    if re.match(r"^\s*(?:pub(?:\([^)]*\))?\s+)?[A-Za-z_][\w:]*\s*!\s*(?:[A-Za-z_]\w*\s*)?$", bare):
        return "macro", ""
    return "other", ""


def _blocks(text: str | None, path: str) -> list[_Block]:
    """Every brace block of a C-like source (`_Block`), outermost first. In a type's body a comma
    ends a member, so a variant's braces (`Split { at: usize }`) head with the variant alone."""
    if not text:
        return []
    code = _blank_literals(text, path)
    starts = [0] + [i + 1 for i, ch in enumerate(code) if ch == "\n"]
    line = lambda i: bisect.bisect_right(starts, i)  # noqa: E731  (1-based)
    out: list[_Block] = []
    stack: list[tuple[int, int, str, str, str]] = []
    stmt = 0
    depth = 0  # parentheses and brackets: a comma inside them ends nothing
    for i, ch in enumerate(code):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(depth - 1, 0)
        elif ch == "{":
            header = code[stmt:i]
            lead = len(header) - len(header.lstrip())
            header = " ".join(header.split())
            kind, name = _block_kind(header)
            stack.append((i, stmt + lead, header, kind, name))
            stmt = i + 1
        elif ch == "}":
            if stack:
                o, h, header, kind, name = stack.pop()
                out.append(_Block(kind, name, line(h), line(o), line(i), header))
            stmt = i + 1
        elif ch == ";" or (ch == "," and depth == 0 and stack and stack[-1][3] in ("enum", "struct", "union")):
            stmt = i + 1
    return sorted(out, key=lambda b: (b.head, -b.close))


@dataclass
class _DeclEffect:
    """What a change to declarations reaches (`_declaration_effect`)."""
    names: set[str] = field(default_factory=set)    # declared names: the code naming one is reached
    bodies: list[tuple[int, int]] = field(default_factory=list)  # blocks whose functions changed with it
    modules: set[str] = field(default_factory=set)  # modules a changed module declaration names
    imports: bool = False                           # an import changed: what its names bind may differ
    traits: set[str] = field(default_factory=set)   # traits a changed impl is of (only the project's count)
    unresolved: str | None = None                   # why no name stands for the change


@dataclass(frozen=True)
class _DeclContext:
    """A source read once for `_declaration_effect`: its text with comments and literals blanked, its
    lines, its lines with only the comments blanked (a literal is code), its blocks, its statements
    (`_spans`) and where each starts, and the lines each attribute spans (`#[error("...")]`, by
    its last line: the item below is the one it is of)."""
    flat: str
    code: list[str]
    raw: list[str]
    blocks: list[_Block]
    stmts: list[tuple[int, int, str]]
    stmt_starts: list[int]
    attributes: dict[int, int]


@lru_cache(maxsize=4096)
def _decl_context(text: str, path: str) -> _DeclContext:
    flat = _blank_literals(text, path)
    stmts = list(_spans(flat))
    starts = [0] + [i + 1 for i, ch in enumerate(flat) if ch == "\n"]
    attributes: dict[int, int] = {}
    for m in re.finditer(r"#!?\[", flat):
        depth, i = 0, m.end() - 1
        while i < len(flat):
            depth += (flat[i] == "[") - (flat[i] == "]")
            if depth == 0:
                break
            i += 1
        first, last = bisect.bisect_right(starts, m.start()), bisect.bisect_right(starts, i)
        for k in range(first, last + 1):
            attributes[k] = last
    family = _TOKEN_FAMILY.get(posixpath.splitext(path)[1].lower(), "other")
    raw = _TOKENS[family].sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)) if m.group(0).startswith(("//", "/*", "#"))
                              else m.group(0), text)  # (comments blanked, their lines kept: line k is line k)
    return _DeclContext(flat, flat.splitlines(), raw.splitlines(), _blocks(text, path),
                        stmts, [lo for lo, _hi, _j in stmts], attributes)


def _glob_reexports(text: str | None, path: str) -> set[tuple[tuple[str, ...], str]]:
    """A Rust file's glob re-exports (`pub use a::*;`, `pub use a::{b::*, C};`), comments blanked:
    each with the inline modules holding it (`mod a { pub use x::*; }` passes on through `a`)."""
    if text is None:
        return set()
    ctx = _decl_context(text, path)
    out: set[tuple[tuple[str, ...], str]] = set()
    # (an attribute before it on its line, `#[allow(unused)] pub use a::*;`: blanked, so it reads as a use)
    code = [re.sub(r"^\s*(?:#!?\[[^\]\n]*\]\s*)+", lambda m: " " * len(m.group(0)), line) for line in ctx.code]
    for lo, _hi, stmt in _spans("\n".join(code)):
        if _REEXPORT.match(stmt) and re.search(r"\*\s*[,};]", stmt):
            mods = tuple(b.name for b in ctx.blocks if b.kind == "mod" and b.head < lo <= b.close)
            out.add((mods, re.sub(r"\s+", "", stmt)))
    return out


def _use_bindings(stmt: str) -> dict[str, str]:
    """What a Rust `use` statement binds: each name to its path (`use a::{b, c as d}` -> b: a::b,
    d: a::c; a glob to `*` -> the paths it brings, joined)."""
    body = re.sub(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+", "", stmt).strip().rstrip(";")
    body = re.sub(r"\s*(::|[{},])\s*", r"\1", " ".join(body.split()))
    out: dict[str, str] = {}

    def walk(tree: str, prefix: str) -> None:
        depth, start, parts = 0, 0, []
        for i, ch in enumerate(tree):
            depth += (ch == "{") - (ch == "}")
            if ch == "," and depth == 0:
                parts.append(tree[start:i])
                start = i + 1
        parts.append(tree[start:])
        for part in filter(None, parts):
            if "{" in part:
                head, _, rest = part.partition("{")
                walk(rest[:rest.rfind("}")], prefix + head)
            elif part.endswith("*"):
                out["*"] = ",".join(sorted(filter(None, out.get("*", "").split(",") + [prefix + part])))
            else:
                path, _, alias = part.partition(" as ")
                path = prefix + path.strip()
                if path.endswith("::self"):
                    path = path[:-6]
                name = alias.strip() or path.rsplit("::", 1)[-1]
                if name == "_":  # (a trait brought in for its methods: like a glob, no name says who calls them)
                    out["*"] = ",".join(sorted(filter(None, out.get("*", "").split(",") + [path])))
                elif name:
                    out[name] = path
    walk(body, "")
    return out


@lru_cache(maxsize=4096)
def _scoped_bindings(text: str | None, path: str) -> dict[tuple[str, str], str]:
    """Every name a Rust file's `use` statements bind, by the block they are in (its header: `mod
    tests`, a function's; "" for the file's top) -- what the name means in that block's code."""
    if not text:
        return {}
    ctx = _decl_context(text, path)
    blocks = [b for b in ctx.blocks if b.kind in ("mod", "fn")]
    out: dict[tuple[str, str], str] = {}
    for lo, _hi, joined in ctx.stmts:
        if not re.match(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\b", joined):
            continue
        holder = [b for b in blocks if b.open <= lo <= b.close]
        scope = holder[-1].header if holder else ""
        for name, target in _use_bindings(joined).items():
            key = (scope, name)
            out[key] = ",".join(sorted({*out[key].split(","), target})) if key in out else target
    return out


def _names_unqualified(lines: list[str], name: str) -> bool:
    """Whether `lines` name `name` as a path does -- not as a member (`.take()`, `x.iter`), which an
    import doesn't bind."""
    word = re.compile(r"(?<![\w$.])" + re.escape(name) + r"(?![\w$])")
    return any(word.search(line) for line in lines)


def _item_text(code: list[str], inside: list[_Block], start: int, line: int,
               attributes: dict[int, int] | None = None) -> str:
    """The text of the outermost item holding `line` up to it -- from its first attribute (the lines
    of `#[...]` right above it, one over lines whole: `attributes`, a line -> its attribute's last)
    -- where an attribute saying it runs by symbol would be: an item's own (`#[no_mangle] static`),
    or its container's."""
    head = min([b.head for b in inside] + [start])
    starts: dict[int, int] = {}
    for k, last in (attributes or {}).items():
        starts[last] = min(starts.get(last, k), k)
    while head > 1 and (head - 1 in starts or _ATTRIBUTE.match(code[head - 2]) or code[head - 2].strip().startswith("#")):
        head = starts.get(head - 1, head - 1)
    return "\n".join(code[head - 1:line])


def _first_word(line: str) -> str | None:
    m = re.match(r"\s*(?:pub(?:\([^)]*\))?\s+)?(?:r#)?([A-Za-z_]\w*)", line)
    return m.group(1) if m else None


def _declaration_effect(text: str | None, lines: Iterable[int], path: str,
                        lang: _DeclarativeLanguage, members: bool = True) -> _DeclEffect:
    """What changing `lines` (1-based, outside every function) of a declarative language's source
    reaches: the names they declare (a type, its changed variant or field, a constant, a macro, a
    trait and its item), the names a changed import binds in this file, the impl blocks whose
    functions change with their header, the modules a changed `mod x;` names. `unresolved` says
    why it can't be read by name: then the file's own rules apply. (Code run by symbol, anywhere in
    the file -- `lang.by_symbol` -- is the caller's to check.) `members`: a changed member's own name
    too (a variant, a field, a trait's item), not only its type's -- for the lines a change touched,
    not for those that only name what it changed."""
    eff = _DeclEffect()
    lines = sorted(set(lines))
    if not text or not lines:
        return eff
    ctx = _decl_context(text, path)
    code, blocks = ctx.code, ctx.blocks

    def statement_start(n: int) -> int:
        k = bisect.bisect_right(ctx.stmt_starts, n) - 1
        return ctx.stmts[k][0] if k >= 0 and ctx.stmts[k][0] <= n <= ctx.stmts[k][1] else n

    def statement(n: int) -> str:
        k = bisect.bisect_right(ctx.stmt_starts, n) - 1
        if k >= 0 and ctx.stmts[k][0] <= n <= ctx.stmts[k][1]:
            return ctx.stmts[k][2]
        return code[n - 1] if n <= len(code) else ""

    def member(n: int, b: _Block) -> str:
        """The member of block `b` line n is in, whole: a trait's, an impl's or an extern block's
        signature spans lines (`fn f(\\n    a: A,\\n) -> R;`), up to a `;` or a body's `{`."""
        if b.kind not in ("trait", "impl", "extern"):
            return code[n - 1] if n <= len(code) else ""
        ends = (";", "{", "}")
        lo = n
        while lo - 1 > b.open and n - lo < 40 and not code[lo - 2].rstrip().endswith(ends):
            lo -= 1
        hi = n
        while hi < b.close - 1 and hi - n < 40 and not code[hi - 1].rstrip().endswith(ends):
            hi += 1
        return " ".join(code[k - 1] for k in range(lo, hi + 1))

    def item_line(n: int) -> int:
        """The line an attribute (`#[error("..")]`) or a run of them belongs to: the item below."""
        k = n
        while k <= len(code) and (k in ctx.attributes or not ctx.raw[k - 1].strip()) and k - n < 40:
            k = ctx.attributes.get(k, k) + 1
        return k

    def read_statement(n: int, joined: str) -> str | None:
        """A statement of the file (or of a module or function block holding it) into `eff`; the
        reason it can't be read by name, else None."""
        if lang.item_macro.match(joined):
            return f"line {n} is an item a macro writes"
        if m := lang.module_decl.match(joined):
            eff.modules.add(m.group(1))
            return None
        if re.match(r"^\s*extern\s+crate\b", joined):
            return f"line {n} links a crate"
        if re.match(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\b", joined):
            eff.imports = True  # (what each name binds, before and after: the caller's, _use_bindings)
            if _REEXPORT.match(joined):
                eff.names |= set(_use_bindings(joined)) - {"*"}
            return None
        found = _declared_names(joined) | set(re.findall(r"\b(?:trait|fn)\s+([A-Za-z_]\w*)", joined))
        if not found:
            return f"line {n} declares nothing a name stands for"
        eff.names |= found
        return None

    for n in lines:
        if n > len(code):
            continue
        if n not in ctx.attributes and re.fullmatch(r"[\s{}]*", ctx.raw[n - 1]):
            continue  # (a brace or a blank: the lines holding the declaration say what changed; a
            # signature's `);` is of it)
        n_item = item_line(ctx.attributes[n] + 1) if n in ctx.attributes else n
        if n in ctx.attributes and n_item <= len(code) and re.match(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\b", code[n_item - 1]):
            eff.unresolved = f"line {n} is a condition on an import"  # (`#[cfg(unix)] use a::pick;`)
            return eff
        inside = [b for b in blocks if b.head <= n_item <= b.close and not (n_item == b.close and b.close != b.head)]
        if lang.by_symbol.search(_item_text(code, inside, statement_start(n_item), n_item, ctx.attributes)):
            eff.unresolved = f"line {n} is in an item run by symbol, or as the binary loads"
            return eff
        if any(b.kind == "macro" for b in inside):
            eff.unresolved = f"line {n} is in an item a macro writes"
            return eff
        if rules := [b for b in inside if b.kind == "macro_rules"]:  # a macro's body: the code using it
            eff.names.add(rules[0].name)
            continue
        named = [b for b in inside if b.kind != "other"]
        if named and named[-1].kind == "fn" and n_item > named[-1].open:
            # (the body of a function the graph holds no node for -- an impl's for a tuple, a nested
            # one: what ran it is its file's coverage)
            eff.unresolved = f"line {n} is in a function the graph doesn't hold"
            return eff
        if named and named[-1].kind in ("enum", "struct", "union") and \
                (variant := next((b for b in inside if b.kind == "other" and b.head > named[-1].head), None)):
            eff.names.add(named[-1].name)  # a variant's or a field's own braces: a member of the type
            if members and named[-1].kind == "enum" and (w := _first_word(code[variant.head - 1])):
                eff.names |= {w} | _variants(code, named[-1])  # (the layout, the numbering: every variant's)
            continue
        # an expression's or an import's braces (`LazyLock::new(|| {`, `use a::{b, c}`) belong to
        # the statement holding them: the outermost such block inside the nearest named one
        loose = [b for b in inside if b.kind == "other" and (not named or b.head > named[-1].head)]
        if loose:
            why = read_statement(n, statement(loose[0].head))
            if why:
                eff.unresolved = why
                return eff
            continue
        b = named[-1] if named else None
        if b is not None and n_item <= b.open:  # its header: the block itself changed
            if b.kind == "impl":
                eff.bodies.append((b.open, b.close))
                bare = re.sub(r"#!?\[[^\]]*\]", " ", b.header).replace("->", " ")
                if members and (m := _IMPL_TYPES.search(bare)):
                    # a value of its type reaches the impl only through code naming the type (which
                    # makes the value) -- but a blanket impl's (`impl<T: Bound> Trait for T`) is any
                    # type's: the code generic over its trait
                    ty = m.group("ty").rsplit("::", 1)[-1]
                    params = re.match(r"\s*(?:unsafe\s+)?impl\s*<([^>]*)>", bare)
                    if m.group("trait") and params and ty in re.findall(r"(?:^|,)\s*([A-Za-z_]\w*)", params.group(1)):
                        eff.traits.add(m.group("trait").rsplit("::", 1)[-1])
                    else:
                        eff.names.add(ty)
            elif b.kind in ("struct", "enum", "union", "trait", "macro_rules"):
                eff.names.add(b.name)
                if b.kind == "enum" and members:  # (a `#[repr]`, a derive: every variant's code)
                    eff.names |= _variants(code, b)
            elif b.kind in ("mod", "fn"):
                eff.bodies.append((b.head, b.close))
                if b.kind == "mod" and members:  # (`#[cfg(..)] mod types {`: what it declares comes and goes)
                    nested = [x for x in blocks if b.head < x.head and x.close <= b.close]
                    top = [x for x in nested if not any(y is not x and y.head < x.head and x.close <= y.close for y in nested)]
                    eff.names |= {x.name for x in top if x.kind not in ("other", "impl") and x.name}
                    for k in range(b.open + 1, min(b.close, len(code) + 1)):
                        if not any(x.head <= k <= x.close for x in top):
                            eff.names |= _declared_names(code[k - 1]) | set(re.findall(r"\b(?:trait|fn)\s+([A-Za-z_]\w*)", code[k - 1]))
            elif b.kind == "extern":
                eff.names |= {w for k in range(b.open, b.close + 1) if k <= len(code)
                              for w in re.findall(r"\bfn\s+([A-Za-z_]\w*)", code[k - 1])}
            continue
        if b is not None and b.kind not in ("mod", "fn"):  # a member of a type, a trait, an impl
            line = member(n_item, b)
            word = _first_word(line)
            if b.kind in ("enum", "struct", "union", "trait", "macro_rules"):
                eff.names.add(b.name)
                if not members:
                    pass
                elif b.kind == "enum" and word:
                    # (a discriminant, a variant added or removed: the ones after it number anew)
                    eff.names |= {word} | _variants(code, b)
                elif b.kind == "trait":
                    eff.names |= _declared_names(line) | set(re.findall(r"\bfn\s+([A-Za-z_]\w*)", line))
            elif b.kind == "impl":  # an associated constant or type: the impl's functions read it
                eff.bodies.append((b.open, b.close))
                if members:
                    eff.names |= _declared_names(line)
                    bare = re.sub(r"#!?\[[^\]]*\]", " ", b.header).replace("->", " ")
                    if m := _IMPL_TYPES.search(bare):  # (read through its type: `Workers::MAX`)
                        eff.names.add(m.group("ty").rsplit("::", 1)[-1])
            elif b.kind == "extern":
                found = set(re.findall(r"\bfn\s+([A-Za-z_]\w*)", line)) | _declared_names(line)
                if not found:
                    eff.unresolved = f"line {n} declares nothing a name stands for"
                    return eff
                eff.names |= found
            continue
        why = read_statement(n, statement(n_item))
        if why:
            eff.unresolved = why
            return eff
    eff.names -= _KEYWORDS - {"None", "Some", "Ok", "Err"}  # (an enum may name its variants so)
    return eff


def _variants(code: list[str], enum: _Block) -> set[str]:
    """The variants an enum block declares, by its text: the first word of each of its top-level,
    comma-separated parts (`A, B,` on one line, `enum E { A, B }` on one), less their attributes."""
    body = "\n".join(code[k - 1] for k in range(enum.head, min(enum.close, len(code)) + 1))
    body = body[body.find("{", body.find("enum")) + 1:body.rfind("}")] if "{" in body else ""
    out: set[str] = set()
    depth, part = 0, []
    for ch in body + ",":
        if ch in "([{":  # (not `<`: `1 << 0` is a discriminant's; a type's commas are in its brackets)
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth <= 0:
            piece = re.sub(r"#!?\[[^\]]*\]", " ", "".join(part))
            if m := re.match(r"\s*([A-Za-z_]\w*)", piece):
                out.add(m.group(1))
            part = []
        else:
            part.append(ch)
    return out


def _old_counterparts(old: str | None, new: str | None, lines: Iterable[int]) -> list[int]:
    """The old side's lines a change to new-side `lines` replaced or deleted (1-based)."""
    import difflib
    if not old or new is None:
        return []
    want = set(lines)
    a, b = old.splitlines(), new.splitlines()
    out: list[int] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        near = range(j1 + 1, j2 + 1) if j2 > j1 else range(max(j1, 1), j1 + 2)  # (a deletion: the lines beside it)
        if any(k in want for k in near):
            out += range(i1 + 1, i2 + 1)
    return out


def _block_function_lines(text: str | None, path: str) -> set[int]:
    """The lines inside a function block of a C-like source, by its text (the old side has no graph)."""
    return {k for b in _blocks(text, path) if b.kind == "fn" for k in range(b.head, b.close + 1)}


def _old_changed(old: str | None, new: str | None) -> list[tuple[int, int]]:
    """The old side's replaced or deleted lines (1-based, inclusive)."""
    import difflib
    if not old:
        return []
    a, b = old.splitlines(), (new or "").splitlines()
    return [(i1 + 1, i2) for tag, i1, i2, _j1, _j2 in
            difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if tag != "equal" and i2 > i1]


def _past_attributes(lines: list[str], lo: int, hi: int, most: int = 12) -> int:
    """`hi`, or past it to the declaration an attribute among lines lo..hi (1-based) is on."""
    if not any(_ATTRIBUTE.match(x) for x in lines[max(lo, 1) - 1:hi]):
        return hi
    k = hi
    while k < len(lines) and k - hi < most and (_ATTRIBUTE.match(lines[k - 1]) or not lines[k - 1].strip()):
        k += 1
    return k


def _declared_in(text: str | None, ranges: Iterable[tuple[int, int]]) -> set[str]:
    """What the statements holding a line of `ranges` (1-based) declare (`_declared_names`)."""
    lines = (text or "").splitlines()
    ranges = [(lo, _past_attributes(lines, lo, hi)) for lo, hi in ranges]
    return {n for lo, hi, joined in _spans(text or "") if any(lo <= b and hi >= a for a, b in ranges)
            for n in _declared_names(joined)} if ranges else set()


def _removed_declarations(old: str | None, new: str | None) -> set[str]:
    """What the statements holding the old side's changed (replaced or deleted) lines declared."""
    return _declared_in(old, _old_changed(old, new)) if old else set()


def _test_sources(graph, project: str | None) -> set[str]:
    """The files the graph's tests are written in (a Go test's runner id names its package)."""
    return {f for tid, f in graph.ro_query(
        "MATCH (t:Entity) WHERE t.is_test = true RETURN t.id, coalesce(t.file_path, t.path)").result_set
        if f and in_project(tid, project)}


def _macro_names(text: str | None) -> set[str]:
    """The macros a source defines by its text (`_MACRO_DEF`)."""
    return {a or b for a, b in _MACRO_DEF.findall(text or "")}


_TOKEN_FAMILY = {**dict.fromkeys((".rs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".cu", ".cuh", ".go", ".java",
                                  ".kt", ".kts", ".scala", ".cs", ".swift", ".groovy"), "c"),
                 **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".dart"), "js"),
                 **dict.fromkeys((".py", ".rb", ".sh", ".bash", ".pl", ".r", ".jl", ".tcl", ".php"), "hash")}


def _words(names: Iterable[str]) -> "re.Pattern[str]":
    """A pattern matching any of `names` as a whole word."""
    return re.compile(r"(?<![\w$])(?:" + "|".join(map(re.escape, sorted(names))) + r")(?![\w$])")


def _without_comments(text: str, path: str) -> str:
    """A source's text with its comments blanked: a word in one (`/// Written as a copy`) is not a use."""
    family = _TOKEN_FAMILY.get(posixpath.splitext(path)[1].lower(), "other")
    return _TOKENS[family].sub(lambda m: " " if m.group(0).startswith(("//", "/*", "#")) else m.group(0), text)


def _string_literals(text: str, path: str) -> list[str]:
    """The string literals of a source file -- a path the code opens is one -- leaving out its
    comments, which name the files they describe (a Rust doc comment's `mod.rs`)."""
    family = _TOKEN_FAMILY.get(posixpath.splitext(path)[1].lower(), "other")
    quotes = "\"`" if family == "c" else "\"'`"  # (in C-like languages, single quotes are a character)
    return [t for m in _TOKENS[family].finditer(text) if (t := m.group(0)).lstrip("@r#")[:1] in quotes and t[:1] in quotes + "@r"]


def names_file(text: str, path: str) -> bool:
    """Whether `text` names the repository file `path`: by its name alone (`open("schema.py")`,
    `HERE / "schema.py"`), or by a path ending in it, relative or from the repository's root
    (`tools/schema.py`, `../tools/schema.py`). Not by another file's path that only shares its
    name: `graph/src/effects/mod.rs` does not name `graph/src/index/vector/mod.rs`, nor
    `xschema.py` `schema.py`."""
    text = text.replace("\\\\", "/").replace("\\", "/")  # a Windows path's separators (escaped or not)
    base = posixpath.basename(path)
    folder = "/" + posixpath.dirname(path) + "/" if posixpath.dirname(path) else "/"
    i = text.find(base) if base else -1
    while i >= 0:
        end = i + len(base)
        after = text[end:end + 2]  # (a full stop ending a sentence is not part of a name)
        if not after or not (after[0].isalnum() or after[0] in "_-" or (after[0] == "." and after[1:].isalnum())):
            j = i
            while j > 0 and _PATH_CHAR.match(text[j - 1]):
                j -= 1
            before = text[j:i]
            if not before or before.endswith("/"):
                while before.startswith(("./", "../", "/")):
                    before = before[before.index("/") + 1:]
                if not before or folder.endswith("/" + before) or ("/" + before).endswith(folder):
                    return True  # (a path ending in this one's whole path: a checkout's absolute one)
        i = text.find(base, i + 1)
    return False


def add_always(graph, sel: Selection, patterns: Iterable[str], test_list: Iterable[str] | None = None,
               project: str | None = None, reason: str = "always runs", also: Iterable[str] = ()) -> Selection:
    """The tests a runner always runs (its `always` patterns, .auryn/tests.toml): ones whose coverage
    a single recording can't bound -- a fuzzer issuing random commands, a test that samples -- run
    on every change, whatever the selection found. Matched against the runner's list when given,
    else the recorded tests. Also the `docs` patterns, when a change touches documentation in the
    code (`reason` then says so)."""
    import fnmatch

    patterns = list(patterns)
    if not patterns or sel.run_all:
        return sel
    # what the runner will take: its list when given (it names only tests that exist), else the
    # recorded tests less those removed (by id, or by file)
    if test_list:
        ids = set(test_list)
    else:
        ids = {r for tids in _marked(graph, project) for r in tids}
        ids |= set(also)  # (known otherwise: a document's examples, with no node in the graph)
        ids = {r for r in ids if r not in sel.removed_tests and r.split("::", 1)[0] not in sel.removed_tests}

    def matches(rid: str, pat: str) -> bool:  # the id, without its parameters, or its file
        return any(fnmatch.fnmatchcase(form, pat) for form in (rid, _PARAMS.sub("", rid), rid.split("::", 1)[0]))
    for pat in patterns:
        sel.add(sorted(r for r in ids if matches(r, pat)), f"{reason} ({pat})")
    return sel


def declared_test_files(files: Iterable[str], patterns: Iterable[str],
                        test_list: Iterable[str] | None = None) -> tuple[dict[str, str], list[str]]:
    """Which of `files` a runner's `tests` patterns (.auryn/tests.toml) name as its tests: {path:
    the pattern naming it}, and the paths the runner's list (`test_list`) leaves out, in a language
    it speaks for (the runner would refuse them). A path that breaks its line is neither: one id
    per line. Shared by `add_test_files` and `select_tests`, so the two agree on what such a file is."""
    import fnmatch

    patterns = list(patterns)
    listed = set(test_list) if test_list is not None else None
    spoken = ({_lang(os.path.splitext(i.split("::", 1)[0])[1]) for i in listed} if listed is not None else set())
    accepted: dict[str, str] = {}
    refused: list[str] = []
    for path in sorted(set(files)):
        if "\n" in path or "\r" in path:
            continue
        pat = next((p for p in patterns if fnmatch.fnmatchcase(path, p)), None)
        if pat is None:
            continue
        if listed is not None and path not in listed and _lang(os.path.splitext(path)[1]) in spoken:
            refused.append(path)
        else:
            accepted[path] = pat
    return accepted, refused


def add_test_files(graph, sel: Selection, files: Iterable[str], patterns: Iterable[str],
                   project: str | None = None, test_list: Iterable[str] | None = None) -> Selection:
    """The files a change adds, edits or moves in that a runner's `tests` patterns (.auryn/tests.toml)
    name as its tests -- for a runner whose test ids are files, such as a Tcl suite run one file at
    a time: each runs itself. No name marks such a file as a test, so a new one would otherwise be
    unknown until a recording saw it, and only the tests near it would run. Read from the change
    alone: nothing is run to list the tests. With the runner's list (`test_list`), a file it doesn't
    have, in a language it speaks for, is left out as `select_tests` leaves it out: the runner would
    refuse it (and is reported in `not_listed`). A selected file's own functions are the test, as a
    new test function is: they are no longer reported as run by no test."""
    patterns = list(patterns)
    if not patterns or sel.run_all:
        return sel
    accepted, refused = declared_test_files(files, patterns, test_list)
    # reported, as select_tests reports the ids it leaves out
    sel.not_listed.extend(p for p in refused if p not in sel.not_listed)
    recorded = {r for tids in _marked(graph, project) for r in tids}
    added: set[str] = set()
    for path, pat in accepted.items():
        if path in sel.not_listed:
            continue
        added.add(path)
        # it is in head (the change keeps it), so not removed -- whatever an earlier resync's
        # `_lost_tests` mark says, as when a deleted test file is restored
        sel.removed_tests.pop(path, None)
        if path not in sel.tests:
            sel.add([path], f"{'changed' if path in recorded else 'new'} test file ({pat})")
    if added and sel.uncovered:
        # a selected test file's own functions are the test, as a new test function is in select_tests:
        # not code no test runs. Which file a function is in: callable_spans, the same reading of the
        # graph select_tests uses (methods and nested functions included, this project only).
        spans = callable_spans(graph, project)
        own = {sp.id for path in added for sp in spans.get(path, ())}
        sel.uncovered = [fid for fid in sel.uncovered if fid not in own]
    return sel


def _speaks_for(listed: TestList, rid: str) -> bool:
    """Whether the runner's list speaks for `rid`'s language, counting the languages of the ids
    it lists that have no node too (a list of only tests the parser can't see still speaks for
    them): then an id it lacks is no test of the runner's."""
    langs = getattr(listed, "_id_langs", None)
    if langs is None:  # once per list; a Go id names a package folder, whatever its name
        wheres = {i.split("::", 1)[0] for i in listed.ids} - listed.go_dirs
        langs = listed._id_langs = {_lang(os.path.splitext(w)[1]) for w in wheres} - {""}
    return listed.covers(rid.split("::", 1)[0]) or _lang(os.path.splitext(rid.split("::", 1)[0])[1]) in langs


def _runnable(rid: str, listed: TestList | None) -> bool:
    """Whether the runner takes `rid`: always without its list; with it, if listed or in a
    language the list doesn't speak for (see _drop_unlisted)."""
    if listed is None:
        return True
    return rid in listed.id_set or _PARAMS.sub("", rid) in listed.id_set or not listed.covers(rid.split("::", 1)[0])


def _drop_unlisted(sel: Selection, listed: TestList | None) -> Selection:
    """An id the runner's own list does not have (a test since renamed or deleted, a class the
    runner does not collect) is not passed on: the runner would refuse it. Only in the languages the
    list speaks for; such ids are reported. Not one selected because no runner lists it
    (NEVER_LISTED): the runner of the job given the list leaves it out, another job runs it. A Python file selected as a whole (its tests' ids
    unclear, see _guessed_test_ids) stands for the tests the list has in it."""
    if listed is None:
        return sel
    known = set(listed.ids)
    for rid in list(sel.tests):
        where = rid.split("::", 1)[0]
        if rid == where and rid.endswith(".py") and rid not in known and listed.by_file.get(rid):
            for why in sel.tests.pop(rid):
                sel.add(sorted(listed.by_file[rid]), why)
            continue
        if rid not in known and _PARAMS.sub("", rid) not in known and listed.covers(where) \
                and NEVER_LISTED not in sel.tests[rid]:  # no runner listing it is why it was selected
            sel.not_listed.append(rid)
            del sel.tests[rid]
    return sel


# Python test ids (`path::Class::test_x[case]`) the change deleted: the runner would refuse them
# (`pytest <ids>` stops with "not found", running nothing). Read from the new side of the change.
_OPEN = object()  # a name bound some way that may hold tests (an import, an assignment): never dropped
_DYNAMIC = re.compile(r"\b(globals|setattr|exec|locals|vars)\s*\(|__getattr__|__dict__")
_UNITTEST_BASES = ("TestCase", "IsolatedAsyncioTestCase")


def _plain_bases(tree) -> set[str]:
    """The base classes, spelled as the module spells them, that add no tests of their own:
    `object`, and unittest's test cases when the module's only binding of the name is unittest's."""
    import ast

    imports: dict[str, set[str]] = defaultdict(set)  # a name -> what binds it
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imports[a.asname or a.name.split(".")[0]].add(a.name if a.asname or "." not in a.name else a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                imports[a.asname or a.name].add(f"{'.' * (node.level or 0)}{node.module or ''}.{a.name}")
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            imports[node.name].add("")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            imports[node.id].add("")
    out = set() if "object" in imports else {"object"}
    if imports.get("unittest") == {"unittest"}:
        out.update(f"unittest.{b}" for b in _UNITTEST_BASES)
    out.update(n for n, how in imports.items() if len(how) == 1 and next(iter(how)) in
               {f"unittest.{b}" for b in _UNITTEST_BASES})
    return out


def _python_scope(body, plain: set[str], depth: int = 0):
    """The names a module or class body binds, as `drop_deleted_tests` reads them: a function -> None,
    a class -> (its own scope, whether it may have tests it doesn't define: a base of its own (not
    in `plain`), a metaclass, a decorator outside pytest), a name bound more than one way or any
    other way -> `_OPEN`. None when a star import may bind any name."""
    import ast

    blocks = (ast.If, ast.Try, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith,
              *[getattr(ast, n) for n in ("TryStar",) if hasattr(ast, n)])
    out: dict = {}

    def bind(name, value):
        out[name] = value if name not in out or (value is None and out[name] is None) else _OPEN
    stack = list(body)
    while stack:
        node = stack.pop(0)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bind(node.name, None)
        elif isinstance(node, ast.ClassDef):
            inner = _python_scope(node.body, plain, depth + 1) if depth < 8 else None
            open_ = (inner is None or any(ast.unparse(b) not in plain for b in node.bases) or bool(node.keywords)
                     or any(not ast.unparse(d).startswith("pytest.") for d in node.decorator_list))
            bind(node.name, (inner or {}, open_))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if a.name == "*":
                    return None
                out[a.asname or a.name.split(".")[0]] = _OPEN
        else:  # any other statement: each name it stores (an assignment, a loop, `with`, `:=`, a pattern)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    out[sub.id] = _OPEN
                elif isinstance(sub, ast.ExceptHandler) and sub.name:
                    out[sub.name] = _OPEN
                for name in (getattr(sub, "name", None), getattr(sub, "rest", None)):
                    if type(sub).__name__ in ("MatchAs", "MatchStar", "MatchMapping") and name:
                        out[name] = _OPEN
        if isinstance(node, blocks):
            for part in ("body", "orelse", "finalbody"):
                stack.extend(getattr(node, part, None) or ())
            for h in getattr(node, "handlers", None) or ():
                stack.extend(h.body)
        elif hasattr(ast, "Match") and isinstance(node, getattr(ast, "Match")):
            for case in node.cases:
                stack.extend(case.body)
    return out


def _python_module_scope(tree):
    """`_python_scope` of a parsed module -- and a name an attribute is set on anywhere in it
    (`TestA.test_x = f`, `TestA.Inner.test_x = f`, in a function it calls) may have any test."""
    import ast

    scope = _python_scope(tree.body, _plain_bases(tree))
    if scope is not None:
        for sub in ast.walk(tree):
            if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                root = sub
                while isinstance(root, ast.Attribute):
                    root = root.value
                if isinstance(root, ast.Name) and root.id in scope:
                    scope[root.id] = _OPEN
    return scope


def _python_test_exists(scope, parts: list[str]) -> bool:
    """Whether `parts` (an id's names after its path, its case dropped) may name a test of a
    module whose names are `scope` (`_python_scope`): False only when the module, or a class of it
    that can have no tests it doesn't define, plainly lacks it."""
    for i, name in enumerate(parts):
        if scope is None or name not in scope:
            return scope is None
        value = scope[name]
        if value is _OPEN or value is None:  # bound some other way, or a function: what pytest runs
            return True
        scope, open_ = value
        if open_ and i + 1 < len(parts) and parts[i + 1] not in scope:
            return True  # inherited, or added: not this file's to tell
    return True


def drop_deleted_tests(sel: Selection, changed_paths: Iterable[str], source_root,
                       known=None) -> Selection:
    """Python test ids of the selection whose file, or test, the change deleted: read from the new
    side (`source_root`, as `select_tests` reads it), only for the files the change touched. Such an
    id is reported (`removed_tests`), not passed on. A file that doesn't parse, or binds names in
    ways this can't follow (a star import, `globals()`, a module `__getattr__`), keeps its ids.

    `known` (a function giving the runner ids the graph has, read only when needed): a file that
    lost a selected test and is still there, defining a test function (by its full id) the graph
    doesn't know, is
    selected whole -- the test renamed, when the graph isn't synced to the new side yet (synced, it
    knows the new name). Its file, not a guessed id: pytest collects a file whatever it holds."""
    paths = {p for p in changed_paths if p.endswith(".py")}
    if not paths or source_root is None:
        return sel
    import ast

    scopes: dict[str, object] = {}
    lost: set[str] = set()  # files that lost a selected test and are still there
    for rid in list(sel.tests):
        path, _, rest = rid.partition("::")
        if path not in paths:
            continue
        if path not in scopes:
            text = _read(source_root, path)
            if text is None:
                scopes[path] = False  # the file is gone
            elif _DYNAMIC.search(text):
                scopes[path] = None
            else:
                try:
                    scopes[path] = _python_module_scope(ast.parse(text))
                except (SyntaxError, ValueError, RecursionError):
                    scopes[path] = None
        scope = scopes[path]
        parts = _PARAMS.sub("", rest).split("::") if rest else []
        if any(not p.isidentifier() for p in parts):  # a doctest's (`path::mod.func`), or another plugin's
            continue
        if scope is False or (parts and not _python_test_exists(scope, parts)):
            del sel.tests[rid]
            sel.removed_tests.setdefault(rid, [])
            if rid == f"{path}::{_PARAMS.sub('', rest)}":
                sel.measured_cases.pop(rid, None)
            if scope:
                lost.add(path)
    if known is not None and lost:
        have = {_PARAMS.sub("", r) for r in known() if r.split("::", 1)[0] in lost}
        for path in sorted(lost):
            if any(r not in have for r in _python_test_ids(scopes[path], path)):
                sel.add([path], "new test")
    return sel


# what may bind names at run time; `monkeypatch.setattr(...)` (pytest's fixture, in a test's body)
# binds none of the module's -- unless the module makes a MonkeyPatch of its own
_BINDS_DYNAMICALLY = re.compile(r"\b(globals|exec|locals|vars)\s*\(|(?<!\bmonkeypatch\.)\bsetattr\s*\(|__getattr__|__dict__"
                                r"|\bMonkeyPatch\b")


def _binds_dynamically(text: str) -> bool:
    """Whether Python source may bind names at run time (`_BINDS_DYNAMICALLY`), read in its code, not
    its strings or comments -- unless its code reaches a name by a string (`getattr(m, "__dict__")`,
    `eval("globals()")`): then its strings count too."""
    code = _code_only(text)
    return bool(_BINDS_DYNAMICALLY.search(code) or _RUNS_CODE.search(code)
                or (_BY_STRING.search(code) and _BINDS_DYNAMICALLY.search(text)))


# `exec` named in code but not called (`run = exec`): whatever string it runs may define a test
_RUNS_CODE = re.compile(r"\bexec\b")


# code that reaches a name or runs code given as a string, called or named
_BY_STRING = re.compile(r"\b(?:eval|getattr|attrgetter|__getattribute__|compile|__import__|import_module|__builtins__|builtins)\b")  # (an alias too: `g = getattr`)


def _code_only(text: str) -> str:
    """Python source with its strings and comments blanked (same lines and columns): a test file
    holding code as data (`SRC = "...globals()[name]..."`) binds nothing by it. Source that doesn't
    tokenize comes back whole."""
    import io
    import tokenize

    blank = {tokenize.STRING, tokenize.COMMENT, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
    lines = io.StringIO(text).readlines()  # the tokenizer's lines: not split at a form feed or U+2028
    try:
        toks = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type in blank]
    except (tokenize.TokenError, SyntaxError):
        return text
    for t in toks:
        (r0, c0), (r1, c1) = t.start, t.end
        for r in range(r0, r1 + 1):
            line = lines[r - 1]
            a = c0 if r == r0 else 0
            b = c1 if r == r1 else len(line.rstrip("\r\n"))
            lines[r - 1] = line[:a] + " " * (b - a) + line[b:]
    return "".join(lines)


def _is_folder(source_root, path: str) -> bool | None:
    """Whether `path` is a folder of the new side (a Go id's package): a checkout's, on disk; a
    commit's, by the files its reader lists (`files`, cli's `read`); None when it can't tell."""
    if not callable(source_root):
        return os.path.isdir(os.path.join(source_root, path))
    files = getattr(source_root, "files", None)
    if files is None:
        return None
    if not hasattr(source_root, "_folders"):  # listed once, only when an id's file is missing
        source_root._folders = {".", *(d for f in files() for d in _parents(f))}  # (a root Go package: `.`)
    return path in source_root._folders


def _parents(path: str) -> list[str]:
    out = []
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        out.append(path)
    return out


def drop_removed_tests(sel: Selection, source_root) -> Selection:
    """The last word on the selection, after every rule has added its tests (always-run, unrecorded
    children, a failed last run, a lost test, ...): an id reported removed (`removed_tests`, by id,
    without its case, or by its file) that the new side (`source_root`) plainly doesn't have is not
    passed on -- the runner would refuse it (`pytest <id>`: "not found"). Checked against the new
    side, not the report: a test removed earlier and since restored still runs. Its file gone (no
    folder of that name either), in any language; a Python test, also as `drop_deleted_tests`
    reads its file -- one using the `monkeypatch` fixture's `setattr` included, which binds none of
    the module's names. Whatever it can't rule out (inherited, imported, bound at run time, a file that doesn't
    parse) stays."""
    removed = sel.removed_tests
    if not removed or source_root is None:
        return sel
    hit = [r for r in sel.tests
           if r in removed or _PARAMS.sub("", r) in removed or r.split("::", 1)[0] in removed]
    if not hit:
        return sel
    import ast

    scopes: dict[str, object] = {}
    for rid in hit:
        path, _, rest = rid.partition("::")
        if rid not in sel.tests:
            continue
        if path not in scopes:
            text = _read(source_root, path)
            # missing, and no folder either (a Go id names its package's): gone
            scopes[path] = False if text is None and _is_folder(source_root, path) is False else None
            if text is not None and path.endswith(".py") and not _binds_dynamically(text):
                try:
                    scopes[path] = _python_module_scope(ast.parse(text))
                except (SyntaxError, ValueError, RecursionError):
                    pass
        scope = scopes[path]
        parts = _PARAMS.sub("", rest).split("::") if rest else []
        if scope is False or (isinstance(scope, dict) and parts and all(p.isidentifier() for p in parts)
                              and not _python_test_exists(scope, parts)):
            del sel.tests[rid]
            sel.measured_cases.pop(rid, None)
    return sel


def _python_test_ids(scope, prefix: str) -> list[str]:
    """Every `test*` function a module's (or class's) names define, by its full id (`prefix::Class::
    test_x`), whether pytest would collect it or not: what the graph doesn't know is new."""
    out = []
    for name, value in scope.items():
        if value is None and name.startswith("test"):
            out.append(f"{prefix}::{name}")
        elif isinstance(value, tuple):
            out += _python_test_ids(value[0], f"{prefix}::{name}")
    return out
