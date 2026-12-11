"""Test impact: which tests a change needs, from per-test coverage recorded in the graph.

A coverage run records, for each test, the lines it executed. `ingest_coverage` maps those lines
to the graph's functions and methods (by the line spans the ingestors store) and records:

  * on the test's own Function/Method node: `is_test = true` and `test_ids`, the ids the test
    runner knows it by (`path::Class::test_x` for pytest, `dir::TestX` for Go);
  * one `COVERS` edge from the test to every function or method its run executed.

`COVERS` is not `CALLS`: it says "ran while this test ran", observed, not "calls". A test's edges
are replaced whenever its coverage is ingested again, so re-running the tests a change selects,
with coverage, keeps the map fresh.

`select_tests` turns a diff into the tests to run:

  * tests that COVER a changed function or method;
  * changed tests themselves, and new ones (a test-shaped function no coverage has seen yet);
  * a changed function no test covers yet (new, renamed, or never run): the tests known to run its
    nearest callers in the graph -- a new call path (`f` now calls new `g`) is found the same way;
  * a change outside any function (module-level code, a Go `var` initializer): the tests that
    cover any function of that file;
  * a changed file the graph does not index and that is not documentation, licensing, git or
    lint/format configuration (so config, build, data):
    the tests under its folder, or every test (`run_all`) for one at the top of the repository.

A hunk that only touches comments, blank lines or docstrings changes no test's outcome:
`code_changes` drops those hunks from a diff before selection.

It also reports `uncovered`: changed functions no test runs, for a missing-tests alert.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from redis.exceptions import ResponseError

from auryn.core.impact import symbols_in_ranges

COVERS = "COVERS"
_CALLABLE_KINDS = {"Function", "Method"}
_FULL = (1, 10**9)
_WRITE_BATCH = 2000
_STATIC_DEPTH = 8  # CALLS hops searched back from a changed function no test covers

# Paths whose change cannot change a test's outcome.
_DOC_SUFFIXES = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf")
_DOC_DIRS = ("doc/", "docs/")
# Files read by git, licensing and linters/formatters, never by a test run.
_NON_CODE_NAME = re.compile(
    r"^(LICEN[CS]E|COPYING|NOTICE|AUTHORS|CODEOWNERS)([.-].*)?$"
    r"|^\.git(ignore|attributes|-blame-ignore-revs)$|^\.mailmap$|^\.editorconfig$"
    r"|^\.golangci\.(ya?ml|toml|json)$|^\.pre-commit-config\.ya?ml$|^\.flake8$|^\.?pylintrc$"
    r"|^\.?ruff\.toml$|^\.(eslint|prettier|stylelint|markdownlint|yamllint)(rc)?(\..*)?$"
    r"|^\.codespellrc$|^\.clang-(format|tidy)$|^\.rubocop\.ya?ml$|^\.swiftlint\.ya?ml$|^\.?rustfmt\.toml$|^clippy\.toml$",
    re.IGNORECASE)

# Every query that writes runs with this timeout (ms), like the ingest writes (#857).
_WRITE_TIMEOUT_MS = 30_000


# -- the graph's callables, by file ------------------------------------------------------------
@dataclass(frozen=True)
class Span:
    id: str
    name: str
    path: str
    lo: int
    hi: int
    qualified_name: str | None
    receiver: str | None


def callable_spans(graph) -> dict[str, list[Span]]:
    """Every Function/Method with a source span, grouped by repo-relative file path, through the
    four ways ingestors attach a symbol to its file (see impact.symbols_in_ranges)."""
    ret = "n.id, n.name, {path}, n.line_start, n.line_end, n.qualified_name, n.receiver_type"
    queries = (
        "MATCH (n) WHERE (n:Function OR n:Method) AND n.file_path IS NOT NULL AND n.line_start > 0 "
        "RETURN " + ret.format(path="n.file_path"),
        "MATCH (f)-[:DEFINES]->(n) WHERE (n:Function OR n:Method) AND n.line_start > 0 "
        "RETURN " + ret.format(path="coalesce(f.path, f.file_path)"),
        "MATCH (n)-[:DEFINED_IN]->(f) WHERE (n:Function OR n:Method) AND n.line_start > 0 "
        "RETURN " + ret.format(path="coalesce(f.path, f.file_path)"),
        "MATCH (m)-[:HAS_FUNCTION|HAS_METHOD]->(n) WHERE coalesce(m.file_path, m.path) IS NOT NULL "
        "AND n.line_start > 0 RETURN " + ret.format(path="coalesce(m.file_path, m.path)"),
    )
    seen: set[str] = set()
    out: dict[str, list[Span]] = defaultdict(list)
    for q in queries:
        for nid, name, path, lo, hi, qn, recv in graph.ro_query(q).result_set:
            if nid in seen or path is None or lo is None or hi is None:
                continue
            seen.add(nid)
            out[path].append(Span(nid, name, path, int(lo), int(hi), qn, recv))
    return dict(out)


def _innermost(spans: list[Span], line: int) -> Span | None:
    """The innermost callable executing `line`. A def's own first line runs in its enclosing scope
    (Python defines a nested function there), so a span whose body holds the line wins over one
    that merely starts on it; a Go function's first block starts on its declaration line."""
    body = [s for s in spans if s.lo < line <= s.hi]
    pool = body or [s for s in spans if s.lo <= line <= s.hi]
    return min(pool, key=lambda s: s.hi - s.lo) if pool else None


