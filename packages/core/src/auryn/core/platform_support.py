"""Where the local (bundled falkordb-lite) backend can and can't run.

falkordb-lite also ships builds only for Linux with glibc >= 2.34 and Apple-silicon macOS, so an
x86_64 macOS interpreter (Intel, or Rosetta on Apple silicon) and older-glibc Linux are excluded too
(see unsupported_platform()). Beyond that, the local backend is POSIX-only. Two independent reasons:

- falkordb-lite builds and runs a real ``redis-server`` via redislite, and FalkorDB itself is a
  Redis module (``.so``) -- there is no native-Windows ``redis-server`` to bundle.
- the daemon lifecycle in :mod:`auryn.core.server_manager` relies on ``fcntl``/``os.kill``/
  POSIX signals, none of which exist on native Windows.

WSL2 runs a *Linux* interpreter, so ``os.name`` there is ``"posix"`` and the local backend works
unchanged -- only native-Windows Python (``os.name == "nt"``) is excluded. Callers use
:func:`local_backend_supported` to gate the local path and steer a native-Windows user to a
remote backend (or WSL2), rather than letting an ``fcntl`` ImportError surface as a traceback.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys

# Native Windows Python. WSL2 is a Linux interpreter (os.name == "posix"), so it is NOT flagged
# here and the local backend runs there as on any Linux box.
IS_NATIVE_WINDOWS = os.name == "nt"

# An x86_64 macOS interpreter. falkordblite ships macOS builds for Apple silicon only (its older
# "Intel" wheels held arm64 binaries), so there is no embedded FalkorDB to fetch for it.
IS_INTEL_MAC = sys.platform == "darwin" and platform.machine() == "x86_64"

# Minimum glibc of falkordblite's Linux wheels (manylinux_2_34).
MIN_GLIBC = (2, 34)


def _rosetta() -> bool:
    """True for an x86_64 process translated by Rosetta on an Apple-silicon Mac."""
    try:
        out = subprocess.run(["sysctl", "-n", "sysctl.proc_translated"], capture_output=True,
                             text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out == "1"


def _linux_glibc() -> tuple[int, ...] | None:
    """The running glibc version on Linux, or None when it isn't Linux or can't be told (musl,
    an unusual libc): an unknown libc is never gated, so a working system is never blocked."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        value = os.confstr("CS_GNU_LIBC_VERSION") or ""  # e.g. "glibc 2.35"
    except (ValueError, OSError):
        return None
    name, _, version = value.partition(" ")
    if name != "glibc":
        return None
    try:
        return tuple(int(part) for part in version.split(".")[:2])
    except ValueError:
        return None


LINUX_GLIBC = _linux_glibc()

_REMOTE_OPTIONS = (
    "  * Point at a remote FalkorDB:\n"
    "      auryn install --backend remote --host HOST --port PORT\n"
    "  * Start one in Docker and point at it:\n"
    "      docker run -p 6379:6379 falkordb/falkordb\n"
    "      auryn install --backend remote --host localhost --port 6379"
)


def unsupported_platform() -> tuple[str, str | None] | None:
    """(where, local_alternative) when the local backend can't run here, else None. `where` names the
    platform for messages; `local_alternative` is a way to still run it locally, if there is one."""
    if IS_NATIVE_WINDOWS:
        return "native Windows", "run Auryn inside WSL2 (a Linux environment), where local works unchanged"
    if IS_INTEL_MAC:
        if _rosetta():
            return ("an x86_64 Python under Rosetta",
                    "use a native arm64 Python on this Apple-silicon Mac, where local works")
        return "Intel macOS", None
    if LINUX_GLIBC is not None and LINUX_GLIBC < MIN_GLIBC:
        found = ".".join(str(part) for part in LINUX_GLIBC)
        return (f"Linux with glibc {found} (falkordb-lite needs glibc 2.34+: Ubuntu 22.04, Debian 12, "
                "RHEL 9 or newer)", None)
    return None


def local_unsupported_message() -> str:
    """The full explanation + options for this platform (call only when unsupported)."""
    where, alternative = unsupported_platform() or ("this platform", None)
    lines = [f"The local (bundled falkordb-lite) backend isn't supported on {where}. Options:"]
    if alternative:
        lines.append(f"  * {alternative[0].upper()}{alternative[1:]}.")
    return "\n".join(lines) + "\n" + _REMOTE_OPTIONS


def local_backend_supported() -> bool:
    """False where the local backend cannot run (native Windows, x86_64 macOS, Linux with glibc
    older than 2.34); True everywhere else (Linux, Apple-silicon macOS, WSL2 -- which presents as
    Linux)."""
    return unsupported_platform() is None
