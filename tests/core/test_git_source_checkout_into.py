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
