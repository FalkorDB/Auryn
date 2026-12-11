"""Regression tests: one value the graph can't store must not take down the rest of an ingest.

Two layers:

* A file whose name isn't valid UTF-8 reaches Python as lone surrogates (os.fsdecode on Linux,
  GitPython's surrogateescape for any git tree). No graph string can hold one, so every id derived
  from the path was rejected -- and before that, LocalDirectorySource.tree_sha crashed the WHOLE
  ingest (every language, exit 1). Both sources now skip such a file once, with a warning.
* Any other row-level bad value (NaN, +/-inf, a map property, a lone surrogate from elsewhere) made
  FalkorDB reject the whole batched write, and so a whole language. GraphWriter._write_rows now
  splits a batch that hits a row-level error, the same way it splits a timed-out one (#857), and
  skips only the bad row, with a warning naming it.
"""

from __future__ import annotations

import logging
import math
import subprocess
import sys

import pytest
from auryn.core import graph_client as gc
from auryn.core import ingest
from auryn.core.git_source import GitRepoCache
from auryn.core.graph_client import GraphWriter
from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.core.local_source import LocalDirectorySource
from auryn.core.source_filter import is_storable_path

BAD = "bad\udcff.py"  # how Python sees the filename bytes b"bad\xff.py"


def _ids(graph, label: str) -> list[str]:
    return sorted(r[0] for r in graph.query(f"MATCH (n:{label}) RETURN n.id").result_set)


# ---------------------------------------------------------------------------------------------
# Non-UTF-8 filenames are skipped at the source
# ---------------------------------------------------------------------------------------------

def test_is_storable_path():
    assert is_storable_path("src/a.py")
    assert is_storable_path("src/naïve/日本.py")  # valid non-ASCII UTF-8 is fine
    assert not is_storable_path(f"src/{BAD}")


def test_local_walk_skips_non_utf8_name_before_reading_it(tmp_path, monkeypatch, caplog):
    # macOS/Windows can't create such a file, so feed the walk the path os.walk would give on Linux.
    # The bad path doesn't exist: skipping it before read_bytes is part of what is checked.
    (tmp_path / "good.py").write_text("x = 1\n")
    source = LocalDirectorySource(tmp_path)
    monkeypatch.setattr(source, "_iter_candidate_files", lambda: iter([tmp_path / "good.py", tmp_path / BAD]))
    with caplog.at_level(logging.WARNING):
        sha = source.tree_sha()  # used to raise UnicodeEncodeError and abort the whole ingest
    assert sha
    assert [rel for rel, _ in source._entries] == ["good.py"]
    assert "b'bad\\xff.py'" in caplog.text


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def _repo_with_non_utf8_file(tmp_path):
    """A git repo whose tree holds `good.py` and a file named b"bad\\xff.py". Built with plumbing,
    so it works on filesystems that refuse non-UTF-8 names (the file is never checked out)."""
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "good.py").write_text("def good():\n    return 1\n")
    _git(repo, "add", "good.py")
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"def bad():\n    return 2\n",
        check=True, capture_output=True,
    ).stdout.strip()
    # The name goes through stdin, not argv: Windows can't pass non-UTF-8 bytes as an argument.
    subprocess.run(
        ["git", "update-index", "--index-info"], cwd=repo, input=b"100644 " + blob + b"\tbad\xff.py\n",
        check=True, capture_output=True,
    )
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return repo


def test_git_source_skips_non_utf8_name(tmp_path, caplog):
    repo = _repo_with_non_utf8_file(tmp_path)
    cache = GitRepoCache(str(repo), tmp_path / "cache")
    cache.fetch()
    sha = _git(repo, "rev-parse", "HEAD").decode().strip()
    with caplog.at_level(logging.WARNING):
        files = cache.list_files(sha, ".py", set())
    assert [path for path, _ in files] == ["good.py"]
    assert "b'bad\\xff.py'" in caplog.text


def test_git_materialize_leaves_out_non_utf8_name(tmp_path, caplog):
    # Deep passes read the materialized tree: the bad name must not reach it (and macOS/Windows
    # can't even create it, so extracting it used to fail the deep pass there).
    repo = _repo_with_non_utf8_file(tmp_path)
    cache = GitRepoCache(str(repo), tmp_path / "cache")
    cache.fetch()
    sha = _git(repo, "rev-parse", "HEAD").decode().strip()
    with caplog.at_level(logging.WARNING), cache.working_tree(sha) as tree:
        assert sorted(p.name for p in tree.iterdir()) == ["good.py"]
    assert "b'bad\\xff.py'" in caplog.text  # logged here too, not dropped silently


