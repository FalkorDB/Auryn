"""Phase-2 lifecycle plumbing (ADR 0003): the config-backed ingest registry and the git
commit-resync hooks."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from auryn.core import app_config, hooks


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "a.txt").write_text("x")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_config_roundtrip_trigger_and_repos(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))

    app_config.set_resync_trigger("save")
    app_config.register_repo(app_config.RepoRegistration(local_dir="/a", graph_name="g1", project_name="p1"))
    app_config.register_repo(app_config.RepoRegistration(local_dir="/b", graph_name="g2", trigger="commit"))

    cfg = app_config.load_config()
    assert cfg.resync_trigger == "save"
    assert {r.local_dir for r in cfg.repos} == {"/a", "/b"}
    assert app_config.get_repo("/a").graph_name == "g1"

    # upsert (same local_dir replaces, doesn't duplicate)
    app_config.register_repo(app_config.RepoRegistration(local_dir="/a", graph_name="g1b"))
    assert app_config.get_repo("/a").graph_name == "g1b"
    assert len(app_config.load_config().repos) == 2

    # per-repo trigger overrides install default; None falls back
    assert app_config.effective_trigger(app_config.get_repo("/b")) == "commit"
    assert app_config.effective_trigger(None) == "save"

    removed = app_config.unregister_repo("/a")
    assert removed.local_dir == "/a"
    assert app_config.get_repo("/a") is None
    assert {r.local_dir for r in app_config.load_config().repos} == {"/b"}


def test_hooks_install_chain_and_uninstall(tmp_path):
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)

    # a pre-existing user hook must survive install + uninstall
    (d / "post-commit").write_text("#!/bin/sh\necho mine\n")
    (d / "post-commit").chmod(0o755)

    hooks.install(repo, ["true"])
    assert hooks.is_installed(repo)
    pc = (d / "post-commit").read_text()
    assert "echo mine" in pc and "auryn resync" in pc  # chained, not overwritten
    for name in hooks.HOOKS:
        assert (d / name).exists()

    # re-install replaces our block, not duplicates it
    hooks.install(repo, ["true"])
    assert (d / "post-commit").read_text().count("# >>> auryn resync >>>") == 1

    hooks.uninstall(repo)
    assert not hooks.is_installed(repo)
    assert "echo mine" in (d / "post-commit").read_text()  # user hook preserved
    assert not (d / "post-merge").exists()                 # a hook that was only ours is removed


@pytest.mark.skipif(os.name == "nt",
                    reason="git runs the #!/bin/sh hook through git-for-windows' bundled sh, where the Windows "
                           "backslash path in it doesn't round-trip (as for test_hook_fires_on_commit)")
def test_hook_block_runs_even_when_the_users_hook_exits_first(tmp_path):
    """A user hook that ends in `exit 0` (or `exec`) used to end before our appended block ever
    ran. The block goes right after the shebang now, ahead of the user's body."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    mine = tmp_path / "mine"
    (d / "post-commit").write_text(f"#!/bin/sh\ntouch {mine}\nexit 0\n")
    (d / "post-commit").chmod(0o755)
    sentinel = tmp_path / "fired"
    hooks.install(repo, ["touch", str(sentinel)])

    (repo / "b.txt").write_text("y")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")

    for _ in range(60):
        if sentinel.exists():
            break
        time.sleep(0.05)
    assert sentinel.exists(), "the resync block did not run ahead of the user's `exit 0`"
    assert mine.exists()  # ...and the user's own hook still ran


