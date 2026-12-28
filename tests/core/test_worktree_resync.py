"""The commit resync in linked worktrees (ADR 0003, `commit` trigger).

Linked worktrees of one repo share its hooks directory, so one hook file serves every worktree.
These tests run real `git worktree`s; the hook's interpreter is a stand-in script that records
what it was asked to sync, so no graph or server is needed.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from auryn.cli import cli
from auryn.core import lifecycle


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main = (tmp_path / "repo").resolve()
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.email", "t@example.com")
    _git(main, "config", "user.name", "Test")
    (main / "a.txt").write_text("x")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "init")
    other = (tmp_path / "repo-wt").resolve()
    _git(main, "worktree", "add", "-q", "-b", "wt", str(other))
    return main, other


def _commit(root: Path, name: str) -> None:
    (root / name).write_text(name)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", name)


def _recording_interpreter(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in for the interpreter the hooks name: it appends its working directory and
    arguments to a log, one line per run."""
    log = tmp_path / "runs.log"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\nprintf '%s|%s\\n' \"$(pwd -P)\" \"$*\" >> '{log}'\n")
    fake.chmod(0o755)
    return fake, log


def _wait_for_runs(log: Path, n: int) -> list[tuple[Path, list[str]]]:
    for _ in range(100):
        if log.exists() and len(log.read_text().splitlines()) >= n:
            break
        time.sleep(0.05)
    runs = []
    for line in log.read_text().splitlines() if log.exists() else []:
        cwd, args = line.split("|", 1)
        if os.name == "nt":  # git-for-windows' sh prints `/c/Users/...`; the real interpreter gets C:\Users\...
            cwd = re.sub(r"^/([a-zA-Z])/", r"\1:/", cwd)
        runs.append((Path(cwd), args.split()))
    return runs


@pytest.mark.parametrize("committer", ["main", "other"])
def test_a_commit_resyncs_the_worktree_it_was_made_in(monkeypatch, tmp_path, committer):
    """Regression: the shared hook named the worktree ingested last, so a commit in any other
    worktree of the repo resynced that one instead of its own."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import set_resync_trigger

    main, other = _repo_with_worktree(tmp_path)
    fake, log = _recording_interpreter(tmp_path)
    monkeypatch.setattr(sys, "executable", str(fake))
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(main), "g-main")
    lifecycle.wire_trigger(str(other), "g-wt")  # last: on a shared hook file, this one's block wins
    here = {"main": main, "other": other}[committer]

    _commit(here, "b.txt")

    [(cwd, args)] = _wait_for_runs(log, 1)
    assert args[:5] == ["-P", "-m", "auryn", "sync", "--if-registered"]
    assert (cwd / args[-1]).resolve() == here


def _sync(monkeypatch, *args: str) -> list[Path]:
    """Run `auryn sync` with the ingest stubbed out; return the directories it ingested."""
    from auryn.core.graph_client import FalkorDBConfig

    ingested = []
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: FalkorDBConfig())
    monkeypatch.setattr("auryn.cli.connect", lambda config: None)
    monkeypatch.setattr("auryn.core.ingest.ingest_directory", lambda writer, root, **k: ingested.append(Path(root)))
    monkeypatch.setattr("auryn.core.ingest.join_deep_phase", lambda: None)
    monkeypatch.setattr("auryn.cli._echo_ingest_report", lambda report, **k: None)
    monkeypatch.setattr("auryn.cli._migrate_schema_if_stale", lambda *a: None)
    res = CliRunner().invoke(cli, ["sync", *args])
    assert res.exit_code == 0, res.output
    return ingested


def test_sync_if_registered_resyncs_only_a_registered_worktree(monkeypatch, tmp_path):
    """A worktree nobody ingested gets no graph from a commit in it -- `git worktree add` alone
    runs post-checkout there -- and leaves nothing behind in Auryn's run directory."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import RepoRegistration, register_repo, set_resync_trigger
    from auryn.core.home import run_dir

    main, other = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    register_repo(RepoRegistration(local_dir=str(main), graph_name="g-main"))

    def run_files():  # no run directory at all where the sync lock takes no file (Windows)
        return sorted(run_dir().iterdir()) if run_dir().exists() else []

    assert _sync(monkeypatch, "--if-registered", str(main)) == [main]
    run = run_files()
    assert _sync(monkeypatch, "--if-registered", str(other)) == []
    assert run_files() == run  # no lock file for the unregistered worktree
    assert _sync(monkeypatch, str(other)) == [other]  # by hand, without the flag, as before