# -- runner ids <-> test nodes -----------------------------------------------------------------
_PARAMS = re.compile(r"\[.*\]$")


def _split_runner_id(runner_id: str) -> tuple[str, list[str]]:
    """`path::Class::test_x[param]` -> ("path", ["Class", "test_x"])."""
    where, *names = runner_id.split("::")
    return where, [_PARAMS.sub("", n) for n in names]


def runner_id_for(span: Span) -> str | None:
    """The id a test runner would give a test function or method, from its node."""
    if span.path.endswith(".py") and span.qualified_name:
        module = span.path[:-3].replace("/", ".")
        if span.qualified_name.startswith(module + "."):
            return "::".join([span.path, *span.qualified_name[len(module) + 1:].split(".")])
    if span.path.endswith(".go"):
        return f"{os.path.dirname(span.path) or '.'}::{span.name}"
    return None


_TEST_NAME = re.compile(r"^(test_|Test[A-Z_0-9]|Example|Fuzz[A-Z_0-9]|test[A-Z])")
_TEST_FILE = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$")


def looks_like_test(span: Span) -> bool:
    """A test the coverage map has not seen yet: a test-named function in a test file."""
    return bool(_TEST_NAME.match(span.name or "") and _TEST_FILE.search(span.path))


class _TestResolver:
    def __init__(self, graph, spans: dict[str, list[Span]]):
        self.graph = graph
        self.spans = spans
        self.by_dir: dict[str, list[str]] = defaultdict(list)
        for path in spans:
            self.by_dir[os.path.dirname(path) or "."].append(path)

    def resolve(self, runner_id: str) -> str | None:
        where, names = _split_runner_id(runner_id)
        if not names:
            return None
        files = [where] if where in self.spans else self.by_dir.get(where, [])
        cands = [s for f in files for s in self.spans[f] if s.name == names[-1]]
        if len(names) > 1:
            tail = "." + ".".join(names)
            cands = [s for s in cands if (s.qualified_name or "").endswith(tail) or s.receiver == names[-2]]
        if len(cands) == 1:
            return cands[0].id
        if not cands and len(names) > 1:
            return self._inherited(files, names[-2], names[-1])
        return None

    def _inherited(self, files: list[str], cls: str, method: str) -> str | None:
        """A test method the class inherits: pytest runs it as `Sub::test_x`, its node is on a base."""
        rows = self.graph.ro_query(
            "MATCH (c:Class {name: $cls})-[:EXTENDS*1..10]->(b)-[:HAS_METHOD]->(m {name: $m}) "
            "WHERE c.file_path IN $files RETURN DISTINCT m.id",
            {"cls": cls, "m": method, "files": files}).result_set
        return rows[0][0] if len(rows) == 1 else None


# -- ingest ------------------------------------------------------------------------------------
@dataclass
class IngestReport:
    tests: int = 0
    unresolved: list[str] = field(default_factory=list)
    nodes: int = 0
    edges: int = 0