def test_a_wait_in_the_users_hook_does_not_wait_for_the_resync(tmp_path):
    """Ahead of the user's body, our backgrounded line was one more job of the hook's shell: a
    hook that ends in `wait` (for its own jobs) waited for the resync too, so every commit took
    as long as the sync. The block backgrounds it from a subshell -- nothing for `wait` to find."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    (d / "post-commit").write_text("#!/bin/sh\ntrue &\nwait\n")
    (d / "post-commit").chmod(0o755)
    hooks.install(repo, ["sleep", "5"])  # stands in for a slow resync

    (repo / "b.txt").write_text("y")
    _git(repo, "add", "-A")
    started = time.monotonic()
    _git(repo, "commit", "-q", "-m", "second")
    assert time.monotonic() - started < 3, "the commit waited for the resync"


def test_a_block_without_its_end_marker_does_not_take_the_users_lines_with_it(tmp_path, monkeypatch):
    """The end marker deleted by hand: everything after the begin marker read as our block. With
    the block ahead of the user's body that is the user's own code -- uninstall saw a bare
    `#!/bin/sh` left over and deleted the hook. A begin marker with no end bounds nothing now: the
    hook is left as it is, and a re-install adds one whole block without dropping a line. The line
    under that marker may still run a sync, so uninstall says so instead of reporting a clean sweep."""
    repo = _init_repo(tmp_path / "r")
    hook = hooks.hooks_dir(repo) / "post-commit"
    broken = "#!/bin/sh\n# >>> auryn resync >>>\n(true >/dev/null 2>&1 &)\necho user-code\n"
    hook.write_text(broken)
    hook.chmod(0o755)

    with pytest.raises(ValueError, match="without its end marker"):
        hooks.uninstall(repo)
    assert hook.read_text() == broken

    hooks.install(repo, ["true"])
    hooks.install(repo, ["true"])
    assert hook.read_text().count("# <<< auryn resync <<<") == 1 and "echo user-code" in hook.read_text()
    with pytest.raises(ValueError, match="without its end marker"):
        hooks.uninstall(repo)
    assert hook.read_text() == broken

    from click import ClickException

    from auryn.cli import _unhook_repo

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
    with pytest.raises(ClickException, match="Nothing was deleted"):  # `auryn forget` stops before its delete
        _unhook_repo(str(repo), None, None)
    assert app_config.get_repo(str(repo))


def test_a_stray_begin_marker_above_a_whole_block_keeps_the_lines_between(tmp_path):
    """A begin marker left above a whole block (a hand edit): the lines between the two read as
    ours and went out with the block, unreported. The stray marker bounds nothing, so they stay --
    and uninstall says the marker is there."""
    repo = _init_repo(tmp_path / "r")
    hook = hooks.hooks_dir(repo) / "post-commit"
    hook.write_text("#!/bin/sh\n# >>> auryn resync >>>\necho user1\n"
                    "# >>> auryn resync >>>\n(true >/dev/null 2>&1 &)\n# <<< auryn resync <<<\necho user2\n")
    hook.chmod(0o755)

    with pytest.raises(ValueError, match="without its end marker"):
        hooks.uninstall(repo)
    assert hook.read_text() == "#!/bin/sh\n# >>> auryn resync >>>\necho user1\necho user2\n"


def test_a_user_line_that_only_contains_the_begin_marker_is_not_one(tmp_path):
    """`echo "# >>> auryn resync >>>"` in a user's hook read as a begin marker without its end: every
    uninstall raised, so `forget` stopped and `uninstall` said "remove it by hand". A marker is a
    whole line, as the block is stripped."""
    repo = _init_repo(tmp_path / "r")
    hook = hooks.hooks_dir(repo) / "post-commit"
    mine = '#!/bin/sh\necho "# >>> auryn resync >>>"\n'
    hook.write_text(mine)
    hook.chmod(0o755)

    hooks.install(repo, ["true"])
    hooks.uninstall(repo)
    assert hook.read_text() == mine
    assert not hooks.is_installed(repo)


@pytest.mark.skipif(os.name == "nt", reason="native Windows has no exec bit: chmod 644 can't switch a hook off there")
def test_install_leaves_a_non_shell_hook_and_a_disabled_hook_as_they_are(tmp_path):
    """A shell line appended to a Python hook is a SyntaxError that also stops the USER's hook;
    and `chmod 755` on a hook the user had switched off switches it back on. Neither is ours to
    change: the non-shell hook is skipped, an existing hook keeps its mode."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    python_hook = "#!/usr/bin/env python3\nprint('mine')\n"
    (d / "post-commit").write_text(python_hook)
    (d / "post-commit").chmod(0o755)
    (d / "post-merge").write_text("#!/bin/sh\necho mine\n")
    (d / "post-merge").chmod(0o644)  # disabled by its owner

    wired = hooks.install(repo, ["true"])

    assert wired == ["post-checkout", "post-rewrite"]  # the hooks that will actually run it
    assert (d / "post-commit").read_text() == python_hook
    assert (d / "post-merge").stat().st_mode & 0o777 == 0o644
    assert (d / "post-merge").read_text().startswith("#!/bin/sh\n# >>> auryn resync >>>")


