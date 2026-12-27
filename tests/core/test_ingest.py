"""Integration tests for the multi-language ingestion endpoint (core/ingest.py)
against the real `graph` fixture and a local git repo built with GitPython -- no
network needed. Exercises the dispatch/report layer; each language's own ingestion
is covered by its own suite.
"""

from __future__ import annotations

import git
import pytest

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

_WIDGET_CS = "namespace Acme { public class Widget { public int Id { get; set; } } }"
_HR_PKB = """
CREATE OR REPLACE PACKAGE BODY hr IS
  PROCEDURE hire(p_name IN VARCHAR2) IS BEGIN INSERT INTO employees(name) VALUES (p_name); END;
END hr;
"""


def _make_repo(root, files: dict[str, str]) -> str:
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "t@e.com")
        cw.set_value("user", "name", "T")
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    repo.index.add(list(files))
    return repo.index.commit("init").hexsha


def _make_dir(root, files: dict[str, str]) -> None:
    """A plain directory of files -- no git init, no commit."""
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def test_ingests_every_supported_language_in_a_mixed_repo(graph, tmp_path):
    root = tmp_path / "MixedRepo"
    commit = _make_repo(
        root,
        {
            "src/Widget.cs": _WIDGET_CS,
            "db/hr.pkb": _HR_PKB,
            "README.md": "# docs",
            "web/app.ts": "export function boot(): void {}",
            "cmd/main.go": "package main\nfunc main() {}",
            "legacy/old.rb": "def hi\nend\n",
            "ui/Counter.razor": "<h1>@count</h1>\n@code { int count = 0; }\n",
        },
    )

    report = ingest.ingest_repository(GraphWriter(graph), str(root), cache_root=tmp_path / "cache")

    assert report.commit_sha == commit
    assert report.project_name == "MixedRepo"  # derived from the repo path
    ingested = {r.language: r for r in report.languages if r.result is not None}
    assert set(ingested) == {"csharp", "plsql", "typescript", "go", "ruby", "docs"}
    assert ingested["csharp"].result.nodes_added > 0
    assert ingested["plsql"].result.nodes_added > 0
    assert ingested["typescript"].result.nodes_added > 0
    assert ingested["go"].result.nodes_added > 0
    assert ingested["ruby"].result.nodes_added > 0

    # All five subgraphs actually landed, each under its own project root.
    assert graph.query("MATCH (c:Class {name:'Widget'}) RETURN c").result_set != []
    assert graph.query("MATCH (p:Procedure {id:'plsql://MixedRepo.package.hr.procedure.hire'}) RETURN p").result_set != []
    assert graph.query("MATCH (m:Module {name:'app.ts'}) RETURN m").result_set != []
    assert graph.query("MATCH (p:Package {name:'main'}) RETURN p").result_set != []
    assert graph.query("MATCH (f:Function {name:'hi'}) RETURN f").result_set != []  # the ruby method

    # The Blazor (.razor) file is reported as detected-but-unsupported, not silently ignored
    # (ruby, .kt, .swift, .sh are now first-class -- .razor has no ingestor).
    unsupported = {u["language"] for u in report.unsupported_detected}
    assert "blazor" in unsupported


def test_report_totals_sum_the_per_language_deltas(graph, tmp_path):
    root = tmp_path / "Repo"
    _make_repo(root, {"src/Widget.cs": _WIDGET_CS, "db/hr.pkb": _HR_PKB})

    report = ingest.ingest_repository(GraphWriter(graph), str(root), cache_root=tmp_path / "cache")

    totals = report.to_dict()["totals"]
    expected = sum(r.result.nodes_added for r in report.languages if r.result is not None)
    assert totals["nodes_added"] == expected
    assert totals["nodes_added"] > 0


def test_repo_with_no_supported_files_is_a_clean_noop(graph, tmp_path):
    root = tmp_path / "NotesOnly"
    _make_repo(root, {"notes/todo.txt": "later", "LICENSE": "MIT"})

    report = ingest.ingest_repository(GraphWriter(graph), str(root), cache_root=tmp_path / "cache")

    assert [r for r in report.languages if r.result is not None] == []
    assert report.to_dict()["languages_ingested"] == []


