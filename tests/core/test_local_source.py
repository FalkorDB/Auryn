"""Unit tests for LocalDirectorySource -- the directory-backed stand-in that lets the
git ingestion pipeline run over a plain folder. Pure filesystem, no graph/git needed.
It must present the same list_files/read_blob/working_tree surface as GitRepoCache so
core/ingest.py can treat the two interchangeably. (The one WorkingTreeSource test at the
end does build a real git repo: its change detection is `git diff`.)
"""

from __future__ import annotations

import hashlib

import git
import pytest

from auryn.core.local_source import LocalDirectorySource, WorkingTreeSource

_SHA = "deadbeef"  # the `sha` arg is ignored by a directory source -- any value works


def _build(root, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())


def test_list_files_filters_by_suffix(tmp_path):
    _build(tmp_path, {"a/Widget.cs": "x", "b/Other.cs": "y", "notes.txt": "z"})
    source = LocalDirectorySource(tmp_path)

    cs = source.list_files(_SHA, ".cs", set())

    assert {rel for rel, _ in cs} == {"a/Widget.cs", "b/Other.cs"}
    # Paths are relative-posix, matching GitRepoCache.list_files.
    assert all("/" in rel or not rel.startswith("/") for rel, _ in cs)


def test_list_files_excludes_named_dirs(tmp_path):
    _build(tmp_path, {"src/A.cs": "x", "obj/Generated.cs": "y", "bin/B.cs": "z"})
    source = LocalDirectorySource(tmp_path)

    cs = source.list_files(_SHA, ".cs", {"bin", "obj"})

    assert {rel for rel, _ in cs} == {"src/A.cs"}