def test_an_env_option_value_is_not_taken_for_the_interpreter(tmp_path):
    """`env -u sh python3` runs Python: `sh` is the value of `-u`. Which word after an option is
    the interpreter is a guess, so such a hook is skipped -- but `env -S bash -e` is still a shell
    hook, `-S` only splitting the rest into words."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    python_hook = "#!/usr/bin/env -S -u sh python3\nprint('mine')\n"
    (d / "post-commit").write_text(python_hook)
    (d / "post-merge").write_text("#!/usr/bin/env -S bash -e\necho mine\n")
    for name in ("post-commit", "post-merge"):
        (d / name).chmod(0o755)

    wired = hooks.install(repo, ["true"])

    assert "post-commit" not in wired
    assert (d / "post-commit").read_text() == python_hook
    assert "post-merge" in wired
    assert (d / "post-merge").read_text().startswith("#!/usr/bin/env -S bash -e\n# >>> auryn resync >>>")


def test_install_refuses_a_hooks_dir_outside_the_repos_git_dir(tmp_path):
    """`core.hooksPath` -> a TRACKED dir (husky's `.husky/`, `.githooks/`): our block, carrying this
    machine's interpreter path, would land in the work tree. (A machine-wide hooksPath is the same
    refusal: every repo's commit would resync the last repo ingested.)"""
    repo = _init_repo(tmp_path / "r")
    _git(repo, "config", "core.hooksPath", ".husky")

    assert hooks.install(repo, ["true"]) == []
    assert not (repo / ".husky").exists()
    assert not hooks.is_installed(repo)
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True)
    assert status.stdout == ""  # the work tree is untouched


def test_uninstall_also_cleans_the_repos_own_hooks_after_core_hookspath_moved_away(tmp_path):
    """Indexed first, then husky set `core.hooksPath` (its `prepare` script, on `npm install`):
    uninstall swept only `.husky/_` and left our blocks in `.git/hooks` -- inert until the setting
    goes, then resyncing again, even after `uninstall --purge`."""
    repo = _init_repo(tmp_path / "r")
    own = hooks.hooks_dir(repo)
    hooks.install(repo, ["true"])
    _git(repo, "config", "core.hooksPath", ".husky/_")

    hooks.uninstall(repo)
    _git(repo, "config", "--unset", "core.hooksPath")
    assert hooks.hooks_dir(repo) == own
    assert not hooks.is_installed(repo)


def test_a_block_left_in_the_repos_own_hooks_still_counts_after_core_hookspath_moved_away(monkeypatch, tmp_path):
    """`is_installed` -- what `auryn uninstall` checks to name a repo to clean by hand -- read only
    the hooks dir git uses now. A block uninstall couldn't take out of `.git/hooks` after husky
    moved `core.hooksPath` went unreported. It reads every dir uninstall sweeps."""
    repo = _init_repo(tmp_path / "r")
    locked = (hooks.hooks_dir(repo) / "post-commit").resolve()
    hooks.install(repo, ["true"])
    _git(repo, "config", "core.hooksPath", ".husky/_")
    real_unlink = Path.unlink

    def refuses_the_locked_hook(self, *args, **kwargs):
        if self.resolve() == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuses_the_locked_hook)
    with pytest.raises(PermissionError):
        hooks.uninstall(repo)
    assert hooks.is_installed(repo)