def ingest_coverage(graph, coverage: dict[str, dict[str, Iterable[int]]]) -> IngestReport:
    """Record per-test coverage: {runner_id: {repo-relative path: executed lines}}. Each test node
    gets `is_test` and its runner ids, and its COVERS edges are replaced by what this coverage
    shows -- unless the node also stands for runner ids absent here (an inherited test method
    pytest runs once per subclass), whose edges are kept and added to."""
    spans = callable_spans(graph)
    resolver = _TestResolver(graph, spans)
    report = IngestReport(tests=len(coverage))
    per_node: dict[str, set[str]] = defaultdict(set)
    ids_of: dict[str, set[str]] = defaultdict(set)
    for runner_id, files in coverage.items():
        node_id = resolver.resolve(runner_id)
        if node_id is None:
            report.unresolved.append(runner_id)
            continue
        ids_of[node_id].add(_PARAMS.sub("", runner_id))
        for path, lines in files.items():
            file_spans = spans.get(path)
            if not file_spans:
                continue
            for line in lines:
                s = _innermost(file_spans, line)
                if s is not None and s.id != node_id:
                    per_node[node_id].add(s.id)
    known = dict(graph.ro_query(
        "UNWIND $ids AS id MATCH (t:Entity {id: id}) RETURN t.id, t.test_ids",
        {"ids": list(ids_of)}).result_set)
    replace = [n for n in ids_of if set(known.get(n) or ()) <= ids_of[n]]
    rows = [{"id": n, "test_ids": sorted(ids_of[n] | set(known.get(n) or ()))} for n in ids_of]
    for chunk in _chunks(rows):
        _write(graph, "UNWIND $rows AS r MATCH (t:Entity {id: r.id}) SET t.is_test = true, t.test_ids = r.test_ids",
               {"rows": chunk})
    for chunk in _chunks(replace):
        _write(graph, f"UNWIND $ids AS id MATCH (t:Entity {{id: id}})-[c:{COVERS}]->() DELETE c", {"ids": chunk})
    pairs = [[t, f] for t, fs in per_node.items() for f in sorted(fs)]
    for chunk in _chunks(pairs):
        _write(graph, f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) "
                      f"MERGE (t)-[:{COVERS}]->(f)", {"pairs": chunk})
    report.nodes, report.edges = len(rows), len(pairs)
    return report


def _write(graph, cypher: str, params: dict) -> None:
    """A write on a falkordb Graph (with the write timeout) or a GraphWriter (which sets its own)."""
    if hasattr(graph, "merge_node") or not hasattr(graph, "ro_query"):
        graph.query(cypher, params)
    else:
        graph.query(cypher, params, timeout=_WRITE_TIMEOUT_MS)


# -- surviving a resync ------------------------------------------------------------------------
@dataclass
class CoverageSnapshot:
    tests: dict[str, list[str]] = field(default_factory=dict)  # test node id -> runner ids
    edges: set[tuple[str, str]] = field(default_factory=set)


def snapshot_coverage(graph) -> CoverageSnapshot:
    """The coverage the graph holds now. A resync rebuilds a changed file's nodes, which drops their
    COVERS edges and test marks; restore_coverage puts them back on the rebuilt nodes by id."""
    snap = CoverageSnapshot()
    try:
        rows = graph.ro_query("MATCH (t:Entity) WHERE t.is_test = true RETURN t.id, t.test_ids").result_set
    except ResponseError as e:
        if "empty key" in str(e):  # a first ingest: the graph does not exist yet
            return snap
        raise
    snap.tests = {tid: list(ids or []) for tid, ids in rows}
    if snap.tests:
        snap.edges = {(t, f) for t, f in graph.ro_query(
            f"MATCH (t:Entity)-[:{COVERS}]->(f:Entity) RETURN t.id, f.id").result_set}
    return snap


def restore_coverage(graph, snap: CoverageSnapshot) -> None:
    """Re-mark tests and re-add COVERS edges lost since `snap`, where both ends still exist (a
    function the change removed or renamed keeps no coverage: its tests are found again on their
    next coverage run)."""
    if not snap.tests:
        return
    lost = [tid for tid, ids in graph.ro_query(
        "UNWIND $ids AS id MATCH (t:Entity {id: id}) WHERE t.is_test IS NULL RETURN t.id, 0",
        {"ids": list(snap.tests)}).result_set]
    for chunk in _chunks([{"id": t, "test_ids": snap.tests[t]} for t in lost]):
        _write(graph, "UNWIND $rows AS r MATCH (t:Entity {id: r.id}) SET t.is_test = true, t.test_ids = r.test_ids",
               {"rows": chunk})
    now = {(t, f) for t, f in graph.ro_query(
        f"MATCH (t:Entity)-[:{COVERS}]->(f:Entity) RETURN t.id, f.id").result_set}
    missing = [list(e) for e in snap.edges - now]
    for chunk in _chunks(missing):
        _write(graph, f"UNWIND $pairs AS p MATCH (t:Entity {{id: p[0]}}), (f:Entity {{id: p[1]}}) "
                      f"MERGE (t)-[:{COVERS}]->(f)", {"pairs": chunk})