def test_cmake_dependencies_are_skipped_unless_opted_in(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("AURYN_INCLUDE_GENERATED", raising=False)
    legacy = "deps/RediSearch/bin/linux-x64-release/search-community/_deps/boost-src/legacy.py"
    _build(tmp_path, {"src/app.py": "pass\n", legacy: "print 'Python 2'\n"})
    with caplog.at_level("INFO", logger="auryn.core.local_source"):
        source = LocalDirectorySource(tmp_path)
        assert {rel for rel, _ in source.list_files(_SHA, ".py", set())} == {"src/app.py"}
    assert legacy in caplog.text
    assert "vendored dir" in caplog.text
    before = source.tree_sha()
    (tmp_path / legacy).write_bytes("print 'changed dependency'\n".encode())
    assert LocalDirectorySource(tmp_path).tree_sha() == before

    monkeypatch.setenv("AURYN_INCLUDE_GENERATED", "1")
    assert {rel for rel, _ in LocalDirectorySource(tmp_path).list_files(_SHA, ".py", set())} == {
        "src/app.py", legacy,
    }


def test_git_internals_are_never_listed(tmp_path):
    _build(tmp_path, {"src/A.cs": "x", ".git/objects/ab/cd.cs": "junk", ".git/config": "[core]"})
    source = LocalDirectorySource(tmp_path)

    assert {rel for rel, _ in source.list_files(_SHA, ".cs", set())} == {"src/A.cs"}
    # Nothing under .git leaks into any listing.
    assert source.list_files(_SHA, "config", set()) == []


def test_auryn_own_folder_is_never_listed_or_hashed(tmp_path):
    """Regression: `auryn quickstart PATH` keeps its graph in `PATH/.auryn/graph.db`, which used to
    be part of `tree_sha` -- every run rewrote it, so reopening an unchanged directory rebuilt the
    whole graph instead of taking the no-op path."""
    _build(tmp_path, {"src/app.py": "pass\n"})
    before = LocalDirectorySource(tmp_path).tree_sha()

    _build(tmp_path, {".auryn/graph.db": "first", ".auryn/graph.db.settings": "dir ."})
    source = LocalDirectorySource(tmp_path)
    assert source.tree_sha() == before
    # the bytes as written (Windows text mode writes \r\n)
    written = (tmp_path / "src" / "app.py").read_bytes()
    assert source.list_files(_SHA, "", set()) == [("src/app.py", hashlib.sha256(written).hexdigest())]

    (tmp_path / ".auryn" / "graph.db").write_bytes("rewritten by the next run".encode())
    assert LocalDirectorySource(tmp_path).tree_sha() == before


def test_a_nested_auryn_folder_is_the_users_and_is_listed_and_hashed(tmp_path):
    """Only the root `.auryn/` is Auryn's; `sub/.auryn/task.py` is user source and stays listed."""
    _build(tmp_path, {"src/app.py": "pass\n"})
    before = LocalDirectorySource(tmp_path).tree_sha()

    _build(tmp_path, {"sub/.auryn/task.py": "x = 1\n"})
    source = LocalDirectorySource(tmp_path)
    assert source.tree_sha() != before
    assert [p for p, _ in source.list_files(_SHA, ".py", set())] == ["src/app.py", "sub/.auryn/task.py"]


def test_content_hash_is_the_blob_key_and_read_blob_round_trips(tmp_path):
    _build(tmp_path, {"src/A.cs": "class A {}"})
    source = LocalDirectorySource(tmp_path)

    (rel, content_hash), = source.list_files(_SHA, ".cs", set())
    assert content_hash == hashlib.sha256(b"class A {}").hexdigest()
    assert source.read_blob(content_hash) == b"class A {}"


def test_identical_content_shares_one_key(tmp_path):
    _build(tmp_path, {"a/Dup.cs": "same", "b/Dup.cs": "same"})
    source = LocalDirectorySource(tmp_path)

    hashes = {content_hash for _, content_hash in source.list_files(_SHA, ".cs", set())}
    assert len(hashes) == 1  # same bytes -> same blob sha, exactly like git
    assert source.read_blob(next(iter(hashes))) == b"same"


def test_read_blob_unknown_hash_raises(tmp_path):
    _build(tmp_path, {"a.cs": "x"})
    source = LocalDirectorySource(tmp_path)

    try:
        source.read_blob("0" * 64)
    except KeyError:
        pass
    else:  # pragma: no cover - guard
        raise AssertionError("expected KeyError for an unknown content hash")


def test_read_blob_rejects_bytes_that_changed_after_walk(tmp_path):
    """If a file changes on disk after `_walk()` hashed it, `read_blob` must refuse the new bytes
    rather than return content that disagrees with `content_hash` and `tree_sha` (#1184)."""
    _build(tmp_path, {"a.py": "def f():\n    return 1\n"})
    source = LocalDirectorySource(tmp_path)
    (_, content_hash), = source.list_files(_SHA, ".py", set())

    (tmp_path / "a.py").write_bytes("def g():\n    return 2\n".encode())

    with pytest.raises(RuntimeError, match="a.py.*changed"):
        source.read_blob(content_hash)


def test_read_blob_of_a_file_deleted_after_walk_is_a_snapshot_change(tmp_path):
    from auryn.core.local_source import SnapshotChangedError

    _build(tmp_path, {"a.py": "x = 1\n"})
    source = LocalDirectorySource(tmp_path)
    (_, content_hash), = source.list_files(_SHA, ".py", set())
    (tmp_path / "a.py").unlink()

    with pytest.raises(SnapshotChangedError, match="a.py was removed"):
        source.read_blob(content_hash)


def test_read_blob_or_skip_skips_an_unreadable_file_but_never_a_changed_one(tmp_path):
    """The shared tolerant read: an unreadable file is left out (None), but a file that changed under
    the run propagates, so the caller's phase aborts before it stamps the snapshot."""
    from auryn.core.local_source import SnapshotChangedError, read_blob_or_skip

    _build(tmp_path, {"a.py": "x = 1\n"})
    source = LocalDirectorySource(tmp_path)
    (_, content_hash), = source.list_files(_SHA, ".py", set())

    assert read_blob_or_skip(source, content_hash, "a.py") == b"x = 1\n"
    assert read_blob_or_skip(source, "0" * 64, "gone.py") is None  # unknown hash: KeyError -> skipped
    (tmp_path / "a.py").write_bytes("x = 2\n".encode())
    with pytest.raises(SnapshotChangedError):
        read_blob_or_skip(source, content_hash, "a.py")


def test_verify_snapshot_rechecks_the_live_tree_a_deep_engine_read(tmp_path):
    """A deep engine reads the live tree, not `read_blob`: a file saved during the pass (any snapshot
    file, not only the language's own) must stop it before its delta is written; a git source has
    nothing to re-check."""
    from auryn.core.deep_sync import verify_snapshot
    from auryn.core.local_source import SnapshotChangedError

    _build(tmp_path, {"a.py": "x = 1\n", "README": "r"})
    source = LocalDirectorySource(tmp_path)
    source.tree_sha()
    verify_snapshot(source)  # unchanged: passes

    (tmp_path / "README").write_bytes("edited".encode())
    with pytest.raises(SnapshotChangedError, match="README changed"):
        verify_snapshot(source)
    (tmp_path / "README").unlink()
    with pytest.raises(SnapshotChangedError, match="README was removed"):
        verify_snapshot(source)

    verify_snapshot(object())  # a git source (no verify_snapshot): nothing to check


def test_no_catch_all_swallows_a_source_read():
    """Guard: a `read_blob(...)` inside a `try` whose handlers catch `Exception` (or everything) would
    swallow a SnapshotChangedError and let the run stamp a snapshot missing that file. Tolerant reads
    go through `read_blob_or_skip`, which lets it propagate (#1193)."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "packages"
    offenders = []
    for path in root.glob("*/src/**/*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            broad = False
            for h in node.handlers:
                names = [h.type] if not isinstance(h.type, ast.Tuple) else list(h.type.elts)
                if any(isinstance(n, ast.Name) and n.id == "SnapshotChangedError" for n in names if n):
                    break  # re-raised (or handled) before any broad handler
                if h.type is None or any(isinstance(n, ast.Name) and n.id in ("Exception", "BaseException")
                                         for n in names):
                    broad = True
                    break
            if not broad:
                continue
            for stmt in node.body:
                for sub in ast.walk(stmt):
                    if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "read_blob"):
                        offenders.append(f"{path.relative_to(root)}:{sub.lineno}")
    assert offenders == [], f"read_blob inside a catch-all (use read_blob_or_skip): {offenders}"


def test_working_tree_yields_the_directory_itself(tmp_path):
    _build(tmp_path, {"src/A.cs": "x"})
    source = LocalDirectorySource(tmp_path)

    with source.working_tree(_SHA) as workdir:
        assert workdir == tmp_path.resolve()
        assert (workdir / "src" / "A.cs").read_text() == "x"


def test_tree_sha_is_stable_across_instances(tmp_path):
    _build(tmp_path, {"a.cs": "x", "b/c.cs": "y"})

    first = LocalDirectorySource(tmp_path).tree_sha()
    second = LocalDirectorySource(tmp_path).tree_sha()
    assert first == second


def test_tree_sha_changes_when_file_content_changes(tmp_path):
    _build(tmp_path, {"a.cs": "x"})
    before = LocalDirectorySource(tmp_path).tree_sha()

    (tmp_path / "a.cs").write_bytes("changed".encode())
    after = LocalDirectorySource(tmp_path).tree_sha()

    assert before != after


def test_tree_sha_changes_when_a_file_is_added_or_removed(tmp_path):
    _build(tmp_path, {"a.cs": "x"})
    base = LocalDirectorySource(tmp_path).tree_sha()

    (tmp_path / "b.cs").write_bytes("y".encode())
    with_added = LocalDirectorySource(tmp_path).tree_sha()
    assert with_added != base

    (tmp_path / "b.cs").unlink()
    back = LocalDirectorySource(tmp_path).tree_sha()
    assert back == base  # removing the addition restores the original tree hash


def test_tree_sha_changes_when_a_file_is_renamed(tmp_path):
    _build(tmp_path, {"a.cs": "x"})
    before = LocalDirectorySource(tmp_path).tree_sha()

    (tmp_path / "a.cs").rename(tmp_path / "renamed.cs")
    after = LocalDirectorySource(tmp_path).tree_sha()

    # Same bytes, different path -> the tree changed (path is part of the hash), even
    # though the individual blob key for that content is unchanged.
    assert before != after


# -- WorkingTreeSource.head / .changed_since (a real git working tree) -------------------------


def test_head_is_none_only_while_there_is_no_commit(tmp_path):
    """A new repository has no commit to name. A branch or a repository git can't read is still an
    error: taking it for one with no commit would hide what is wrong with it."""
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root))
    assert WorkingTreeSource(root).head() is None

    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    _build(root, {"a.py": "x = 1\n"})
    repo.index.add(["a.py"])
    commit = repo.index.commit("first commit").hexsha
    assert WorkingTreeSource(root).head() == commit

    (root / ".git" / repo.head.reference.path).write_bytes(repo.head.commit.tree.hexsha.encode() + b"\n")  # a tree
    with pytest.raises(ValueError, match="not a commit"):
        WorkingTreeSource(root).head()

    (root / ".git" / repo.head.reference.path).write_text("not a commit id\n")  # a damaged branch
    with pytest.raises(git.GitCommandError):
        WorkingTreeSource(root).head()

    with repo.config_writer() as cw:
        cw.set_value("core", "repositoryformatversion", "99")  # a format no git knows
    with pytest.raises(git.GitCommandError):
        WorkingTreeSource(root).head()


def test_changed_since_never_runs_the_base_commit_as_an_option(tmp_path):
    """`base_commit` is the commit read back from the graph: a value there that starts with `-`
    must fail as a bad revision (-> the caller's full-resync fallback), not run as a git option."""
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root))
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    _build(root, {"a.py": "x = 1\n"})
    repo.index.add(["a.py"])
    repo.index.commit("first commit")
    (root / "a.py").write_bytes("x = 2\n".encode())

    victim = tmp_path / "victim.txt"
    with pytest.raises(git.GitCommandError):
        WorkingTreeSource(root).changed_since(f"--output={victim}", ".py")
    assert not victim.exists()
    assert WorkingTreeSource(root).changed_since(repo.head.commit.hexsha, ".py")["modified"] == ["a.py"]