def test_install_takes_an_older_versions_block_out_of_a_hook_it_now_skips(tmp_path):
    """Upgrading: earlier versions appended the block to ANY hook -- a Python one (a SyntaxError on
    every commit) and one under `core.hooksPath` (a tracked file). Only skipping those on the next
    install would leave them broken for good, so the skip also takes the old block back out."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    old_block = "# >>> auryn resync >>>\n/old/python -m auryn sync /r >/dev/null 2>&1 &\n# <<< auryn resync <<<\n"
    python_hook = "#!/usr/bin/env python3\nprint('mine')\n"
    (d / "post-commit").write_text(python_hook + old_block)
    (d / "post-commit").chmod(0o755)

    assert "post-commit" not in hooks.install(repo, ["true"])
    assert (d / "post-commit").read_text() == python_hook

    husky = repo / ".husky"
    husky.mkdir()
    (husky / "post-commit").write_text("#!/bin/sh\nnpm test\n" + old_block)
    (husky / "post-merge").write_text("#!/bin/sh\n" + old_block)  # only ever ours
    _git(repo, "config", "core.hooksPath", ".husky")

    assert hooks.install(repo, ["true"]) == []
    assert (husky / "post-commit").read_text() == "#!/bin/sh\nnpm test\n"
    assert not (husky / "post-merge").exists()


def test_uninstall_keeps_a_symlinked_hook_and_cleans_its_target(tmp_path):
    """An earlier version wrote the block through `.git/hooks/post-commit -> ../../scripts/post-commit`.
    With only a shebang left once the block is out, uninstall deleted the user's link and left the
    block in the tracked script. The link stays, and the script gets its shebang back."""
    repo = _init_repo(tmp_path / "r")
    tracked = repo / "scripts" / "post-commit"
    tracked.parent.mkdir()
    tracked.write_text("#!/bin/sh\n# >>> auryn resync >>>\n(true >/dev/null 2>&1 &)\n# <<< auryn resync <<<\n")
    (hooks.hooks_dir(repo) / "post-commit").symlink_to(tracked)

    hooks.uninstall(repo)
    assert (hooks.hooks_dir(repo) / "post-commit").is_symlink()
    assert tracked.read_text() == "#!/bin/sh\n"


def test_install_never_writes_through_a_symlinked_hook(tmp_path):
    """`.git/hooks/post-commit -> ../../scripts/post-commit` (a tracked script linked into place):
    writing the block there edits the tracked file through the link. A symlinked hook is left
    alone, and a dangling one doesn't get its target created."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    tracked = repo / "scripts" / "post-commit"
    tracked.parent.mkdir()
    tracked.write_text("#!/bin/sh\necho mine\n")
    tracked.chmod(0o755)
    (d / "post-commit").symlink_to(tracked)
    (d / "post-merge").symlink_to(repo / "scripts" / "gone")

    wired = hooks.install(repo, ["true"])

    assert wired == ["post-checkout", "post-rewrite"]
    assert tracked.read_text() == "#!/bin/sh\necho mine\n"
    assert not (repo / "scripts" / "gone").exists()