def test_docs_only_repo_ingests_its_documents(graph, tmp_path):
    root = tmp_path / "DocsOnly"
    _make_repo(root, {"README.md": "# docs", "notes/todo.txt": "later"})

    report = ingest.ingest_repository(GraphWriter(graph), str(root), cache_root=tmp_path / "cache")

    assert report.to_dict()["languages_ingested"] == ["docs"]
    assert graph.query("MATCH (s:Section) RETURN s.name").result_set == [["docs"]]


def test_resyncing_the_same_commit_is_a_zero_delta_noop(graph, tmp_path):
    root = tmp_path / "Repo"
    _make_repo(root, {"src/Widget.cs": _WIDGET_CS, "db/hr.pkb": _HR_PKB})
    cache = tmp_path / "cache"

    ingest.ingest_repository(GraphWriter(graph), str(root), cache_root=cache)
    again = ingest.ingest_repository(GraphWriter(graph), str(root), cache_root=cache)

    assert again.to_dict()["totals"] == {
        "nodes_added": 0,
        "nodes_updated": 0,
        "nodes_removed": 0,
        "edges_added": 0,
        "edges_updated": 0,
        "edges_removed": 0,
    }


def test_bad_ref_raises_valueerror(graph, tmp_path):
    root = tmp_path / "Repo"
    _make_repo(root, {"db/hr.pkb": _HR_PKB})

    with pytest.raises(ValueError, match="does not match"):
        ingest.ingest_repository(
            GraphWriter(graph), str(root), ref="no-such-branch", cache_root=tmp_path / "cache"
        )


# --- ingest_directory: the same pipeline over a plain local directory (no git) ---


def test_ingest_directory_ingests_every_supported_language(graph, tmp_path):
    root = tmp_path / "LocalWidgets"
    _make_dir(
        root,
        {
            "src/Widget.cs": _WIDGET_CS,
            "db/hr.pkb": _HR_PKB,
            "README.md": "# docs",
            "web/app.ts": "export function boot(): void {}",
            "cmd/main.go": "package main\nfunc main() {}",
            "legacy/old.rb": "def hi\nend\n",
            "ui/Counter.razor": "<h1>@count</h1>\n@code { int count = 0; }\n",
        },
    )

    report = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=tmp_path / "cache")

    assert report.project_name == "LocalWidgets"  # derived from the directory name
    assert report.repo_uri == str(root.resolve())  # the abspath is recorded as the source
    assert report.commit_sha  # a tree hash stands in for a commit sha
    ingested = {r.language: r for r in report.languages if r.result is not None}
    assert set(ingested) == {"csharp", "plsql", "typescript", "go", "ruby", "docs"}
    assert ingested["csharp"].result.nodes_added > 0
    assert ingested["plsql"].result.nodes_added > 0
    assert ingested["typescript"].result.nodes_added > 0
    assert ingested["go"].result.nodes_added > 0
    assert ingested["ruby"].result.nodes_added > 0

    # All five subgraphs actually landed, each under its own project root.
    assert graph.query("MATCH (c:Class {name:'Widget'}) RETURN c").result_set != []
    assert graph.query(
        "MATCH (p:Procedure {id:'plsql://LocalWidgets.package.hr.procedure.hire'}) RETURN p"
    ).result_set != []
    assert graph.query("MATCH (m:Module {name:'app.ts'}) RETURN m").result_set != []
    assert graph.query("MATCH (p:Package {name:'main'}) RETURN p").result_set != []
    assert graph.query("MATCH (f:Function {name:'hi'}) RETURN f").result_set != []  # the ruby method

    # The Blazor (.razor) file is reported as detected-but-unsupported, not silently ignored
    # (ruby, .kt, .swift, .sh are now first-class -- .razor has no ingestor).
    assert "blazor" in {u["language"] for u in report.unsupported_detected}