def test_skip_warning_never_raises_on_any_lone_surrogate(caplog):
    from auryn.core.source_filter import log_skipped_unstorable

    with caplog.at_level(logging.WARNING):
        log_skipped_unstorable(["a\udcff.py", "b\ud800.py"])  # \ud800: outside surrogateescape's range
    assert "b'a\\xff.py'" in caplog.text and "ud800" in caplog.text


def test_change_set_leaves_out_non_utf8_names():
    # Under core.quotePath=false git prints such a name raw, so it reaches the incremental change set
    # as surrogates; it must drop out there as it does from the full listing. A rename with one bad
    # side degrades to an add/delete of the storable side.
    from auryn.core.git_source import parse_name_status

    # `git diff --name-status -z`: STATUS\0path\0, or STATUS\0old\0new\0 for a rename/copy.
    out = "\0".join([
        "M", "good.py", "M", "café.py", "A", BAD, "D", BAD, "M", BAD,
        "R100", "old.py", BAD, "R100", BAD, "new.py", "R090", "a.py", "b.py", "C100", "a.py", "copy.py",
    ]) + "\0"
    assert parse_name_status(out, ".py") == {
        "modified": ["good.py", "café.py"], "added": ["new.py", "copy.py"], "deleted": ["old.py"],
        "renamed": [("a.py", "b.py")],
    }


def test_incremental_resync_survives_adding_a_non_utf8_file(graph, tmp_path, monkeypatch):
    # End to end on the git source, through a diff-driven ingestor (TypeScript): a later commit adds
    # a bad file -- raw in `git diff` under core.quotePath=false -- next to a valid change, which must
    # still land. Set via the environment so the bare cache clone the diff runs in sees it too.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.quotePath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    diffs = _spy_diffs(monkeypatch)
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "good.ts").write_text("export function good(): number { return 1; }\n")
    _git(repo, "add", "good.ts")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    writer = GraphWriter(graph)
    kw = {"project_name": "p", "cache_root": tmp_path / "cache", "deep": "off", "embed": "off"}
    ingest.ingest_repository(writer, str(repo), **kw)

    (repo / "good.ts").write_text("export function good(): number { return 1; }\nexport function good2(): number { return 2; }\n")
    _git(repo, "add", "good.ts")
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"export const x = 1;\n",
                          check=True, capture_output=True).stdout.strip()
    subprocess.run(["git", "update-index", "--index-info"], cwd=repo,
                   input=b"100644 " + blob + b"\tbad\xfe.ts\n", check=True, capture_output=True)
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "good2 + a bad file")
    report = ingest.ingest_repository(writer, str(repo), **kw)
    ts = next(lang for lang in report.languages if lang.language == "typescript")
    assert ts.error is None
    assert any("good2" in i for i in _ids(graph, "Function"))
    # ... and it went through the incremental diff (not a full-resync fallback), minus the bad name.
    assert {"modified": ["good.ts"], "added": [], "deleted": [], "renamed": []} in diffs


def _spy_diffs(monkeypatch) -> list:
    """Record every change set GitRepoCache.diff_changed_files returns."""
    seen: list = []
    real = GitRepoCache.diff_changed_files

    def spy(self, old_sha, new_sha, suffix):
        result = real(self, old_sha, new_sha, suffix)
        seen.append(result)
        return result

    monkeypatch.setattr(GitRepoCache, "diff_changed_files", spy)
    return seen


def _functions(graph) -> list[str]:
    return sorted(r[0] for r in graph.query("MATCH (n:Function) RETURN n.name").result_set)