def test_sync_if_registered_honors_the_repos_own_trigger(monkeypatch, tmp_path):
    """A worktree registered with another trigger keeps it: the hook a sibling installed doesn't
    resync it on commit."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import RepoRegistration, register_repo, set_resync_trigger

    main, other = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    register_repo(RepoRegistration(local_dir=str(main), graph_name="g-main"))
    register_repo(RepoRegistration(local_dir=str(other), graph_name="g-wt", trigger="manual"))

    assert _sync(monkeypatch, "--if-registered", str(other)) == []


def test_commit_resync_targets_take_registered_dirs_inside_the_work_tree_only(monkeypatch, tmp_path):
    """A directory registered inside the work tree (a monorepo package) is resynced by a commit
    there; a worktree placed inside it (as `.claude/worktrees/<name>`) is a work tree of its
    own, resynced by its own commits."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import RepoRegistration, register_repo, set_resync_trigger

    main, _ = _repo_with_worktree(tmp_path)
    pkg = main / "packages" / "core"
    pkg.mkdir(parents=True)
    nested = main / ".claude" / "worktrees" / "x"
    _git(main, "worktree", "add", "-q", "-b", "x", str(nested))
    set_resync_trigger("commit")
    for d in (pkg, nested, tmp_path / "repo-sibling"):  # `repo-sibling`: a prefix of no work tree
        register_repo(RepoRegistration(local_dir=str(d), graph_name=d.name))

    assert lifecycle.commit_resync_targets(main) == [str(pkg)]
    assert lifecycle.commit_resync_targets(nested) == [str(nested)]
    assert lifecycle.commit_resync_targets(pkg) == [str(pkg)]


def test_forgetting_one_worktree_keeps_the_hooks_the_other_runs(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.cli import _unhook_repo
    from auryn.core import hooks
    from auryn.core.app_config import get_repo, set_resync_trigger, unregister_repo

    def _deregister_repo(path, graph_name):  # what `forget` does around its delete
        [unregister_repo(d) for d in _unhook_repo(path, None, None)]

    main, other = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(main), "g-main")
    lifecycle.wire_trigger(str(other), "g-wt")

    _deregister_repo(str(other), "g-wt")
    assert get_repo(str(other)) is None
    assert hooks.is_installed(str(main))  # `main` still commits through the shared hooks

    _deregister_repo(str(main), "g-main")
    assert not hooks.is_installed(str(main))  # the last one out takes the block with it


def test_forgetting_two_worktrees_together_takes_their_shared_hooks(monkeypatch, tmp_path):
    """Copilot #818: `forget --graph` selecting both worktrees must not have each keep the shared hooks
    for the other -- both registrations go, so the block must go too."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from types import SimpleNamespace

    from auryn.cli import _unhook_repo
    from auryn.core import hooks
    from auryn.core.app_config import set_resync_trigger

    main, other = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(main), "g")
    lifecycle.wire_trigger(str(other), "g")
    plan = SimpleNamespace(mode="drop_graph", graph_name="g", project_name=None)

    assert sorted(_unhook_repo(None, "g", plan)) == sorted([str(main), str(other)])
    assert not hooks.is_installed(str(main))


def test_a_hook_body_that_changes_directory_still_resyncs_the_work_tree(monkeypatch, tmp_path):
    """The block sits ahead of the user's own hook body (#754), so a `cd` there can't move the `.`
    the block resyncs off the top of the committing work tree."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core import hooks
    from auryn.core.app_config import set_resync_trigger

    main, _ = _repo_with_worktree(tmp_path)
    (main / "sub").mkdir()
    user_hook = hooks.hooks_dir(main) / "post-commit"
    user_hook.parent.mkdir(parents=True, exist_ok=True)
    user_hook.write_text("#!/bin/sh\ncd sub\n")
    user_hook.chmod(0o755)
    fake, log = _recording_interpreter(tmp_path)
    monkeypatch.setattr(sys, "executable", str(fake))
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(main), "g-main")

    _commit(main, "b.txt")

    [(cwd, args)] = _wait_for_runs(log, 1)
    assert (cwd / args[-1]).resolve() == main