def test_reingesting_an_unchanged_directory_is_a_zero_delta_noop(graph, tmp_path):
    root = tmp_path / "LocalWidgets"
    _make_dir(root, {"src/Widget.cs": _WIDGET_CS, "db/hr.pkb": _HR_PKB})
    cache = tmp_path / "cache"

    first = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache)
    again = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache)

    assert first.commit_sha == again.commit_sha  # unchanged content -> same tree hash
    assert again.to_dict()["totals"] == {
        "nodes_added": 0,
        "nodes_updated": 0,
        "nodes_removed": 0,
        "edges_added": 0,
        "edges_updated": 0,
        "edges_removed": 0,
    }


def test_editing_a_file_reingests_with_a_precise_delta(graph, tmp_path):
    root = tmp_path / "LocalWidgets"
    _make_dir(root, {"src/Widget.cs": _WIDGET_CS, "db/hr.pkb": _HR_PKB})
    cache = tmp_path / "cache"

    first = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache)

    # Add a property to the C# class -> the tree hash changes and the class re-syncs.
    (root / "src" / "Widget.cs").write_text(
        "namespace Acme { public class Widget { public int Id { get; set; } public string Name { get; set; } } }"
    )
    second = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache)

    assert second.commit_sha != first.commit_sha
    assert second.to_dict()["totals"]["nodes_added"] > 0  # the new Name property


def test_a_sync_that_dies_mid_apply_is_healed_by_the_next_one(graph, tmp_path, monkeypatch):
    """End to end: the write of the edges fails (a timeout, a kill, an OOM). The next ingest of the
    SAME content must finish the job -- it used to find the commit already stamped, report a clean
    no-op, and leave the graph without its edges for good."""
    root = tmp_path / "app"
    _make_dir(root, {"svc.py": "def helper():\n    return 1\n\n\ndef run():\n    return helper()\n"})
    cache = tmp_path / "cache"

    def killed(self, edges):
        raise RuntimeError("killed mid-apply")

    with monkeypatch.context() as m:
        m.setattr(GraphWriter, "merge_edges", killed)
        broken = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")
    assert "killed mid-apply" in str(broken.to_dict())  # reported, not swallowed

    ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")

    assert graph.query(
        "MATCH (:Function {name: 'run'})-[r:CALLS]->(:Function {name: 'helper'}) RETURN count(r)"
    ).result_set == [[1]]


def test_a_failed_sync_is_healed_by_going_back_to_the_previous_content(graph, tmp_path, monkeypatch):
    """The sync to new content fails midway and the tree then goes BACK (a reset, a revert). The
    failed sync left NO stamp: had it kept the previous commit's, this re-ingest of the previous
    content would short-circuit over the half-applied change."""
    root = tmp_path / "app"
    v1 = "def helper():\n    return 1\n\n\ndef run():\n    return helper()\n"
    _make_dir(root, {"svc.py": v1})
    cache = tmp_path / "cache"
    ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")

    def killed(self, edges):
        raise RuntimeError("killed mid-apply")

    (root / "svc.py").write_text(v1 + "\n\ndef added():\n    return run()\n")
    with monkeypatch.context() as m:
        m.setattr(GraphWriter, "merge_edges", killed)
        ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")
    assert graph.query("MATCH (n:Function {name: 'added'}) RETURN count(n)").result_set == [[1]]  # half-applied

    (root / "svc.py").write_text(v1)
    ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")

    assert graph.query("MATCH (n:Function {name: 'added'}) RETURN count(n)").result_set == [[0]]