def test_working_tree_hash_ignores_an_untracked_auryn_folder(tmp_path):
    """`git ls-files --others` lists an untracked `.auryn/` that the repository doesn't gitignore --
    the graph file of `auryn quickstart` -- so it must be skipped like `.git`, or each run's rewrite
    of the graph changes the hash the next run compares against."""
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root))
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    _build(root, {"a.py": "x = 1\n"})
    repo.index.add(["a.py"])
    repo.index.commit("first commit")
    before = WorkingTreeSource(root).tree_sha()

    _build(root, {".auryn/graph.db": "first"})
    assert ".auryn/graph.db" in repo.git.ls_files("--others", "--exclude-standard")
    assert WorkingTreeSource(root).tree_sha() == before

    (root / ".auryn" / "graph.db").write_bytes("rewritten by the next run".encode())
    assert WorkingTreeSource(root).tree_sha() == before

    # A nested `.auryn/` is the user's, not Auryn's: it stays in the working set and the hash.
    _build(root, {"sub/.auryn/task.py": "x = 2\n"})
    nested = WorkingTreeSource(root)
    assert nested.tree_sha() != before
    assert "sub/.auryn/task.py" in [p for p, _ in nested.list_files(_SHA, ".py", set())]


def test_changed_since_leaves_out_the_root_auryn_folder(tmp_path):
    """The listing never includes the root `.auryn/`, so `changed_since` must not report its files
    either -- tracked (modified, deleted, renamed in or out) or untracked -- or the incremental
    engine would act on paths the graph never had. A nested `sub/.auryn/` is the user's and is
    reported like any other path."""
    root = tmp_path / "repo"
    repo = git.Repo.init(str(root))
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    _build(root, {"a.py": "x = 1\n", ".auryn/tracked.py": "t = 1\n", ".auryn/gone.py": "g = 1\n",
                  ".auryn/moved.py": "m = 1\n", "out.py": "o = 1\n"})
    repo.index.add(["a.py", ".auryn/tracked.py", ".auryn/gone.py", ".auryn/moved.py", "out.py"])
    repo.index.commit("first commit")
    base = repo.head.commit.hexsha

    (root / ".auryn" / "tracked.py").write_bytes("t = 2\n".encode())
    (root / ".auryn" / "gone.py").unlink()
    repo.git.mv(".auryn/moved.py", "moved.py")  # a rename out of .auryn/ is an add
    repo.git.mv("out.py", ".auryn/out.py")  # a rename into .auryn/ is a delete
    _build(root, {".auryn/untracked.py": "u = 1\n", "sub/.auryn/task.py": "s = 1\n"})

    changes = WorkingTreeSource(root).changed_since(base, ".py")

    assert changes["modified"] == []
    assert changes["renamed"] == []
    assert sorted(changes["added"]) == ["moved.py", "sub/.auryn/task.py"]
    assert changes["deleted"] == ["out.py"]