@pytest.mark.parametrize("link, to", [("post-merge", "post-commit"), ("post-commit", "post-merge")])
def test_a_hook_linked_to_another_hook_keeps_the_block(tmp_path, link, to):
    """`post-merge -> post-commit`: one script for both events. The link has no text of its own,
    so reading it showed the block install had just put in the other hook -- which looked like an
    old block to take back out, and was stripped again. The status said installed and no commit
    ever resynced. Whichever of the two comes first in HOOKS."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    (d / to).write_text("#!/bin/sh\necho mine\n")
    (d / to).chmod(0o755)
    (d / link).symlink_to(to)

    assert hooks.install(repo, ["true"]) == list(hooks.HOOKS)  # the link counts through its target
    assert "auryn resync" in (d / to).read_text() and (d / link).is_symlink()

    hooks.uninstall(repo)
    assert (d / to).read_text() == "#!/bin/sh\necho mine\n" and (d / link).is_symlink()


def test_a_hook_we_may_not_read_is_left_alone(tmp_path, monkeypatch):
    """`chmod 000` on a hook: install and the status check raised PermissionError. It is skipped,
    like a compiled hook. (The refusal is simulated, so this holds when run as root too.)"""
    repo = _init_repo(tmp_path / "r")
    locked = hooks.hooks_dir(repo) / "post-commit"
    locked.write_text("#!/bin/sh\necho mine\n")
    locked.chmod(0o755)
    real_open = Path.open

    def refuses_the_locked_hook(self, *args, **kwargs):
        if self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "open", refuses_the_locked_hook)
        assert hooks.install(repo, ["true"]) == ["post-checkout", "post-merge", "post-rewrite"]
        assert hooks.is_installed(repo)
        hooks.uninstall(repo)
    assert locked.read_text() == "#!/bin/sh\necho mine\n"


def test_a_hook_that_links_to_itself_does_not_stop_the_install(tmp_path):
    """`post-merge -> post-merge`: resolving such a link raises on Python 3.12. It is skipped like
    any other dangling link."""
    repo = _init_repo(tmp_path / "r")
    loop = hooks.hooks_dir(repo) / "post-merge"
    loop.symlink_to("post-merge")

    assert hooks.install(repo, ["true"]) == ["post-commit", "post-checkout", "post-rewrite"]
    hooks.uninstall(repo)
    assert loop.is_symlink()


def test_a_crlf_hook_keeps_its_line_endings(tmp_path):
    """A hook saved with CRLF line endings came back LF once the block went in or out -- every
    line of a hook that wasn't ours to reformat. Its own lines are written back as they were read;
    the block's are LF (see test_a_crlf_hook_still_runs_the_block)."""
    repo = _init_repo(tmp_path / "r")
    path = hooks.hooks_dir(repo) / "post-commit"
    path.write_bytes(b"#!/bin/sh\r\necho mine\r\n")
    path.chmod(0o755)

    hooks.install(repo, ["true"])
    assert path.read_bytes().startswith(b"#!/bin/sh\r\n# >>> auryn resync >>>\n")
    assert path.read_bytes().endswith(b"# <<< auryn resync <<<\necho mine\r\n")

    hooks.uninstall(repo)
    assert path.read_bytes() == b"#!/bin/sh\r\necho mine\r\n"


@pytest.mark.skipif(os.name == "nt",
                    reason="the hook holds a Windows backslash path, which git-for-windows' sh doesn't round-trip "
                           "(as for test_hook_fires_on_commit); test_a_hook_auryn_creates_has_lf_lines runs there")
def test_a_crlf_hook_still_runs_the_block(tmp_path):
    """The block took a CRLF hook's line endings: sh reads `(... &)\\r` as a syntax error, so neither
    the sync nor the user's own lines ran. The block's lines are LF whatever the hook's -- sh runs a
    file that mixes the two."""
    repo = _init_repo(tmp_path / "r")
    path = hooks.hooks_dir(repo) / "post-commit"
    path.write_bytes(b"#!/bin/sh\r\necho USER-HOOK-RAN\r\n")
    path.chmod(0o755)
    sentinel = tmp_path / "fired"
    hooks.install(repo, ["touch", str(sentinel)])

    run = subprocess.run(["sh", str(path)], capture_output=True, text=True)
    assert "USER-HOOK-RAN" in run.stdout, run.stderr
    for _ in range(60):
        if sentinel.exists():
            break
        time.sleep(0.05)
    assert sentinel.exists(), "the resync block did not run"


