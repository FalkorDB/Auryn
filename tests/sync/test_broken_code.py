"""Graceful handling of broken (mid-edit) code: a save that doesn't parse must PRESERVE the
file's last-good subgraph (not wipe it), report the file as broken, and self-heal on the next
clean save. Covers Python (all-or-nothing ast SyntaxError) and TypeScript (tree-sitter
has_error) via the working-tree file-save trigger.
"""

from __future__ import annotations

import pytest

from ._helpers import GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir
from auryn.core.graph_client import GraphWriter

PY_BASE = {
    "app/__init__.py": "",
    "app/util.py": "def helper(x):\n    return x + 1\n",
    "main.py": "from app.util import helper\n\n\ndef run():\n    return helper(1)\n",
}
PY_BROKEN = "def helper(x)\n    return x + 1\n"                       # missing colon -> SyntaxError
PY_FIXED = "def helper(x):\n    return x + 2\n\n\ndef helper2(y):\n    return y\n"

TS_BASE = {
    "src/util.ts": "export function helper(x: number): number {\n  return x + 1;\n}\n",
    "src/main.ts": "import { helper } from './util';\n\n\nexport function run(): number {\n  return helper(1);\n}\n",
}
# tree-sitter-typescript sets `has_error` on TWO kinds of file it can't fully parse: a genuinely
# broken mid-edit file AND perfectly VALID modern TS its grammar doesn't model. It can't tell them
# apart, so the engine treats them uniformly by what was RECOVERED: a parse that recovered usable
# symbols is emitted best-effort (== a full ingest, no staleness); one that recovered NOTHING keeps
# the last-good subgraph. `TS_PARTIAL` recovers `helper` despite has_error; `TS_UNRECOVERABLE` recovers
# nothing.
TS_PARTIAL = "export function helper(x: number): number {\n  return x + 1;\n"       # missing } -> has_error, recovers helper
TS_UNRECOVERABLE = "export class {{{ <<< @#$ ??? \n"                                 # has_error, recovers nothing
TS_FIXED = "export function helper(x: number, y: number): number {\n  return x + y;\n}\n"


def _lang(report, lang):
    return next(r for r in report.languages if r.language == lang)


def _no_project(dumped):
    nodes, edges = dumped
    return ({k: v for k, v in nodes.items() if k[0] != "Project"}, edges)


def _roundtrip(conn, repo, rel, broken, fixed, project, lang):
    g = fresh_graph(conn, "broken")
    try:
        ingest_dir(GraphWriter(g), repo.root, project=project)      # baseline (clean)
        before = _no_project(dump(g))

        # 1) SAVE BROKEN -> last-good preserved, file reported broken
        (repo.root / rel).write_text(broken)
        report = ingest_dir(GraphWriter(g), repo.root, project=project)
        assert rel in _lang(report, lang).result.broken_files, \
            f"broken file not reported: {_lang(report, lang).result.broken_files}"
        after = _no_project(dump(g))
        assert before == after, f"{lang}: a broken save must preserve the last-good subgraph"

        # 2) SAVE FIXED -> self-heals, equals a full recompute of the fixed tree
        (repo.root / rel).write_text(fixed)
        report2 = ingest_dir(GraphWriter(g), repo.root, project=project)
        assert not _lang(report2, lang).result.broken_files

        f = fresh_graph(conn, "broken_full")
        try:
            ingest_dir(GraphWriter(f), repo.root, project=project)
            assert_graphs_equal(dump(f), dump(g), f"{lang} broken->fixed")
        finally:
            drop(f)
    finally:
        drop(g)


@pytest.mark.parametrize("source", ["tracked", "tracked_with_deps", "ignored_dependency"])
def test_python_broken_save_preserves_last_good(falkordb_connection, tmp_path, monkeypatch, source):
    monkeypatch.setenv("AURYN_INGEST_DEPS", "0" if source == "tracked" else "1")
    base = dict(PY_BASE)
    rel = "app/util.py"
    if source == "ignored_dependency":
        base[".gitignore"] = "vendor/\n"
        base["main.py"] = "from vendor.util import helper\n\ndef run():\n    return helper(1)\n"
        base["vendor/util.py"] = base.pop(rel)
        rel = "vendor/util.py"
    repo = GitRepo.init(tmp_path / "py").write(base)
    repo.commit("v1")
    _roundtrip(falkordb_connection, repo, rel, PY_BROKEN, PY_FIXED, "brk_py", "python")


