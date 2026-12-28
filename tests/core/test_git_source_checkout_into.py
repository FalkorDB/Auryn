"""`GitRepoCache.checkout_into` ignores an inherited git location (as set inside a git hook) and reports
git's own error text when `read-tree` fails."""

from __future__ import annotations

import subprocess

import git
import pytest
from auryn.core.git_source import GitRepoCache


def _repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    (src / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(src), "add", "."], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "c1"],
                   check=True)
    sha = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True,
                         check=True).stdout.strip()
    cache = GitRepoCache(str(src), tmp_path / "cache")
    cache.fetch()
    return cache, sha


def test_checkout_into_ignores_inherited_git_location(tmp_path, monkeypatch):
    cache, sha = _repo(tmp_path)
    decoy = tmp_path / "decoy"
    subprocess.run(["git", "init", "-q", str(decoy)], check=True)
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(decoy / ".git" / "objects"))
    out = cache.checkout_into(sha, tmp_path / "work")
    assert (out / "a.txt").read_text() == "a\n"


def test_checkout_into_reports_git_error(tmp_path):
    cache, _sha = _repo(tmp_path)
    with pytest.raises(git.GitCommandError) as exc:
        cache.checkout_into("0" * 40, tmp_path / "work")
    assert exc.value.stderr  # git's own message, not just an exit status


def test_checkout_into_writes_the_whole_tree_whatever_the_sparse_checkout(tmp_path):
    # the source repository's sparse checkout (its config is shared) must not thin out the build
    # tree, and an index a sparse checkout wrote earlier is repaired
    cache, _ = _repo(tmp_path)
    src = tmp_path / "src"
    (src / "b").mkdir()
    (src / "b" / "y.txt").write_text("y\n")
    subprocess.run(["git", "-C", str(src), "add", "."], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "c2"],
                   check=True)
    sha = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True,
                         check=True).stdout.strip()
    subprocess.run(["git", "-C", str(src), "config", "core.sparseCheckout", "true"], check=True)
    (src / ".git" / "info").mkdir(exist_ok=True)
    (src / ".git" / "info" / "sparse-checkout").write_text("/a.txt\n")
    work = tmp_path / "work"
    # an index left by a sparse checkout: b/y.txt marked skipped, so absent from the folder
    env = {"GIT_INDEX_FILE": str(tmp_path / "work.index"), "PATH": __import__("os").environ["PATH"]}
    work.mkdir()
    subprocess.run(["git", f"--git-dir={src / '.git'}", f"--work-tree={work}", "read-tree", "--reset", "-u", sha],
                   env=env, check=True, capture_output=True)
    assert not (work / "b" / "y.txt").exists()
    out = cache.checkout_into(sha, work)
    assert (out / "a.txt").read_text() == "a\n" and (out / "b" / "y.txt").read_text() == "y\n"


def test_resolve_ref_on_a_detached_local_checkout(tmp_path):
    # a CI checkout is detached: no default branch to name, the checked-out commit is the one
    cache, sha = _repo(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path / "src"), "checkout", "-q", "--detach"], check=True)
    assert cache.resolve_ref(None) == sha


def test_checkout_into_repairing_a_sparse_index_still_deletes_removed_files(tmp_path):
    # the repaired index keeps what it tracked: a file the next commit deletes is deleted (CodeRabbit #1025)
    cache, _ = _repo(tmp_path)
    src = tmp_path / "src"

    def commit(msg):
        subprocess.run(["git", "-C", str(src), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(src), "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", msg],
                       check=True)
        return subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()

    (src / "b").mkdir()
    (src / "b" / "y.txt").write_text("y\n")
    first = commit("c2")
    (src / "a.txt").unlink()
    (src / "c.txt").write_text("c\n")
    second = commit("c3")
    subprocess.run(["git", "-C", str(src), "config", "core.sparseCheckout", "true"], check=True)
    (src / ".git" / "info").mkdir(exist_ok=True)
    (src / ".git" / "info" / "sparse-checkout").write_text("/a.txt\n")
    work = tmp_path / "work"
    env = {"GIT_INDEX_FILE": str(tmp_path / "work.index"), "PATH": __import__("os").environ["PATH"]}
    work.mkdir()
    subprocess.run(["git", f"--git-dir={src / '.git'}", f"--work-tree={work}", "read-tree", "--reset", "-u", first],
                   env=env, check=True, capture_output=True)
    assert (work / "a.txt").exists() and not (work / "b" / "y.txt").exists()
    (work / "build.out").write_text("kept\n")  # untracked build output
    out = cache.checkout_into(second, work)
    assert not (out / "a.txt").exists()
    assert (out / "b" / "y.txt").read_text() == "y\n" and (out / "c.txt").read_text() == "c\n"
    assert (out / "build.out").read_text() == "kept\n"