def test_ingest_directory_missing_path_raises_valueerror(graph, tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        ingest.ingest_directory(GraphWriter(graph), str(tmp_path / "nope"))


def test_ingest_directory_file_path_raises_valueerror(graph, tmp_path):
    a_file = tmp_path / "a.cs"
    a_file.write_text("x")

    with pytest.raises(ValueError, match="not a directory"):
        ingest.ingest_directory(GraphWriter(graph), str(a_file))


@pytest.mark.parametrize("as_git_worktree", [False, True])
def test_a_file_modified_between_walk_and_parse_does_not_poison_the_snapshot(
    graph, tmp_path, monkeypatch, as_git_worktree
):
    """Regression (#1184): `_walk()` hashes the tree into `tree_sha`, then `read_blob` reads the files
    to parse. If `a.py` changes on disk in between, the transient bytes (`def g`) must not be ingested
    under the snapshot hash of `def f` -- otherwise restoring `a.py` to `def f` and resyncing hits the
    `tree_sha` no-op check and keeps `g` in the graph."""
    from auryn.core.local_source import LocalDirectorySource

    root = tmp_path / "app"
    initial = {"__init__.py": "", "a.py": "def f():\n    return 1\n"}
    if as_git_worktree:
        _make_repo(root, initial)
    else:
        _make_dir(root, initial)
    cache = tmp_path / "cache"
    ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")
    assert graph.query("MATCH (n:Function {name: 'f'}) RETURN count(n)").result_set == [[1]]

    # Trigger a full-recompute resync (editing root `__init__.py` forces full recompute in a worktree too).
    (root / "__init__.py").write_text("# resync\n")
    real_read_blob = LocalDirectorySource.read_blob
    mutated = False

    def racing_read_blob(self, content_hash: str) -> bytes:
        nonlocal mutated
        if not mutated and self._by_hash.get(content_hash) == (root / "a.py").resolve():
            mutated = True
            (root / "a.py").write_text("def g():\n    return 2\n")
        return real_read_blob(self, content_hash)

    with monkeypatch.context() as m:
        m.setattr(LocalDirectorySource, "read_blob", racing_read_blob)
        mid = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")
    assert mutated
    assert any(r.error and "changed" in r.error for r in mid.languages)
    assert graph.query("MATCH (n:Function {name: 'g'}) RETURN count(n)").result_set == [[0]]

    # Restore `a.py` to `def f` (matching the `tree_sha` computed before the transient edit) and resync.
    (root / "a.py").write_text("def f():\n    return 1\n")
    settled = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")
    assert not any(r.error for r in settled.languages)
    assert graph.query("MATCH (n:Function {name: 'f'}) RETURN count(n)").result_set == [[1]]
    assert graph.query("MATCH (n:Function {name: 'g'}) RETURN count(n)").result_set == [[0]]


def test_a_file_modified_before_deep_upgrade_does_not_poison_the_snapshot(graph, tmp_path, monkeypatch):
    """Regression (#1184, deep upgrade): when the fast graph is already at `target_sha` (`depth='fast'`)
    and a `deep='inline'` pass upgrades it, `_jedi_sync_at` must verify file bytes through `read_blob`
    rather than re-reading `(workdir / rel).read_bytes()` unchecked and stamping `depth='deep'`."""
    from auryn.ingestors.python import git_sync as py_sync

    root = tmp_path / "app"
    _make_dir(root, {"a.py": "def f():\n    return 1\n"})
    cache = tmp_path / "cache"
    ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="off")

    real_jedi = py_sync._jedi_sync_at

    def racing_jedi(*args, **kwargs):
        (root / "a.py").write_text("def g():\n    return 2\n")
        return real_jedi(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(py_sync, "_jedi_sync_at", racing_jedi)
        mid = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="inline")
    assert any(r.deep_status == "error" and r.deep_error and "changed" in r.deep_error for r in mid.languages)
    assert graph.query("MATCH (n:Function {name: 'g'}) RETURN count(n)").result_set == [[0]]

    # Restore `a.py` and run the deep upgrade again: it must complete cleanly with `f` and no `g`.
    (root / "a.py").write_text("def f():\n    return 1\n")
    settled = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=cache, deep="inline")
    assert [r.deep_status for r in settled.languages if r.language == "python"] == ["inline"]
    assert graph.query("MATCH (n:Function {name: 'f'}) RETURN count(n)").result_set == [[1]]
    assert graph.query("MATCH (n:Function {name: 'g'}) RETURN count(n)").result_set == [[0]]