def test_typescript_unrecoverable_save_preserves_last_good(falkordb_connection, tmp_path):
    # A save tree-sitter recovers NOTHING usable from is treated as broken: last-good preserved,
    # reported broken, self-heals on the next clean save.
    repo = GitRepo.init(tmp_path / "ts").write(TS_BASE)
    repo.commit("v1")
    _roundtrip(falkordb_connection, repo, "src/util.ts", TS_UNRECOVERABLE, TS_FIXED, "brk_ts", "typescript")


def test_typescript_has_error_but_recoverable_updates_on_resync(falkordb_connection, tmp_path):
    # Regression: a file tree-sitter flags `has_error` but which still RECOVERS symbols (valid modern
    # TS the grammar can't fully model, e.g. zod's 5k-line schemas.ts) must UPDATE on incremental
    # resync -- the old `is_broken = has_error` kept it stale forever (a new symbol was never added).
    # It must be emitted best-effort (not reported broken) and stay == a full recompute.
    repo = GitRepo.init(tmp_path / "tshe").write({"src/m.ts": TS_PARTIAL})
    repo.commit("v1")
    g = fresh_graph(falkordb_connection, "tshe")
    f = fresh_graph(falkordb_connection, "tshe_full")
    try:
        ingest_dir(GraphWriter(g), repo.root, project="tshe")                     # baseline (has_error)
        assert any("helper" in k[1] for k in dump(g)[0]), "a has_error file that recovers symbols must be emitted, not skipped"

        # add a second symbol (file still has_error) and resync incrementally
        (repo.root / "src/m.ts").write_text(
            "export function helper(x: number): number {\n  return x + 1;\n}\n"
            "export function helper2(y: number): number {\n  return y;\n"          # still missing final }
        )
        ingest_dir(GraphWriter(g), repo.root, project="tshe")                     # incremental resync
        assert any("helper2" in k[1] for k in dump(g)[0]), \
            "resync must add the new symbol -- the fix: a has_error file no longer goes stale"

        # the incrementally-resynced graph equals a full recompute of the same (still has_error) state
        ingest_dir(GraphWriter(f), repo.root, project="tshe")
        assert_graphs_equal(dump(f), dump(g), "ts has_error recoverable: incremental == full")
    finally:
        drop(g)
        drop(f)


def test_python_broken_root_initializer_preserves_last_good(falkordb_connection, tmp_path):
    # The checkout root is itself a package. Any change to its `__init__.py` re-emits every file;
    # a save that breaks the root initializer itself must still keep its last-good subgraph.
    repo = GitRepo.init(tmp_path / "pyroot").write({
        "__init__.py": "def exported():\n    return 1\n",
        "caller.py": "from . import exported\n\n\ndef call_root():\n    return exported()\n",
    })
    repo.commit("v1")
    _roundtrip(falkordb_connection, repo, "__init__.py", "def exported()\n    return 1\n",
               "def exported():\n    return 2\n\n\ndef added():\n    return 3\n", "brk_pyroot", "python")


def test_python_root_initializer_edit_keeps_a_broken_siblings_last_good(falkordb_connection, tmp_path):
    # A valid edit to the root `__init__.py` re-emits every file -- but a sibling that is broken at
    # the time keeps its last-good subgraph, and the save that fixes it equals a full recompute.
    repo = GitRepo.init(tmp_path / "pysib").write({
        "__init__.py": "def exported():\n    return 1\n",
        "util.py": "def helper(x):\n    return x + 1\n",
        "caller.py": "from . import exported\nfrom .util import helper\n\n\ndef run():\n    return exported() + helper(1)\n",
    })
    repo.commit("v1")
    g = fresh_graph(falkordb_connection, "brk_sib")
    try:
        ingest_dir(GraphWriter(g), repo.root, project="brk_sib")
        (repo.root / "util.py").write_text(PY_BROKEN)
        ingest_dir(GraphWriter(g), repo.root, project="brk_sib")
        (repo.root / "__init__.py").write_text("def exported():\n    return 2\n")
        report = ingest_dir(GraphWriter(g), repo.root, project="brk_sib")
        assert "util.py" in _lang(report, "python").result.broken_files
        assert g.ro_query(
            "MATCH (:Function {name: 'run'})-[:CALLS]->(t:Function) RETURN t.name ORDER BY t.name"
        ).result_set == [["exported"], ["helper"]]

        (repo.root / "util.py").write_text(PY_FIXED)
        ingest_dir(GraphWriter(g), repo.root, project="brk_sib")
        f = fresh_graph(falkordb_connection, "brk_sib_full")
        try:
            ingest_dir(GraphWriter(f), repo.root, project="brk_sib")
            assert_graphs_equal(dump(f), dump(g), "python broken sibling -> fixed")
        finally:
            drop(f)
    finally:
        drop(g)