def _chunks(items: list, size: int = _WRITE_BATCH):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# -- coverage readers --------------------------------------------------------------------------
def read_pytest_json(path: str, repo_root: str) -> dict[str, dict[str, set[int]]]:
    """`coverage json --show-contexts` from a `pytest --cov --cov-context=test` run. Context
    `path::name|phase` -> runner id `path::name` (setup and teardown count as the test's own run).
    Lines executed outside any test (imports while collecting) belong to no test."""
    data = json.load(open(path))
    root = os.path.realpath(repo_root) + os.sep
    out: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for fname, fdata in data.get("files", {}).items():
        real = os.path.realpath(fname if os.path.isabs(fname) else os.path.join(repo_root, fname))
        rel = real[len(root):] if real.startswith(root) else fname
        for line, contexts in (fdata.get("contexts") or {}).items():
            for ctx in contexts:
                test = ctx.rsplit("|", 1)[0]
                if test:
                    out[test][rel].add(int(line))
    return out


_GO_BLOCK = re.compile(r"^(.+?):(\d+)\.\d+,(\d+)\.\d+ \d+ (\d+)$")


def read_go_profiles(manifest: str, repo_root: str) -> dict[str, dict[str, set[int]]]:
    """Per-test Go coverage: `manifest` is JSON {runner_id: coverprofile path}, one profile per test
    (each test run alone with -coverprofile and -coverpkg=<module>/...). A covered block counts its
    first line; profile paths `<module>/<rel>` are made repo-relative with the module in go.mod."""
    module = ""
    gomod = os.path.join(repo_root, "go.mod")
    if os.path.exists(gomod):
        m = re.search(r"^module\s+(\S+)", open(gomod).read(), re.M)
        module = m.group(1) if m else ""
    out: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for runner_id, profile in json.load(open(manifest)).items():
        for line in open(profile).read().splitlines()[1:]:
            m = _GO_BLOCK.match(line)
            if not m or m.group(4) == "0":
                continue
            rel = m.group(1)[len(module) + 1:] if module and m.group(1).startswith(module + "/") else m.group(1)
            out[runner_id][rel].update(range(int(m.group(2)), int(m.group(3)) + 1))
    return out


# -- selection ---------------------------------------------------------------------------------
@dataclass
class Selection:
    tests: dict[str, list[str]] = field(default_factory=dict)  # runner id -> why it was selected
    run_all: list[str] = field(default_factory=list)  # changed paths that force a full run
    uncovered: list[str] = field(default_factory=list)  # changed functions no test runs
    changed: list[str] = field(default_factory=list)  # changed function/method ids

    def add(self, runner_ids: Iterable[str] | None, why: str) -> None:
        for rid in runner_ids or ():
            self.tests.setdefault(rid, []).append(why)


def _is_doc(path: str) -> bool:
    """Documentation, licensing, git and lint/format configuration: no test can depend on it."""
    return (path.lower().endswith(_DOC_SUFFIXES) or path.startswith(_DOC_DIRS)
            or bool(_NON_CODE_NAME.match(path.rsplit("/", 1)[-1])))


_NOT_CODE = re.compile(r"^\s*(//.*|#.*|/\*.*|\*.*|)$")


# An import line: Python `import x` / `from x import y`, Go `import "p"`, a Go import block's lines.
_IMPORT = re.compile(r'^\s*(import\b.*|from\s+[\w.]+\s+import\b.*|[\w.]*\s*"[^"]*"|[()]|)\s*$')


def _new_lines(root: str | None, path: str, lo: int, hi: int) -> list[str] | None:
    """New-side lines lo..hi of `path`, or None without the source (or for a pure deletion, whose
    removed text is not in the new file)."""
    if root is None or hi < lo:
        return None
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()[lo - 1:hi] or None
    except OSError:
        return None