def test_a_hook_auryn_creates_has_lf_lines(tmp_path):
    """A hook Auryn creates went through text mode, so on Windows it came out CRLF -- the block line
    a syntax error to git's sh there. It is written byte for byte."""
    repo = _init_repo(tmp_path / "r")
    hooks.install(repo, ["true"])
    assert b"\r" not in (hooks.hooks_dir(repo) / "post-commit").read_bytes()


@pytest.mark.skipif(os.name == "nt",
                    reason="git runs the #!/bin/sh hook through git-for-windows' bundled sh, where the Windows "
                           "backslash path in it doesn't round-trip (as for test_hook_fires_on_commit)")
def test_one_crlf_line_in_an_lf_hook_leaves_the_block_lf(tmp_path):
    """One CRLF line in an LF hook turned the whole block CRLF: sh reads `(... &)\\r` as a syntax
    error, so neither the block nor the user's own line ran. The block's lines end like the shebang's."""
    repo = _init_repo(tmp_path / "r")
    path = hooks.hooks_dir(repo) / "post-commit"
    path.write_bytes(b"#!/bin/sh\necho USER-HOOK-RAN\r\n")
    path.chmod(0o755)
    sentinel = tmp_path / "fired"
    hooks.install(repo, ["touch", str(sentinel)])

    (repo / "b.txt").write_text("y")
    _git(repo, "add", "-A")
    commit = subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "second"],
                            check=True, capture_output=True, text=True)
    assert "USER-HOOK-RAN" in commit.stdout + commit.stderr, commit.stderr
    for _ in range(60):
        if sentinel.exists():
            break
        time.sleep(0.05)
    assert sentinel.exists(), "the resync block did not run"


def test_install_refuses_a_hooks_dir_that_is_a_symlink(tmp_path):
    """`.git/hooks -> ../githooks`: the older way to share tracked hooks, before `core.hooksPath`.
    It is refused like a redirected hooks path -- the block would land in the tracked directory."""
    repo = _init_repo(tmp_path / "r")
    shared = repo / "githooks"
    shared.mkdir()
    hooks_link = hooks.hooks_dir(repo)
    shutil.rmtree(hooks_link)
    hooks_link.symlink_to(shared)

    assert hooks.install(repo, ["true"]) == []
    assert list(shared.iterdir()) == []


def test_uninstall_leaves_a_hook_without_our_block_byte_for_byte(tmp_path):
    """The uninstall sweep reaches every registered repo -- also one that never got our hooks (a
    `save` / `manual` trigger, a refused hooks dir). A hook that isn't ours must not be rewritten,
    and a user's bare `#!/bin/sh` placeholder must not be deleted as if it had been ours."""
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    (d / "post-commit").write_text("#!/bin/sh\n")
    (d / "post-merge").write_bytes(b"\x7fELF\xff\xfe compiled hook")
    (d / "post-checkout").write_bytes(b"\x7fELF\x02\x01\x01\x00 compiled hook")  # decodes as UTF-8 all the same
    before = {n: (d / n).read_bytes() for n in ("post-commit", "post-merge", "post-checkout")}

    hooks.uninstall(repo)
    assert {n: (d / n).read_bytes() for n in before} == before
    assert not hooks.is_installed(repo)  # ...and the status check reads past the compiled hook

    # install skips the compiled hooks too, instead of crashing on one or writing into the other
    hooks.install(repo, ["true"])
    assert (d / "post-checkout").read_bytes() == before["post-checkout"]
    hooks.uninstall(repo)
    assert (d / "post-merge").read_bytes() == before["post-merge"]