def test_incremental_resync_sees_edits_to_a_non_ascii_filename(graph, tmp_path, monkeypatch):
    # Without `-z`, git's default core.quotePath printed `café.ts` as `"caf\\303\\251.ts"`, which
    # failed the suffix match: edits to any non-ASCII-named file were silently never resynced.
    diffs = _spy_diffs(monkeypatch)
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "café.ts").write_text("export function one(): number { return 1; }\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "1")
    writer = GraphWriter(graph)
    kw = {"project_name": "p", "cache_root": tmp_path / "cache", "deep": "off", "embed": "off"}
    ingest.ingest_repository(writer, str(repo), **kw)
    (repo / "café.ts").write_text("export function one(): number { return 1; }\nexport function two(): number { return 2; }\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "2")
    ingest.ingest_repository(writer, str(repo), **kw)
    assert {"modified": ["café.ts"], "added": [], "deleted": [], "renamed": []} in diffs
    assert _functions(graph) == ["one", "two"]


def test_working_tree_change_set_sees_non_ascii_names(tmp_path):
    # The working-tree source (`ingest dir` on a git checkout): a modified tracked file and a new
    # untracked one, both with non-ASCII names.
    from auryn.core.local_source import WorkingTreeSource

    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "café.ts").write_text("export const a = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "1")
    base = _git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "café.ts").write_text("export const a = 2;\n")
    (repo / "naïve.ts").write_text("export const b = 1;\n")
    changes = WorkingTreeSource(repo).changed_since(base, ".ts")
    assert changes["modified"] == ["café.ts"]
    assert changes["added"] == ["naïve.ts"]


def test_ingest_repository_with_non_utf8_file_keeps_the_rest(graph, tmp_path):
    # End to end, on every platform: the bad file used to fail the whole language.
    repo = _repo_with_non_utf8_file(tmp_path)
    report = ingest.ingest_repository(
        GraphWriter(graph), str(repo), project_name="p", cache_root=tmp_path / "cache", deep="off", embed="off",
    )
    py = next(lang for lang in report.languages if lang.language == "python")
    assert py.error is None
    assert any(i.endswith("good()") or ".good" in i for i in _ids(graph, "Function"))


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux filesystems accept non-UTF-8 filenames")
def test_ingest_directory_with_non_utf8_file_on_disk(graph, tmp_path):
    # The original crash: a real file with a non-UTF-8 name in a plain directory.
    root = tmp_path / "proj"
    root.mkdir()
    (root / "good.py").write_text("def good():\n    return 1\n")
    with open(bytes(root) + b"/bad\xff.py", "wb") as f:
        f.write(b"def bad():\n    return 2\n")
    report = ingest.ingest_directory(GraphWriter(graph), str(root), cache_root=tmp_path / "cache", deep="off")
    py = next(lang for lang in report.languages if lang.language == "python")
    assert py.error is None
    assert any(".good" in i or i.endswith("good()") for i in _ids(graph, "Function"))


# ---------------------------------------------------------------------------------------------
# A bad row is isolated and skipped; the rest of its batch is written
# ---------------------------------------------------------------------------------------------

_BAD_VALUES = {
    "nan": float("nan"),
    "inf": math.inf,
    "neg_inf": -math.inf,
    "surrogate": "x\udcffy",
}


@pytest.mark.parametrize("name", list(_BAD_VALUES))
def test_merge_nodes_skips_only_the_bad_row(graph, caplog, name):
    writer = GraphWriter(graph)
    nodes = [GraphNode("Function", {"id": f"ok{i}"}, {"v": "clean"}) for i in range(5)]
    nodes.insert(2, GraphNode("Function", {"id": "bad"}, {"v": _BAD_VALUES[name]}))
    with caplog.at_level(logging.WARNING):
        writer.merge_nodes(nodes)
    assert _ids(graph, "Function") == [f"ok{i}" for i in range(5)]
    assert "skipped a row the graph can't store (id 'bad')" in caplog.text


def test_merge_nodes_skips_a_surrogate_key(graph, caplog):
    writer = GraphWriter(graph)
    with caplog.at_level(logging.WARNING):
        writer.merge_nodes([GraphNode("Function", {"id": "a"}, {}), GraphNode("Function", {"id": "b\udcff"}, {})])
    assert _ids(graph, "Function") == ["a"]
    assert "UnicodeEncodeError" in caplog.text


def test_merge_edges_and_deletes_skip_only_the_bad_row(graph, caplog):
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Class", {"id": i}, {}) for i in ("a", "b", "c")])
    with caplog.at_level(logging.WARNING):
        writer.merge_edges([
            GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "b"}, {"note": "ok"}),
            GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "c"}, {"note": math.nan}),
            GraphEdge("EXTENDS", "Class", {"id": "b"}, "Class", {"id": "c"}, {"note": "ok"}),
        ])
    rows = graph.query("MATCH (a)-[:EXTENDS]->(b) RETURN a.id, b.id ORDER BY a.id, b.id").result_set
    assert rows == [["a", "b"], ["b", "c"]]
    assert "'a' -> 'c'" in caplog.text
    assert "missing endpoint" not in caplog.text  # the skipped row is not blamed on its endpoints
    writer.delete_nodes([("Class", {"id": "x\udcff"}), ("Class", {"id": "c"})])
    writer.delete_edges([("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "y\udcff"}),
                         ("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "b"})])
    assert _ids(graph, "Class") == ["a", "b"]
    assert graph.query("MATCH ()-[r:EXTENDS]->() RETURN count(r)").result_set == [[0]]


def test_skipped_row_and_missing_endpoint_are_each_reported(graph, caplog):
    # In one batch: a row skipped as unstorable (own warning) and an edge whose endpoint really is
    # missing (still reported as such, counted once).
    writer = GraphWriter(graph)
    writer.merge_nodes([GraphNode("Class", {"id": i}, {}) for i in ("a", "b")])
    with caplog.at_level(logging.WARNING):
        writer.merge_edges([
            GraphEdge("EXTENDS", "Class", {"id": "a"}, "Class", {"id": "b"}, {"note": math.nan}),
            GraphEdge("EXTENDS", "Class", {"id": "b"}, "Class", {"id": "gone"}, {}),
            GraphEdge("EXTENDS", "Class", {"id": "b"}, "Class", {"id": "a"}, {}),
        ])
    assert "skipped a row the graph can't store (id 'a' -> 'b')" in caplog.text
    assert "1 of 3 EXTENDS edges (Class -> Class) had a missing endpoint" in caplog.text
    rows = writer._write_rows_counted(
        "UNWIND $rows AS row MERGE (n:Function {id: row.id}) SET n.v = row.v RETURN count(n)",
        [{"id": "x", "v": 1}, {"id": "y", "v": math.inf}, {"id": "z", "v": 2}],
    )
    assert rows == (2, 1)  # (written, skipped) for this call alone


def test_isolating_one_bad_row_costs_a_logarithmic_number_of_queries(graph, monkeypatch):
    # No extra work unless a batch already failed, and then ~2 queries per halving -- not one per row.
    writer = GraphWriter(graph)
    calls = []
    real = writer._write
    monkeypatch.setattr(writer, "_write", lambda *a, **k: calls.append(1) or real(*a, **k))
    nodes = [GraphNode("Function", {"id": f"n{i}"}, {"v": i}) for i in range(1024)]
    writer.merge_nodes(nodes)
    assert len(calls) == 1
    calls.clear()
    nodes[700] = GraphNode("Function", {"id": "n700"}, {"v": math.nan})
    writer.merge_nodes(nodes)
    assert len(calls) <= 2 * 10 + 1  # log2(1024) = 10
    assert graph.query("MATCH (n:Function) RETURN count(n)").result_set == [[1024]]  # n700 from the 1st write


def test_row_label_names_edges_without_an_id_key():
    row = {"from_key": {"name": "a"}, "to_key": {"name": "b"}, "plain": {}}
    assert gc._row_label(row) == "{'name': 'a'} -> {'name': 'b'}"
    assert gc._row_label({"key": {"id": "n"}}) == "'n'"


def test_row_level_errors_are_recognised_across_falkordb_versions():
    # The params-header parse failure is worded differently across FalkorDB versions; each fails the
    # batch before anything is written, so each is safe to isolate. Anything else is not.
    row_level = [
        "Failed to parse query parameter 'rows' value",   # 4.x
        "Failed to parse the value of parameter 'rows'",  # 6.x
        "Invalid parameter expression.",                  # 6.x
    ]
    for msg in row_level:
        assert gc._is_row_level_error(gc.ResponseError(msg)), msg
    assert gc._is_row_level_error(UnicodeEncodeError("utf-8", "x\udcff", 1, 2, "surrogates not allowed"))
    for msg in ("Query timed out", "Property values can only be of primitive types", "Unknown function 'f'"):
        assert not gc._is_row_level_error(gc.ResponseError(msg)), msg


def test_a_map_property_still_fails_loudly(graph):
    # Not a data problem but an ingestor bug (properties are primitives/lists), raised while the query
    # runs -- and an older FalkorDB's rollback of it isn't clean -- so it is not isolated and skipped.
    writer = GraphWriter(graph)
    with pytest.raises(gc.ResponseError, match="primitive types"):
        writer.merge_nodes([GraphNode("Function", {"id": "a"}, {}), GraphNode("Function", {"id": "b"}, {"v": {"k": 1}})])


def test_a_query_level_error_is_still_raised_without_splitting(graph, monkeypatch):
    writer = GraphWriter(graph)
    calls = []
    real = writer._write
    monkeypatch.setattr(writer, "_write", lambda *a, **k: calls.append(1) or real(*a, **k))
    with pytest.raises(gc.ResponseError):
        writer._write_rows("UNWIND $rows AS row MERGE (n:Function {id: row.id}) RETURN nosuchfn(n)",
                           [{"id": str(i)} for i in range(8)])
    assert len(calls) == 1