def _only_comments(root: str | None, path: str, lo: int, hi: int) -> bool:
    """Whether the lines are all blank or comments (a doc comment above a function): code outside
    every function that cannot change what a test does."""
    lines = _new_lines(root, path, lo, hi)
    return lines is not None and all(_NOT_CODE.match(x) for x in lines)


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
    if path.endswith(".py"):
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
            imports = _python_import_lines(fh.read())
        if imports is None:
            return False
        return all(_NOT_CODE.match(x) or lo + k in imports for k, x in enumerate(lines))
    return all(_NOT_CODE.match(x) or _IMPORT.match(x) for x in lines)


def _tests_reaching(graph, fid: str) -> list[list[str]]:
    """Tests that may now run `fid`, which no coverage run has seen run: walk its callers back over
    CALLS, stopping at the first caller a test is known to run -- that test runs everything the
    caller runs, so going further back only adds tests that reach `fid` through it anyway."""
    found: list[list[str]] = []
    seen, frontier = {fid}, [fid]
    for _ in range(_STATIC_DEPTH):
        if not frontier:
            break
        nxt = []
        for cid, is_test, tids, covering in graph.ro_query(
                "UNWIND $ids AS id MATCH (c)-[:CALLS]->(:Entity {id: id}) WITH DISTINCT c "
                f"OPTIONAL MATCH (t)-[:{COVERS}]->(c) RETURN c.id, c.is_test, c.test_ids, collect(t.test_ids)",
                {"ids": frontier}).result_set:
            if cid in seen:
                continue
            seen.add(cid)
            if is_test:
                found.append(tids)
            elif covering:
                found.extend(covering)
            else:
                nxt.append(cid)
        frontier = nxt
    return found


def _inherited_runner_ids(graph, method_id: str, name: str) -> list[str]:
    """A test method also runs under every subclass of its class: pytest ids `path::Sub::name` for
    the subclasses that do not define `name` themselves."""
    out = []
    for path, qn in graph.ro_query(
            "MATCH (c:Class)-[:HAS_METHOD]->(:Entity {id: $id}) "
            "MATCH (sub:Class)-[:EXTENDS*1..10]->(c) "
            "WHERE NOT (sub)-[:HAS_METHOD]->({name: $name}) RETURN DISTINCT sub.file_path, sub.qualified_name",
            {"id": method_id, "name": name}).result_set:
        if path and qn and path.endswith(".py"):
            module = path[:-3].replace("/", ".")
            if qn.startswith(module + "."):
                out.append("::".join([path, *qn[len(module) + 1:].split("."), name]))
    return out


def _non_code_scope(path: str) -> str:
    """The folder whose tests a changed non-code file (config, build, data) can affect: its own,
    or for test data (`testdata/`, `data/`, `fixtures/`) the folder holding that."""
    parts = path.split("/")[:-1]
    while parts and parts[-1] in ("testdata", "data", "fixtures"):
        parts.pop()
    return "/".join(parts)


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _docstring_lines(path: str, text: str | None) -> set[int]:
    """Lines of a Python file's docstrings (module, class, function); empty for other languages."""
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


def code_changes(diff_text: str, read_old, read_new) -> dict[str, list[tuple[int, int]]]:
    """parse_unified_diff's {path: new-side changed ranges}, without the hunks that only touch comments,
    blank lines or docstrings -- judged on both sides, so commenting code out still counts as code.
    `read_old(path)` / `read_new(path)` give a file's text before / after the change (None if absent);
    they are read only for Python docstrings. Deleted files keep their full-span range."""
    from auryn.core.impact import parse_unified_diff

    changed, deleted = parse_unified_diff(diff_text)
    keep: dict[str, list[tuple[int, int]]] = {p: list(r) for p, r in changed.items() if p in deleted}
    old_path = new_path = None
    hunk = None
    docs: dict[tuple[str, str], set[int]] = {}

    def doc_lines(side: str, path: str | None) -> set[int]:
        if path is None:
            return set()
        if (side, path) not in docs:
            docs[(side, path)] = _docstring_lines(path, (read_old if side == "old" else read_new)(path)) \
                if path.endswith(".py") else set()
        return docs[(side, path)]

    def flush():
        if hunk is None or new_path is None or new_path in deleted:
            return
        a, c, d, removed, added = hunk
        old_doc, new_doc = doc_lines("old", old_path), doc_lines("new", new_path)
        code = any(not _NOT_CODE.match(t) and a + k not in old_doc for k, t in enumerate(removed)) or \
            any(not _NOT_CODE.match(t) and c + k not in new_doc for k, t in enumerate(added))
        if code:
            keep.setdefault(new_path, []).append((c, c if d == 0 else c + d - 1))

    for line in diff_text.splitlines():
        if line.startswith("--- "):
            flush(); hunk = None
            old_path = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            new_path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@"):
            flush()
            m = _HUNK.match(line)
            hunk = (int(m.group(1)), int(m.group(3)), int(m.group(4) or 1), [], []) if m else None
        elif hunk is not None and line[:1] == "-":
            hunk[3].append(line[1:])
        elif hunk is not None and line[:1] == "+":
            hunk[4].append(line[1:])
    flush()
    return keep


