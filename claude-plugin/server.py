"""Start the locked Auryn MCP server in Claude Code's project directory.

`uv run --isolated` installs the lockfile into a temporary environment that uv deletes when this
server exits. Auryn starts detached processes (the save watcher, its resyncs, background
workers) with `sys.executable`, and they outlive the server. So, before starting Auryn, the
server copies that environment once to `~/.auryn/plugin-envs/<key>` (hard links where possible)
and restarts itself from the copy. The key hashes the lockfile and the base interpreter, so a
plugin update gets a new copy and a running process never sees its environment change.

With arguments, it runs that Auryn CLI command from the copy instead of the MCP server.
"""

import hashlib
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent


def _envs_root() -> Path:
    from auryn.core.home import home_dir

    return home_dir() / "plugin-envs"


def _env_key(prefix: Path) -> str:
    # Skip copies made before cache-safe links or quoted console scripts.
    digest = hashlib.sha256(b"hardlink-v3\0")
    digest.update((PLUGIN / "uv.lock").read_bytes())
    digest.update((prefix / "pyvenv.cfg").read_bytes())  # the base interpreter and its version
    return digest.hexdigest()[:16]


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _shell_shebang(quoted_python: bytes) -> bytes:
    return b"#!/bin/sh\n'''exec' " + quoted_python + b" \"$0\" \"$@\"\n' '''\n"


def _retarget_scripts(env: Path, old: Path, new: Path) -> None:
    """Point uv's Python console scripts at `new` without modifying the hard-linked originals."""
    old_python = os.fsencode(old / "bin" / "python")
    # uv emits either a direct shebang or a single-quoted shell trampoline.
    old_shebangs = b"#!" + old_python + b"\n", _shell_shebang(
        b"'" + old_python.replace(b"'", b"'\"'\"'") + b"'",
    )
    quoted = os.fsencode(shlex.quote(str(new / "bin" / "python")))
    # Escape literal backslashes in both the shell command and Python's triple-quoted block.
    new_shebang = _shell_shebang(quoted.replace(b"\\", b"'\\\\'"))
    for script in (env / "bin").iterdir():
        if script.is_symlink() or not script.is_file():
            continue
        content = script.read_bytes()
        for shebang in old_shebangs:
            if content.startswith(shebang):
                mode = script.stat().st_mode
                script.unlink()
                script.write_bytes(new_shebang + content[len(shebang):])
                script.chmod(mode)
                break


def durable_env() -> Path | None:
    """The durable copy of the running environment, created if missing. None when there is
    nothing to copy: not in a virtual environment, or already running from a copy."""
    prefix = Path(sys.prefix)
    if os.name != "posix" or prefix == Path(sys.base_prefix):
        return None
    root = _envs_root()
    if prefix.resolve().parent == root.resolve():
        return None
    target = root / _env_key(prefix)
    if (target / "pyvenv.cfg").is_file():
        return target
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
    try:
        env = staging / "env"
        shutil.copytree(prefix, env, symlinks=True, copy_function=_link_or_copy)
        _retarget_scripts(env, prefix, target)
        try:
            env.rename(target)
        except OSError:
            if not (target / "pyvenv.cfg").is_file():  # else another session finished first
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return target


def _restart_from(env: Path) -> None:
    old_bin, new_bin = str(Path(sys.prefix) / "bin"), str(env / "bin")
    path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(new_bin if p == old_bin else p for p in path)
    os.environ["VIRTUAL_ENV"] = str(env)
    python = str(env / "bin" / "python")
    os.execv(python, [python, str(PLUGIN / "server.py"), *sys.argv[1:]])


def main() -> None:
    try:
        env = durable_env()
    except OSError as exc:
        raise SystemExit(f"auryn plugin: could not prepare the durable Python environment: {exc}") from exc
    if env is not None:
        _restart_from(env)

    from auryn.cli import cli

    # Arguments run that Auryn command from the durable copy, so hooks it rewrites keep working.
    args = sys.argv[1:]
    if not args:
        # uv starts in the plugin directory. Auryn resolves relative tool paths against cwd.
        if project_dir := os.environ.get("CLAUDE_PROJECT_DIR"):
            os.chdir(project_dir)
        args = ["mcp"]
    cli(args, prog_name="auryn")


if __name__ == "__main__":
    main()