def _symlink(link, target) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):  # Windows without the symlink privilege
        pytest.skip("this system can't create symlinks")


def test_a_symlink_to_a_file_outside_the_directory_is_never_listed_or_read(tmp_path):
    """A repo's `notes.md` that links to a file elsewhere on the machine would put that file's text in the
    graph as the repo's: it is skipped. A link to a file inside the directory reads as before."""
    root, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    _build(root, {"docs/index.md": "# Index\n"})
    _build(elsewhere, {"private.txt": "not the repo's\n"})
    _symlink(root / "notes.md", elsewhere / "private.txt")
    _symlink(root / "README.md", root / "docs/index.md")
    _symlink(root / "rel.md", "../elsewhere/private.txt")
    source = LocalDirectorySource(root)

    listed = dict(source.list_files(_SHA, ".md", set()))

    assert set(listed) == {"docs/index.md", "README.md"}
    assert source.read_blob(listed["README.md"]) == (root / "docs/index.md").read_bytes()


def test_a_committed_symlink_out_of_the_working_tree_is_never_listed(tmp_path):
    root, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    _build(root, {"docs/index.md": "# Index\n"})
    _build(elsewhere, {"private.txt": "not the repo's\n"})
    _symlink(root / "notes.md", elsewhere / "private.txt")
    repo = git.Repo.init(str(root))
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    repo.git.add(A=True)
    repo.git.commit("-qm", "c")

    listed = {rel for rel, _ in WorkingTreeSource(root).list_files(_SHA, ".md", set())}

    assert listed == {"docs/index.md"}


def test_a_tracked_file_under_a_folder_linked_out_of_the_working_tree_is_never_listed(tmp_path):
    """`git ls-files` still lists `docs/notes.md` after `docs/` is replaced by a link to a folder elsewhere:
    the file itself is no symlink, but it resolves outside the repo, so it is skipped. A folder linked to
    another folder inside the repo reads as before."""
    root, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    _build(root, {"docs/notes.md": "# Notes\n", "guide/a.md": "# A\n", "inside/a.md": "# A, moved\n"})
    _build(elsewhere, {"notes.md": "not the repo's\n"})
    repo = git.Repo.init(str(root))
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")
    repo.git.add(A=True)
    repo.git.commit("-qm", "c")
    for folder, target in (("docs", elsewhere), ("guide", root / "inside")):
        for f in (root / folder).iterdir():
            f.unlink()
        (root / folder).rmdir()
        _symlink(root / folder, target)
    source = WorkingTreeSource(root)

    listed = dict(source.list_files(_SHA, ".md", set()))

    assert set(listed) == {"guide/a.md", "inside/a.md"}
    assert source.read_blob(listed["guide/a.md"]) == (root / "inside/a.md").read_bytes()