def select_tests(graph, changed: dict[str, list[tuple[int, int]]], source_root: str | None = None) -> Selection:
    """See the module docstring. `source_root`, the checkout the diff's new side is in, lets a change
    to comments outside any function select nothing."""
    sel = Selection()
    spans = callable_spans(graph)
    changed_spans: dict[str, Span] = {}
    for path, ranges in changed.items():
        file_spans = spans.get(path)
        if file_spans is None:
            symbols, _ = symbols_in_ranges(graph, {path: [_FULL]})
            if not symbols and not _is_doc(path):
                scope = _non_code_scope(path)
                if not scope:
                    sel.run_all.append(path)
                    continue
                for (tids,) in graph.ro_query(
                        "MATCH (t:Entity) WHERE t.is_test = true RETURN t.test_ids").result_set:
                    sel.add([r for r in tids or () if r == scope or r.startswith(scope + "/")
                             or r.startswith(scope + "::")], f"{path} changed")
            continue
        hits = {(lo, hi): [s for s in file_spans if s.lo <= hi and s.hi >= lo] for lo, hi in ranges}
        file_changed = any(hits.values())
        for (lo, hi), hit in hits.items():
            for s in hit:
                changed_spans[s.id] = s
            if not hit and _only_comments(source_root, path, lo, hi):
                continue
            # imports a change to this file's functions needs: those functions' tests are selected
            if not hit and file_changed and _only_imports(source_root, path, lo, hi):
                continue
            if not hit:  # module-level code, a Go var initializer, an import
                ids = [s.id for s in file_spans]
                for rows in _chunks(ids, 500):
                    for tids in graph.ro_query(
                            f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN DISTINCT t.test_ids",
                            {"ids": rows}).result_set:
                        sel.add(tids[0], f"{path}:{lo} outside any function")
                for s in file_spans:  # tests defined in a test file whose module-level code changed
                    if looks_like_test(s):
                        sel.add([runner_id_for(s)] if runner_id_for(s) else [], f"{path}:{lo} outside any function")
    sel.changed = sorted(changed_spans)
    if not changed_spans:
        return sel
    ids = list(changed_spans)
    props = dict((r[0], (r[1], r[2])) for r in graph.ro_query(
        "UNWIND $ids AS id MATCH (n:Entity {id: id}) RETURN n.id, n.is_test, n.test_ids", {"ids": ids}).result_set)
    covered: set[str] = set()
    for rows in _chunks(ids, 500):
        for fid, tids in graph.ro_query(
                f"UNWIND $ids AS id MATCH (t)-[:{COVERS}]->(f:Entity {{id: id}}) RETURN f.id, t.test_ids",
                {"ids": rows}).result_set:
            covered.add(fid)
            sel.add(tids, f"covers {changed_spans[fid].name}")
    for fid, s in changed_spans.items():
        is_test, test_ids = props.get(fid, (None, None))
        if is_test:
            sel.add(test_ids, "changed test")
            continue
        if looks_like_test(s):
            rid = runner_id_for(s)
            sel.add([rid] if rid else [], "new test")
            sel.add(_inherited_runner_ids(graph, fid, s.name), "new test (inherited)")
            continue
        if fid in covered:
            continue
        reached = _tests_reaching(graph, fid)
        for tids in reached:
            sel.add(tids, f"reaches {s.name} over CALLS")
        if not reached:
            sel.uncovered.append(fid)
    return sel
