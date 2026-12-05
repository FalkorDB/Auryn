"""Where the local (bundled falkordb-lite) backend can and can't run.

Intel macOS is excluded because falkordb-lite has no build for it (see IS_INTEL_MAC). Beyond that,
the local backend is POSIX-only. Two independent reasons:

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
import sys

# Native Windows Python. WSL2 is a Linux interpreter (os.name == "posix"), so it is NOT flagged
# here and the local backend runs there as on any Linux box.
IS_NATIVE_WINDOWS = os.name == "nt"

# An Intel (x86_64) macOS interpreter. falkordblite ships macOS builds for Apple silicon only (its
# older "Intel" wheels held arm64 binaries), so there is no embedded FalkorDB to fetch.
IS_INTEL_MAC = sys.platform == "darwin" and platform.machine() == "x86_64"

_REMOTE_OPTIONS = (
    "  * Point at a remote FalkorDB:\n"
    "      auryn install --backend remote --host HOST --port PORT\n"
    "  * Start one in Docker and point at it:\n"
    "      docker run -p 6379:6379 falkordb/falkordb\n"
    "      auryn install --backend remote --host localhost --port 6379"
)

_WINDOWS_MESSAGE = (
    "The local (bundled falkordb-lite) backend isn't supported on native Windows -- it needs a "
    "POSIX redis-server. Options:\n"
    "  * Run Auryn inside WSL2 (a Linux environment) -- local works there unchanged.\n"
    + _REMOTE_OPTIONS
)

_INTEL_MAC_MESSAGE = (
    "The local (bundled falkordb-lite) backend isn't supported on Intel macOS -- falkordb-lite "
    "ships macOS builds for Apple silicon only. Options:\n" + _REMOTE_OPTIONS
)

LOCAL_UNSUPPORTED_MESSAGE = _INTEL_MAC_MESSAGE if IS_INTEL_MAC else _WINDOWS_MESSAGE


def local_backend_supported() -> bool:
    """False where the local backend cannot run (native Windows, Intel macOS); True everywhere
    else (Linux, Apple-silicon macOS, and WSL2 -- which presents as Linux)."""
    return not (IS_NATIVE_WINDOWS or IS_INTEL_MAC)