def test_commit_resync_targets_skip_a_registered_dir_that_is_gone(monkeypatch, tmp_path):
    """A nested worktree deleted without `forget` lost its `.git`, so it would look like a plain
    directory of the parent's work tree; its sync would fail. It is no target."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import RepoRegistration, register_repo, set_resync_trigger

    main, _ = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    for d in (main, main / ".claude" / "worktrees" / "gone"):
        register_repo(RepoRegistration(local_dir=str(d), graph_name=d.name))

    assert lifecycle.commit_resync_targets(main) == [str(main)]


def test_sync_if_registered_runs_every_target_when_one_fails(monkeypatch, tmp_path):
    """A failing target is reported and the command exits non-zero -- after the others ran."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import RepoRegistration, register_repo, set_resync_trigger
    from auryn.core.graph_client import FalkorDBConfig

    main, _ = _repo_with_worktree(tmp_path)
    pkg = main / "pkg"
    pkg.mkdir()
    set_resync_trigger("commit")
    for d in (pkg, main):  # the failing one first
        register_repo(RepoRegistration(local_dir=str(d), graph_name=d.name))
    ingested = []

    def ingest(writer, root, **k):
        if Path(root) == pkg:
            raise RuntimeError("boom")
        ingested.append(Path(root))

    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: FalkorDBConfig())
    monkeypatch.setattr("auryn.cli.connect", lambda config: None)
    monkeypatch.setattr("auryn.core.ingest.ingest_directory", ingest)
    monkeypatch.setattr("auryn.core.ingest.join_deep_phase", lambda: None)
    monkeypatch.setattr("auryn.cli._echo_ingest_report", lambda report, **k: None)
    monkeypatch.setattr("auryn.cli._migrate_schema_if_stale", lambda *a: None)
    res = CliRunner().invoke(cli, ["sync", "--if-registered", str(main)])

    assert ingested == [main]
    assert res.exit_code == 1 and "boom" in res.output


def test_forget_rewrites_a_kept_legacy_block(monkeypatch, tmp_path):
    """A block written before `--if-registered` names a directory. Kept for a sibling, it would
    rebuild the forgotten worktree's graph on the sibling's next commit; it is rewritten instead."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.cli import _unhook_repo
    from auryn.core import hooks
    from auryn.core.app_config import set_resync_trigger

    main, other = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(main), "g-main")
    lifecycle.wire_trigger(str(other), "g-wt")
    hooks.install(str(other), [sys.executable, "-m", "auryn", "sync", str(other)])  # the old form

    _unhook_repo(str(other), None, None)

    text = (hooks.hooks_dir(main) / "post-commit").read_text()
    assert "--if-registered" in text and str(other) not in text


def _wire_both(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    from auryn.core.app_config import set_resync_trigger

    main, other = _repo_with_worktree(tmp_path)
    set_resync_trigger("commit")
    lifecycle.wire_trigger(str(main), "g-main")
    lifecycle.wire_trigger(str(other), "g-wt")
    return main, other


def test_forgetting_a_worktree_with_its_own_hooks_path_keeps_the_common_hooks(monkeypatch, tmp_path):
    """Regression: a worktree whose own `core.hooksPath` moved off the shared `.git/hooks` still
    sweeps that directory on forget, and took the block its registered sibling commits through."""
    from auryn.cli import _unhook_repo
    from auryn.core import hooks

    main, other = _wire_both(monkeypatch, tmp_path)
    _git(main, "config", "extensions.worktreeConfig", "true")
    _git(other, "config", "--worktree", "core.hooksPath", ".husky")
    assert hooks.hooks_dir(other).resolve() != hooks.hooks_dir(main).resolve()

    _unhook_repo(str(other), None, None)

    assert hooks.is_installed(str(main))


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="file modes don't stop writes on Windows or as root")
def test_forget_stops_when_a_shared_hook_it_must_rewrite_is_read_only(monkeypatch, tmp_path):
    """Regression: the failed rewrite of a hook a sibling still runs was taken as "no sibling", and
    the uninstall that followed deleted the sibling's hook (its directory was writable)."""
    import click

    from auryn.cli import _unhook_repo
    from auryn.core import hooks

    main, other = _wire_both(monkeypatch, tmp_path)
    hook = hooks.hooks_dir(main) / "post-commit"
    before = hook.read_text()
    hook.chmod(0o555)
    try:
        with pytest.raises(click.ClickException):
            _unhook_repo(str(other), None, None)
        assert hook.read_text() == before
    finally:
        hook.chmod(0o755)


