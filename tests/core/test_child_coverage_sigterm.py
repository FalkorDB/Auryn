"""A measured child's SIGTERM handler runs even when the signal lands while its main thread is
about to block in C (#1279): a pool worker taking its queue's lock, which `Pool.terminate()` holds
for good, never returns to run a handler the C-level one has already taken the signal for."""

import shutil
import signal
import subprocess
import sys
import textwrap

import pytest

from auryn.core import child_coverage

pytestmark = pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="POSIX signals (Windows has no SIGTERM handler)")

# The signal goes to another thread of the child: its C-level handler runs there and the main
# thread, blocked on a lock no one releases, is never interrupted -- the state a SIGTERM that lands
# just before `sem_wait` leaves. The handler has nothing to save here (no coverage runs) and dies.
CHILD = textwrap.dedent("""
    import multiprocessing, signal, sys, threading, time
    sys.path.insert(0, {where!r})
    import auryn_childcov as child_coverage
    child_coverage._on_sigterm()
    lock = multiprocessing.Lock()
    lock.acquire()

    def other():
        time.sleep(0.3)
        signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
    threading.Thread(target=other).start()
    print("blocking", flush=True)
    lock.acquire()
    print("woke", flush=True)
""")


def _run(code: str, tmp_path) -> subprocess.CompletedProcess:
    """`code` in a Python of its own, with the module as `coverage collect` hands it to the run's
    children (copied, imported with no Auryn on the path)."""
    shutil.copy(child_coverage.__file__, tmp_path / "auryn_childcov.py")
    return subprocess.run([sys.executable, "-c", code.format(where=str(tmp_path))], capture_output=True, text=True,
                          timeout=60)


def test_a_sigterm_taken_off_the_main_thread_still_ends_the_process(tmp_path):
    res = _run(CHILD, tmp_path)
    assert res.returncode == -signal.SIGTERM, (res.returncode, res.stdout, res.stderr)
    assert res.stdout.split() == ["blocking"]


def test_a_forked_child_of_a_watched_process_wakes_its_own_watch_only(tmp_path):
    """A child forked from a watched process shares its wakeup pipe: its signals must not wake the
    parent's watch (which would then terminate the parent)."""
    code = textwrap.dedent("""
        import os, signal, sys, time
        sys.path.insert(0, {where!r})
        import auryn_childcov as child_coverage
        child_coverage._on_sigterm()
        pid = os.fork()
        if pid == 0:
            child_coverage._on_sigterm()  # as a forked multiprocessing child does
            time.sleep(30)
            os._exit(0)
        time.sleep(0.5)
        os.kill(pid, signal.SIGTERM)
        _, status = os.waitpid(pid, 0)
        time.sleep(1)  # the parent's watch would have re-sent it SIGTERM by now
        print("child", os.waitstatus_to_exitcode(status), "parent alive", flush=True)
    """)
    res = _run(code, tmp_path)
    assert res.stdout.split() == ["child", str(-signal.SIGTERM), "parent", "alive"], (res.returncode, res.stdout, res.stderr)