def test_a_snapshot_change_is_logged_as_one_line_not_a_traceback(caplog):
    """A file saved mid-sync (the save watcher's everyday case) aborts the phase with a one-line
    warning in the resync log -- it is expected, not a crash, so no traceback (#1193 review)."""
    import logging
    from types import SimpleNamespace

    from auryn.core.local_source import SnapshotChangedError

    def sync(*_args, **_kwargs):
        raise SnapshotChangedError("a.py changed during ingestion (expected 0123, got 4567)")

    with caplog.at_level(logging.WARNING, logger="auryn.ingest"):
        result, error = ingest._run_phase(None, None, "sha", SimpleNamespace(language="python"), sync, "fast",
                                          "uri", "p", None, None, None)
    assert result is None and error.startswith("SnapshotChangedError: a.py changed")
    [record] = [r for r in caplog.records if "a.py changed" in r.getMessage()]
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert "the next sync retries it" in record.getMessage()


def test_a_header_changed_during_detection_aborts_c_and_cpp_without_stamping(graph, tmp_path, monkeypatch):
    """C++ header routing reads every `.h` before the language phases. A header saved since the walk
    leaves its owner unknown: C (and C++) must report the snapshot change and stamp nothing, not raise
    out of the ingest or run a fileless cleanup (#1193 review)."""
    from auryn.core.local_source import SnapshotChangedError

    root = tmp_path / "app"
    _make_dir(root, {"a.c": "int f(void) { return 1; }\n", "a.h": "int f(void);\n"})
    w = GraphWriter(graph)
    ingest.ingest_directory(w, str(root), project_name="app", deep="off", auto_install=False)
    stamp = "MATCH (p:Project) WHERE p.id STARTS WITH 'c://' RETURN p.commit_sha"
    before = graph.query(stamp).result_set
    assert before and before[0][0]

    (root / "a.c").write_text("int f(void) { return 2; }\n")

    def changed(*_args, **_kwargs):
        raise SnapshotChangedError("a.h changed during ingestion (expected 0123, got 4567)")

    monkeypatch.setattr(ingest, "cpp_header_paths", changed)
    report = ingest.ingest_directory(w, str(root), project_name="app", deep="off", auto_install=False)
    [c] = [r for r in report.languages if r.language == "c"]
    assert c.result is None and c.error.startswith("SnapshotChangedError: a.h changed")
    assert graph.query(stamp).result_set == before


def test_a_file_saved_while_jedi_infers_stops_the_deep_delta_before_it_is_written(graph, tmp_path, monkeypatch):
    """Jedi's inference workers read the live tree, not the hash-checked `read_blob`. A file saved
    while they run must stop the deep pass before its delta is applied: no deep edges from the
    transient bytes and no `depth="deep"` stamp, so the next sync re-runs it (#1193 review)."""
    from auryn.ingestors.python import jedi_engine

    root = tmp_path / "app"
    _make_dir(root, {"a.py": "def f():\n    return 1\n", "b.py": "from a import f\n\ndef g():\n    return f()\n"})
    cache = tmp_path / "cache"
    w = GraphWriter(graph)
    ingest.ingest_directory(w, str(root), cache_root=cache, deep="off")
    calls = "MATCH ()-[r:CALLS]->() RETURN count(r)"
    before = graph.query(calls).result_set

    real_oracle = jedi_engine.build_precomputed_oracle

    def racing_oracle(*args, **kwargs):
        oracle = real_oracle(*args, **kwargs)
        (root / "b.py").write_text("def g():\n    return 2\n")  # saved after the workers read it
        return oracle

    monkeypatch.setattr(jedi_engine, "build_precomputed_oracle", racing_oracle)
    report = ingest.ingest_directory(w, str(root), cache_root=cache, deep="inline")
    [py] = [r for r in report.languages if r.language == "python"]
    assert py.deep_status == "error" and "b.py changed" in py.deep_error
    assert graph.query("MATCH (p:Project) WHERE p.id STARTS WITH 'python://' RETURN p.depth").result_set == [["fast"]]
    assert graph.query(calls).result_set == before