def test_uninstall_removes_the_hooks_of_every_registered_repo(monkeypatch, tmp_path):
    """`auryn uninstall` reverses install: a hook left behind would run `auryn sync` on the next
    commit and recreate the home dir that was just removed."""
    from auryn.core.install import do_uninstall

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repos = [_init_repo(tmp_path / name) for name in ("a", "b")]
    users_hook = hooks.hooks_dir(repos[1]) / "post-commit"
    users_hook.write_text("#!/bin/sh\necho mine\n")
    users_hook.chmod(0o755)
    for repo in repos:
        app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
        hooks.install(repo, ["true"])
        assert hooks.is_installed(repo)

    real_uninstall = hooks.uninstall

    def fails_on_the_first(local_dir):  # e.g. a hook file it may not write
        if str(local_dir) == str(repos[0]):
            raise PermissionError("read-only hook")
        real_uninstall(local_dir)

    monkeypatch.setattr(hooks, "uninstall", fails_on_the_first)

    do_uninstall(purge=True, adapters=[])

    assert not hooks.is_installed(repos[1])  # one repo failing doesn't strand the next...
    assert users_hook.read_text() == "#!/bin/sh\necho mine\n"  # ...whose own hook body stays
    assert not (tmp_path / "home").exists()  # ...or the rest of the teardown


def test_uninstall_says_which_repo_still_carries_our_block(monkeypatch, tmp_path):
    """`uninstall --purge` removed ~/.auryn although a repo's hook kept our block -- its next commit
    recreates the home dir -- and only a log warning named the repo. The output says so too, and
    the exit code, for a script."""
    from click.testing import CliRunner

    from auryn.cli import cli

    home = tmp_path / "home"
    monkeypatch.setenv("AURYN_HOME", str(home))
    repo = _init_repo(tmp_path / "r")
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
    hook = hooks.hooks_dir(repo) / "post-commit"
    hook.write_text("#!/bin/sh\n# >>> auryn resync >>>\n(true >/dev/null 2>&1 &)\necho user-code\n")  # no end marker
    hook.chmod(0o755)

    res = CliRunner().invoke(cli, ["uninstall", "--purge", "--yes"])
    assert res.exit_code == 1, res.output
    assert f"git hooks of {repo}" in res.output and "by hand" in res.output
    assert not home.exists()


def test_a_hook_we_may_not_write_does_not_end_the_uninstall_sweep(monkeypatch, tmp_path):
    """A read-only post-commit raised out of the loop: the hooks after it kept their block, and
    `forget` dropped the repo from the registry all the same -- nothing left to retry from. The
    other hooks are cleaned first, `forget` stops before its delete, and the repo stays
    registered. (The refusal is simulated, so this holds when run as root too.)"""
    from click import ClickException

    from auryn.cli import _unhook_repo
    from auryn.core.install import do_uninstall

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    d = hooks.hooks_dir(repo)
    locked = d / "post-commit"
    locked.write_text("#!/bin/sh\necho mine\n")
    locked.chmod(0o755)
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
    hooks.install(repo, ["true"])
    real_write_text = Path.write_text

    def refuses_the_locked_hook(self, *args, **kwargs):
        if self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuses_the_locked_hook)

    with pytest.raises(PermissionError):
        hooks.uninstall(repo)
    assert [n for n in hooks.HOOKS if (d / n).exists()] == ["post-commit"]  # the rest are cleaned

    with pytest.raises(ClickException):  # `auryn forget`
        _unhook_repo(str(repo), None, None)
    assert app_config.get_repo(str(repo))
    app_config.set_resync_trigger("save")
    do_uninstall(adapters=[])
    assert app_config.get_repo(str(repo))
    assert app_config.load_config().resync_trigger == "save"  # the rest of config.toml stays as it was