def test_forget_stops_on_a_kept_hook_whose_block_lost_its_end_marker(monkeypatch, tmp_path):
    """Regression: the rewrite kept the old `sync <forgotten worktree>` line under an unclosed begin
    marker, so the sibling's next commit rebuilt the graph just forgotten."""
    import click

    from auryn.cli import _unhook_repo
    from auryn.core import hooks

    main, other = _wire_both(monkeypatch, tmp_path)
    hook = hooks.hooks_dir(main) / "post-commit"
    legacy = f"#!/bin/sh\n# >>> auryn resync >>>\n(python -m auryn sync {other} &)\necho mine\n"
    hook.write_text(legacy)

    with pytest.raises(click.ClickException, match="end marker"):
        _unhook_repo(str(other), None, None)
    assert hook.read_text() == legacy


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="directory modes don't stop deletes on Windows or as root")
def test_forget_stops_when_a_shared_external_hooks_dir_cant_be_cleaned(monkeypatch, tmp_path):
    """Regression: with a shared `core.hooksPath`, the block an earlier version put there was cleaned
    best effort, so a failure went unnoticed and `forget` went on -- leaving a `sync <worktree>`
    line that rebuilt the forgotten graph on the next commit."""
    import click

    from auryn.cli import _unhook_repo
    from auryn.core import hooks

    main, other = _wire_both(monkeypatch, tmp_path)
    ext = tmp_path / "ext-hooks"
    ext.mkdir()
    (ext / "post-commit").write_text(f"#!/bin/sh\n# >>> auryn resync >>>\n(sync {other} &)\n# <<< auryn resync <<<\n")
    _git(main, "config", "core.hooksPath", str(ext))
    ext.chmod(0o555)
    try:
        with pytest.raises(click.ClickException):
            _unhook_repo(str(other), None, None)
    finally:
        ext.chmod(0o755)
    assert hooks.has_block(ext)


def test_a_failed_forget_of_a_worktree_says_its_shared_hooks_still_run(monkeypatch, tmp_path):
    """The hooks a sibling still runs stay, so a delete that fails after them leaves the worktree
    resynced on commit -- not "already removed", as the message said."""
    from auryn.core.app_config import get_repo

    main, other = _wire_both(monkeypatch, tmp_path)
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: None)
    monkeypatch.setattr(lifecycle, "plan_forget", lambda client, graph, project: lifecycle.ForgetPlan(
        graph_name=graph, mode="drop_graph", project_name=None, languages=["python"], nodes=3))

    def fails(client, plan):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(lifecycle, "execute_forget", fails)
    res = CliRunner().invoke(cli, ["forget", str(other), "--yes"])

    assert res.exit_code != 0 and get_repo(str(other))
    assert "kept, since another registered worktree still runs them" in res.output
