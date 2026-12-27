"""On-demand ingestor plugins: the core's catalog of official `auryn-<lang>` packages,
and the installer that pulls one from PyPI when a repo contains a file type no installed
plugin claims.

Together with the entry-point discovery in registry.py this closes the "lazy" loop: the
core ships knowing only *which package provides which language* (this catalog, no heavy
deps), detects the languages actually present in a repo, installs just those, and
re-discovers them.

Auto-install is OPT-OUT: on by default (so a repo "just works" for any catalogued
language), disabled per call (`auto_install=False`) or via `AURYN_AUTO_INSTALL=0`.

SECURITY / REPRODUCIBILITY: installing a plugin also (on the next discovery) IMPORTS and
runs third-party code, and mutates the environment non-deterministically. The guardrails
that make a default-on policy defensible: only the vetted **catalog** packages below are
ever installed (never an arbitrary/attacker-supplied name), every install is logged and
surfaced in the ingest report, and it's one flag to turn off. Production should still pin
plugin versions rather than float.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

logger = logging.getLogger("auryn.plugins")

# suffix -> the PyPI package that provides an ingestor for it. The core's only knowledge of
# languages it doesn't itself carry; extend this as `auryn-<lang>` packages are published.
PLUGIN_PACKAGES: dict[str, str] = {
    ".c": "auryn-c",
    ".h": "auryn-c",
    ".cpp": "auryn-cpp",
    ".cc": "auryn-cpp",
    ".cxx": "auryn-cpp",
    ".c++": "auryn-cpp",
    ".hpp": "auryn-cpp",
    ".hh": "auryn-cpp",
    ".hxx": "auryn-cpp",
    ".h++": "auryn-cpp",
    ".ipp": "auryn-cpp",
    ".tpp": "auryn-cpp",
    ".inl": "auryn-cpp",
    ".cu": "auryn-cuda",
    ".cuh": "auryn-cuda",
    ".cs": "auryn-csharp",
    ".cshtml": "auryn-csharp",
    ".go": "auryn-go",
    ".rs": "auryn-rust",
    ".java": "auryn-java",
    ".jl": "auryn-julia",
    ".lean": "auryn-lean",
    ".rb": "auryn-ruby",
    ".tcl": "auryn-tcl",
    ".php": "auryn-php",
    ".ts": "auryn-typescript",
    ".tsx": "auryn-typescript",
    ".mts": "auryn-typescript",
    ".cts": "auryn-typescript",
    ".js": "auryn-typescript",    # the TypeScript plugin owns the whole JS/TS family (no auryn-javascript)
    ".jsx": "auryn-typescript",
    ".mjs": "auryn-typescript",
    ".cjs": "auryn-typescript",
    ".py": "auryn-python",
    ".kt": "auryn-kotlin",
    ".kts": "auryn-kotlin",
    ".swift": "auryn-swift",
    ".sh": "auryn-bash",
    ".bash": "auryn-bash",
}


def auto_install_enabled(explicit: bool | None) -> bool:
    """Resolve the opt-OUT policy: default ON. An explicit True/False wins; otherwise
    AURYN_AUTO_INSTALL can turn it off (0/false/no/off); anything else leaves it on."""
    if explicit is not None:
        return explicit
    return os.environ.get("AURYN_AUTO_INSTALL", "").strip().lower() not in ("0", "false", "no", "off")


def packages_for_suffixes(suffixes: set[str]) -> dict[str, str]:
    """Which catalog packages provide the given (unclaimed) suffixes -> {package: reason}.
    Deduplicated by package (`.c` and `.h` both map to auryn-c)."""
    out: dict[str, str] = {}
    for suffix in suffixes:
        pkg = PLUGIN_PACKAGES.get(suffix)
        if pkg:
            out.setdefault(pkg, suffix)
    return out


def _install_command(*args: str) -> list[str]:
    """Prefer the project's toolchain (`uv pip install`) when available, else pip. Both forms target
    the RUNNING interpreter explicitly (`--python sys.executable` / `sys.executable -m pip`) so a
    runtime auto-install lands in the environment auryn is actually running from -- including an
    isolated `uv tool install` venv, where a bare `uv pip install` would target the current project's
    venv (or none) instead, leaving the package unimportable this process. `uv` refuses to touch a
    non-venv (system/global) interpreter without `--system`, so add it when sys.executable isn't in a
    venv."""
    if shutil.which("uv"):
        cmd = ["uv", "pip", "install", "--python", sys.executable]
        if sys.prefix == sys.base_prefix:  # system/global interpreter, not a virtualenv
            cmd.append("--system")
        return [*cmd, *args]
    return [sys.executable, "-P", "-m", "pip", "install", *args]  # -P: see auryn/__main__.py


def install_plugin(package: str, label: str = "plugin") -> bool:
    """Install `package` into the running environment and invalidate import caches so it (an
    ingestor plugin, or an optional runtime dependency) is importable this process. Returns
    True on success. See the module docstring for the security posture -- callers must have
    opted in before calling this, and `package` must be a vetted/hardcoded name, never
    user-supplied.

    A catalog plugin never moves an auryn-* package that is already installed (this process may
    have imported it, e.g. auryn-cuda's pin on auryn-cpp): those are held at their versions with a
    constraints file. It tries the core's version first (a release ships every plugin at it), then
    the newest version that fits, for when the core's version of the plugin was not published."""
    if package not in PLUGIN_PACKAGES.values():
        return _run_install(package, label)
    installed = {
        dist.metadata["Name"].lower(): dist.version
        for dist in importlib.metadata.distributions()
        if dist.metadata["Name"].lower().startswith("auryn-")
    }
    with tempfile.TemporaryDirectory() as tmp:
        constraints = Path(tmp, "constraints.txt")
        constraints.write_text("".join(f"{name}=={version}\n" for name, version in installed.items()))
        core = installed.get("auryn-core")
        pinned = f"{package}=={core}"
        if core and _run_install(pinned, label, "-c", str(constraints), failure_level=logging.INFO):
            return True
        if core:
            logger.warning("Could not install %r; trying the newest %s that fits", pinned, package)
        return _run_install(package, label, "-c", str(constraints))


def _run_install(package: str, label: str, *options: str, failure_level: int = logging.ERROR) -> bool:
    cmd = _install_command(package, *options)
    logger.warning("Auto-installing %s %r via: %s", label, package, " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        output = (result.stderr or result.stdout).strip()[:500]
        logger.log(failure_level, "Could not install %r: %s", package, output)
        return False
    importlib.invalidate_caches()
    from auryn.core.registry import forget_entry_points

    forget_entry_points()  # the new plugin's entry points: discovery scans them again
    logger.info("Installed %s %r", label, package)
    return True


def ensure_importable(module: str, pip_spec: str | None = None, *, auto_install: bool | None = None):
    """Import and return `module`, auto-installing `pip_spec` (default: `module`) on demand if
    it's missing -- same opt-OUT policy as plugin install (on by default; off via
    AURYN_AUTO_INSTALL=0 or auto_install=False). Raises a clear, actionable ImportError if
    the module can't be made importable.

    This is what lets heavy, optional runtime *drivers* (oracledb, sqlalchemy) live behind a
    packaging extra without the file-based ingestors ever carrying them: a lean install omits
    them, and the first live run pulls just the one needed -- no manual pip step. The pip spec
    is always hardcoded by the caller (never derived from untrusted input), so the security
    posture matches install_plugin (see module docstring).

    A spec with a `>=` floor is also enforced on an install that is already there: an older
    version is upgraded (same opt-out), or, when that is off or fails, kept with a warning naming
    the upgrade -- e.g. falkordblite below 0.13.1 can't start its server on Ubuntu 22.04."""
    spec = pip_spec or module
    _ensure_version_floor(spec, auto_install, module)
    try:
        return importlib.import_module(module)
    except ImportError:
        pass

    if not auto_install_enabled(auto_install):
        raise ImportError(
            f"'{module}' is required for this ingestor but is not installed, and auto-install "
            f"is disabled (AURYN_AUTO_INSTALL=0). Install it with:  pip install '{spec}'  "
            f"(or the packaged extra, e.g.  pip install 'auryn-oracle[live]')."
        )
    if not install_plugin(spec, label="dependency"):
        raise ImportError(
            f"Auto-install of '{spec}' failed (see the log above for pip's error). Install it "
            f"manually with:  pip install '{spec}'."
        )
    return importlib.import_module(module)


def _version_floor(spec: str) -> tuple[str, tuple[int, ...]] | None:
    """(distribution, floor) for a plain `name>=X.Y.Z` spec; None for anything else (no floor,
    or a form this deliberately simple check doesn't parse -- those are never enforced)."""
    match = re.fullmatch(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*>=\s*(\d+(?:\.\d+)*)\s*", spec)
    if not match:
        return None
    return match.group(1), tuple(int(part) for part in match.group(2).split("."))


def _satisfies(version: str, minimum: tuple[int, ...]) -> bool:
    """Whether `version` meets the `>=` floor `minimum`, by its numeric release. As in PEP 440, a
    pre-release or dev build of the floor release itself ('0.13.1rc1', '0.13.1.dev2' for >=0.13.1)
    is below it; a post-release ('0.13.1.post1') or local build ('0.13.1+abc') is not."""
    match = re.match(r"\d+(?:\.\d+)*", version)
    if not match:
        return False
    release = tuple(int(part) for part in match.group(0).split("."))
    width = max(len(release), len(minimum))
    release, floor = release + (0,) * (width - len(release)), minimum + (0,) * (width - len(minimum))
    if release != floor:
        return release > floor
    suffix = version[match.end():].lower().lstrip(".-_")
    return not re.match(r"(a|alpha|b|beta|c|rc|pre|preview|dev)\d*", suffix)


_WINDOWS_SHELL_SPECIAL = set(' \t<>|&^()%!;,"\'')


def _shell_command(argv: list[str], *, windows: bool | None = None) -> str:
    """`argv` quoted for copy-paste into the user's shell (`>=` must not become a redirect).
    On Windows, double-quote any argument with a cmd.exe/PowerShell metacharacter (list2cmdline
    only quotes whitespace, so it would leave `pkg>=1.0` bare)."""
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return shlex.join(argv)
    return " ".join(
        '"' + arg.replace('"', '\\"') + '"' if not arg or set(arg) & _WINDOWS_SHELL_SPECIAL else arg
        for arg in argv
    )


def _ensure_version_floor(spec: str, auto_install: bool | None, module: str | None = None) -> None:
    """Upgrade an installed distribution that is older than `spec`'s `>=` floor. Checked BEFORE the
    import, so the upgraded code is what gets imported. Never raises: an old version that can't be
    upgraded is kept (it may work fine elsewhere) and a warning names the fix."""
    floor = _version_floor(spec)
    if floor is None:
        return
    name, minimum = floor
    try:
        installed = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return  # not installed: the import fails and the regular install path handles it
    if _satisfies(installed, minimum):
        return
    if auto_install_enabled(auto_install):
        try:
            upgraded = install_plugin(spec, label="dependency")
        except OSError as exc:  # the installer itself couldn't start (e.g. a broken uv launcher)
            logger.warning("Could not run the installer to upgrade %s: %s", name, exc)
            upgraded = False
        if upgraded:
            if module is not None and module in sys.modules:
                # already imported earlier in this process: the old code stays loaded until restart
                logger.warning("Upgraded %s %s -> %r; restart Auryn to use the new version.",
                               name, installed, spec)
            else:
                logger.info("Upgraded %s %s -> %r", name, installed, spec)
            return
    logger.warning(
        "%s %s is installed but Auryn needs %r; continuing with %s. Upgrade it in Auryn's own "
        "environment with:  %s",
        name, installed, spec, installed, _shell_command(_install_command("-U", spec)),
    )