def test_forget_cleans_the_hooks_before_its_delete_so_it_can_be_run_again(monkeypatch, tmp_path):
    """`forget` deleted the graph, then met a hook it couldn't clean: the repo stayed registered,
    but a second `forget` stopped at "no such graph" and never got to the hooks. The hooks now
    come first -- one that can't be cleaned stops `forget` with nothing deleted -- so running it
    again once the hook is fixed finishes the job."""
    from click.testing import CliRunner

    from auryn.cli import cli
    from auryn.core import lifecycle

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
    hooks.install(repo, ["true"])
    hook = hooks.hooks_dir(repo) / "post-commit"
    ours = hook.read_text()
    hook.write_text(ours.replace("# <<< auryn resync <<<\n", ""))  # its end marker, deleted by hand
    deleted = []
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: None)
    monkeypatch.setattr(lifecycle, "plan_forget", lambda client, graph, project: lifecycle.ForgetPlan(
        graph_name=graph, mode="drop_graph", project_name=None, languages=["python"], nodes=3))
    monkeypatch.setattr(lifecycle, "execute_forget",
                        lambda client, plan, source_roots=(): deleted.append(plan.graph_name))

    first = CliRunner().invoke(cli, ["forget", str(repo), "--yes"])
    assert first.exit_code == 1 and "Nothing was deleted" in first.output
    assert deleted == [] and app_config.get_repo(str(repo))

    hook.write_text(ours)  # the end marker is back
    second = CliRunner().invoke(cli, ["forget", str(repo), "--yes"])
    assert second.exit_code == 0, second.output
    assert len(deleted) == 1 and not app_config.get_repo(str(repo)) and not hooks.is_installed(repo)


def test_a_forget_whose_delete_fails_says_the_hooks_are_already_gone(monkeypatch, tmp_path):
    """The hooks come out ahead of `forget`'s delete: a delete that then failed left the repo
    registered but no longer resyncing on commit, and nothing said so."""
    from click.testing import CliRunner

    from auryn.cli import cli
    from auryn.core import lifecycle

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    repo = _init_repo(tmp_path / "r")
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(repo)))
    hooks.install(repo, ["true"])
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: None)
    monkeypatch.setattr("auryn.cli.connect_client", lambda config: None)
    monkeypatch.setattr(lifecycle, "plan_forget", lambda client, graph, project: lifecycle.ForgetPlan(
        graph_name=graph, mode="drop_graph", project_name=None, languages=["python"], nodes=3))

    def fails(client, plan, source_roots=()):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(lifecycle, "execute_forget", fails)

    res = CliRunner().invoke(cli, ["forget", str(repo), "--yes"])
    assert res.exit_code != 0
    assert f"hooks of {repo}" in res.output and "run `auryn forget` again" in res.output
    assert app_config.get_repo(str(repo)) and not hooks.is_installed(repo)


@pytest.mark.skipif(os.name == "nt",
                    reason="git runs the generated #!/bin/sh post-commit hook through git-for-windows' bundled "
                           "sh, where a Windows backslash path in the resync command doesn't round-trip; hook "
                           "install/content/uninstall is covered by test_hooks_install_chain_and_uninstall")
def test_hook_fires_on_commit(tmp_path):
    repo = _init_repo(tmp_path / "r")
    sentinel = tmp_path / "fired"
    hooks.install(repo, ["touch", str(sentinel)])

    (repo / "b.txt").write_text("y")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")  # post-commit runs our block (backgrounded)

    for _ in range(60):
        if sentinel.exists():
            break
        time.sleep(0.05)
    assert sentinel.exists(), "post-commit hook did not run the resync command"


def test_forget_hands_the_post_hooks_only_the_forgotten_projects_folders(tmp_path, monkeypatch):
    """`forget /path/A --project B`: A's folder is not B's source, so the post hooks must not get it
    (they would drop A's declarations); B's own registered folder is passed."""
    from types import SimpleNamespace

    from auryn.cli import _forgotten_roots

    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir()
    b.mkdir()
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(a), graph_name="g", project_name="A"))
    app_config.register_repo(app_config.RepoRegistration(local_dir=str(b), graph_name="g", project_name="B"))
    plan = SimpleNamespace(mode="project", project_name="B", graph_name="g")
    assert _forgotten_roots([str(a)], plan) == []
    assert _forgotten_roots([str(b)], plan) == [str(b)]
    assert _forgotten_roots([str(tmp_path / "unregistered")], plan) == []
    assert _forgotten_roots([str(a)], SimpleNamespace(mode="drop_graph", project_name=None, graph_name="g")) == [str(a)]
