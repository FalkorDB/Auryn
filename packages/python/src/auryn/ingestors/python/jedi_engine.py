"""Jedi-backed semantic oracle -- the default deep engine for Python.

Jedi is a pure-Python, pip-installable static-analysis library (the engine behind many
IDEs). It runs in-process, so unlike an out-of-process type checker it needs no second
runtime, no build step, and no vendored toolchain -- `uv sync` gets it. This oracle wraps
a Jedi `Project` + per-file `Script`s and answers the two queries resolution.py needs:
inferred types at a position, and the resolved dotted target of a call.

Jedi reads source from disk, so the caller materializes a working tree first (git_sync's
_jedi_sync_at) and hands this oracle that directory; module paths are repo-relative under it.
"""

from __future__ import annotations

import concurrent.futures
import logging
import multiprocessing
import os
from collections.abc import Sequence
from pathlib import Path
from threading import TIMEOUT_MAX

import jedi

from auryn.core.parallel import make_process_pool, resolve_workers
from auryn.ingestors.python.raw_model import RawFunction, RawModule

logger = logging.getLogger(__name__)


def _dotted_by_file(source_dir: str, modules: Sequence[RawModule]) -> dict[str, str]:
    """Absolute file path (the form Jedi reports as a definition's `module_path`) -> the
    dotted name the ast pass gave that file."""
    root = Path(source_dir).absolute()
    return {str(root / m.path): m.dotted for m in modules}


def _callee_name(full_name: str, module_name: str, module_path: str, dotted_by_file: dict[str, str]) -> str:
    """Jedi's dotted name for a callee, re-anchored at the name the ast pass gave the file
    defining it. Jedi names a module by its path under the *project* root (`src/pkg/db.py`
    -> 'src.pkg.db'); ids.dotted_module_path anchors it at its *import* root ('pkg.db'), and
    that is the name resolution's index is keyed by -- left as-is, a same-module or
    relative-import callee in a `src/` layout misses the index and degrades to an
    `extern://` placeholder. A callee defined outside the project keeps Jedi's name, and so
    does one Jedi names as an importer spelled it rather than under its module (it stopped at
    an import inside a project file) -- there is no module prefix to swap."""
    dotted = dotted_by_file.get(module_path)
    if dotted is None or not (full_name + ".").startswith(module_name + "."):
        return full_name
    return dotted + full_name[len(module_name):]


class JediOracle:
    """Implements resolution.SemanticOracle over a materialized source directory. `modules` are
    the parsed modules of the same ingest: callee names are re-anchored at the dotted names the
    ast pass gave them (see _callee_name). Without them every callee keeps Jedi's own name."""

    def __init__(self, source_dir: str, modules: Sequence[RawModule] = ()):
        self._root = Path(source_dir)
        self._project = jedi.Project(path=str(self._root))
        self._scripts: dict[str, jedi.Script] = {}
        self._dotted_by_file = _dotted_by_file(source_dir, modules)

    def _script(self, module_path: str) -> jedi.Script:
        script = self._scripts.get(module_path)
        if script is None:
            script = jedi.Script(path=str(self._root / module_path), project=self._project)
            self._scripts[module_path] = script
        return script

    def infer_type(self, module_path: str, line: int, col: int) -> str | None:
        """The inferred type name at (line, col), e.g. 'str' / 'list' / 'Widget'. Jedi
        returns nothing for an un-inferrable name (unannotated param with no usable info),
        which becomes an honest `unresolved` in the graph."""
        if not line:
            return None
        try:
            for d in self._script(module_path).infer(line, col):
                if d.name:
                    return d.name
        except Exception as e:  # jedi can raise on odd positions; degrade to unresolved
            logger.debug("jedi.infer failed at %s:%d:%d (%s)", module_path, line, col, e)
        return None

    def resolve_call(self, module_path: str, line: int, col: int) -> str | None:
        """The callee's dotted full name at (line, col) via goto, following imports --
        reaches receiver-typed calls (`conn.execute` -> 'app.db.Connection.execute') as
        well as bare names. Returns None when Jedi can't bind it (dynamic dispatch)."""
        if not line:
            return None
        try:
            for d in self._script(module_path).goto(line, col, follow_imports=True):
                if d.full_name:
                    return _callee_name(d.full_name, d.module_name, str(d.module_path), self._dotted_by_file)
        except Exception as e:
            logger.debug("jedi.goto failed at %s:%d:%d (%s)", module_path, line, col, e)
        return None


# -- parallel precompute -----------------------------------------------------------
#
# Jedi inference at every position is the ingestor's dominant cost (~130x the ast engine).
# It parallelizes cleanly: each file's queries are independent, so we fan the per-file Jedi
# work out across a process pool, then hand resolution.py a pure dict-lookup oracle. This is
# the same shape as the C# ingestor's ProcessPoolExecutor per-file parsing.


class PrecomputedOracle:
    """resolution.SemanticOracle backed by maps filled up front (in parallel), so
    resolution itself does no Jedi work -- just O(1) lookups keyed by (path, line, col)."""

    def __init__(self, types: dict[tuple[str, int, int], str], calls: dict[tuple[str, int, int], str]):
        self._types = types
        self._calls = calls

    def infer_type(self, module_path: str, line: int, col: int) -> str | None:
        return self._types.get((module_path, line, col))

    def resolve_call(self, module_path: str, line: int, col: int) -> str | None:
        return self._calls.get((module_path, line, col))


def _collect_queries(module: RawModule) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """The exact positions resolution.py will query the oracle at for this module -- must
    mirror resolution's oracle calls: infer_type at each *unannotated* attribute/param name,
    resolve_call at each call. (Querying a superset of attributes is harmless -- dedup on the
    resolution side just reads back the ones it needs.)"""
    type_positions: list[tuple[int, int]] = []
    call_positions: list[tuple[int, int]] = []

    def do_func(fn: RawFunction) -> None:
        for p in fn.params:
            if p.annotation is None:
                type_positions.append((p.name_line, p.name_col))
        for c in fn.calls:
            call_positions.append((c.line, c.col))
        for nested in fn.nested:  # nested defs are their own nodes -- query Jedi at their positions too
            do_func(nested)

    def do_class(cls) -> None:
        for a in cls.class_attrs:
            if a.annotation is None:
                type_positions.append((a.name_line, a.name_col))
        for method in cls.methods:
            for a in method.self_attrs:
                if a.annotation is None:
                    type_positions.append((a.name_line, a.name_col))
            do_func(method)
        for nested in cls.nested:
            do_class(nested)

    for fn in module.functions:
        do_func(fn)
    for cls in module.classes:
        do_class(cls)
    for c in module.calls:  # module-scope (top-level) calls -- resolved like a function body (#785)
        call_positions.append((c.line, c.col))
    return type_positions, call_positions


def _infer_one(script: "jedi.Script", type_positions, call_positions):
    types: dict[tuple[int, int], str] = {}
    for line, col in type_positions:
        if not line:
            continue
        try:
            for d in script.infer(line, col):
                if d.name:
                    types[(line, col)] = d.name
                    break
        except Exception:
            pass
    calls: dict[tuple[int, int], tuple[str, str, str]] = {}
    for line, col in call_positions:
        if not line:
            continue
        try:
            for d in script.goto(line, col, follow_imports=True):
                if d.full_name:
                    calls[(line, col)] = (d.full_name, d.module_name, str(d.module_path))
                    break
        except Exception:
            pass
    return types, calls


def _infer_worker(payload):
    """Runs in a pool worker: answer the queries for a *batch* of files against ONE Jedi
    project, so its in-memory cross-module analysis is reused across the batch (files in a
    batch are same-package neighbours). Takes/returns only picklable primitives."""
    source_dir, batch = payload
    project = jedi.Project(path=source_dir)
    out = []
    for module_path, type_positions, call_positions in batch:
        script = jedi.Script(path=str(Path(source_dir) / module_path), project=project)
        types, calls = _infer_one(script, type_positions, call_positions)
        out.append((module_path, types, calls))
    return out


# Small contiguous batches: big enough that a worker's Jedi project caches shared imports
# across a handful of same-package files, small enough that there are many more tasks than
# workers so the pool load-balances dynamically (a few files carry very heavy inference, and
# a few huge static chunks would let one straggler gate the whole wall-time).
_BATCH_SIZE = 8


def _batches(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


_STALL_SECONDS = 900.0  # no batch finished for this long -> the pool is wedged, not slow


def _stall_seconds() -> float:
    """AURYN_POOL_STALL_SECONDS when it is a positive number wait() can take, else the default
    (`inf` or anything past threading.TIMEOUT_MAX overflows wait(), and 0/negative/nan would
    abandon every pool at once)."""
    try:
        value = float(os.environ.get("AURYN_POOL_STALL_SECONDS", ""))
    except ValueError:
        return _STALL_SECONDS
    return value if 0 < value <= TIMEOUT_MAX else _STALL_SECONDS


def _run_pool(source_dir: str, payloads: list, workers: int) -> list:
    """Run the batches on a process pool, in input order. If no batch finishes for
    `_stall_seconds()` (workers that never started or wedged: the pass used to sit at 0% CPU
    forever), abandon the pool and run the unfinished batches inline -- slower, but it finishes."""
    stall = _stall_seconds()
    # Preload this module (it imports jedi) into the forkserver control process so workers
    # inherit the heavy import via COW instead of re-importing it each -- see core.parallel.
    pool = make_process_pool(workers, preload=[__name__])
    abandoned = False
    try:
        futures = [pool.submit(_infer_worker, p) for p in payloads]
        finished = [True] * len(futures)
        pending = set(futures)
        while pending:
            done, pending = concurrent.futures.wait(
                pending, timeout=stall, return_when=concurrent.futures.FIRST_COMPLETED)
            if not done:
                finished = [f.done() for f in futures]
                logger.warning("Jedi worker pool (%d workers) made no progress for %.3gs; running its %d "
                               "unfinished batch(es) inline on one worker instead",
                               workers, stall, finished.count(False))
                abandoned = True
                _abandon(pool)
                break
        out: list = []
        for f, ok, payload in zip(futures, finished, payloads):
            out.extend(f.result() if ok else _infer_worker(payload))
        return out
    finally:
        if not abandoned:
            pool.shutdown(wait=True, cancel_futures=True)


_ABANDON_GRACE_SECONDS = 5.0


def _abandon(pool) -> None:
    """Stop a wedged pool without waiting on it, so neither the pass nor interpreter exit blocks.

    Cancel queued work and kill the workers (read first: shutdown() drops the pool's process
    table). A worker's death normally reaches the pool through the forkserver, and its manager
    thread then marks the pool broken and exits. If the forkserver itself is wedged -- the state
    seen in the field: no workers, pool still waiting -- the manager thread never hears of it and
    interpreter exit would join it forever, so the forkserver is killed as a last resort, unless
    another pool still uses it; the pool then sees every worker gone and tears down, and
    multiprocessing restarts the forkserver on its next use."""
    procs = list((getattr(pool, "_processes", None) or {}).values())
    manager = getattr(pool, "_executor_manager_thread", None)
    # Why the pool stopped, read before anything is killed: an exit code of None is a worker alive
    # but stuck, a negative one a worker killed by that signal (-9: the OOM killer, say), and no
    # workers at all is a pool whose workers never started.
    logger.warning("Jedi worker pool stalled; worker exit codes: %s", _exit_codes(procs))
    pool.shutdown(wait=False, cancel_futures=True)
    for proc in procs:
        try:
            # is_alive() polls first: a forkserver worker is reaped by the forkserver, so its pid
            # can be free (and reused) while our Process object still has no exit code
            if proc.is_alive():
                proc.kill()
        except Exception as exc:  # already gone, or not ours to signal: nothing left to stop
            logger.debug("could not kill Jedi worker %s: %s", getattr(proc, "pid", "?"), exc)
    if manager is None:
        return
    manager.join(_ABANDON_GRACE_SECONDS)
    if manager.is_alive():
        if _forkserver_in_use_elsewhere(manager, procs):
            # the forkserver is shared: killing it would break every other user in the process
            logger.warning("Jedi worker pool did not shut down and other process pools or child "
                           "processes are running; "
                           "leaving the forkserver alone, so the process may not exit on its own")
            return
        _kill_forkserver()
        manager.join(_ABANDON_GRACE_SECONDS)
        if manager.is_alive():
            logger.warning("Jedi worker pool did not shut down; the process may not exit on its own")


def _exit_codes(procs) -> str:
    """`pid 101: None, pid 102: -9` for the log line `_abandon` writes, or `no workers`."""
    parts = []
    for proc in procs:
        try:
            code = proc.exitcode
        except Exception as exc:  # a Process we can no longer poll
            code = f"unknown ({exc})"
        parts.append(f"pid {getattr(proc, 'pid', '?')}: {code}")
    return ", ".join(parts) or "no workers"


def _forkserver_in_use_elsewhere(manager, procs) -> bool:
    """True when anything else in this process may be using the forkserver: another
    ProcessPoolExecutor with a live manager thread, or a live forkserver-started child process that
    is not one of this pool's workers (a multiprocessing.Pool's workers, a Process from a forkserver
    context). Workers are matched by object, not pid, since a killed worker's pid can be reused; a
    child whose start method can't be told is counted, to stay on the safe side.

    This is a snapshot taken right before the kill. A pool that starts in the moment between the
    two can't be ruled out without a lock every forkserver user in the process would have to take,
    which code outside Auryn never would; the kill runs only after a full stall timeout plus the
    grace period, when the alternative is a process that never exits."""
    try:
        import concurrent.futures.process

        wakeups = concurrent.futures.process._threads_wakeups
        if any(t is not manager and t.is_alive() for t in list(wakeups)):
            return True
        ours = {id(p) for p in procs}
        return any(id(c) not in ours and _started_by_forkserver(c) for c in multiprocessing.active_children())
    except Exception:
        return True  # can't tell: don't risk breaking another user


def _started_by_forkserver(child) -> bool:
    """True unless the child is known to have been started without the forkserver (fork, spawn)."""
    popen = getattr(child, "_popen", None)
    return popen is None or type(popen).__module__ == "multiprocessing.popen_forkserver"


def _kill_forkserver() -> None:
    """SIGKILL this process's forkserver without risking a recycled pid. The forkserver is our own
    child, so its pid stays taken until it is reaped, and multiprocessing reaps it only inside
    ensure_running(), under the lock held here while the pid is read and signalled (it clears the
    pid in the same step). If that lock can't be had, nothing is killed."""
    try:
        import multiprocessing.forkserver
        import signal  # here, not at the top: only POSIX has SIGKILL

        server = multiprocessing.forkserver._forkserver
        if not server._lock.acquire(timeout=_ABANDON_GRACE_SECONDS):
            logger.warning("the multiprocessing forkserver is busy; not killing it")
            return
        try:
            pid = getattr(server, "_forkserver_pid", None)
            if pid:
                logger.warning("killing the wedged multiprocessing forkserver (pid %d)", pid)
                os.kill(pid, signal.SIGKILL)
        finally:
            server._lock.release()
    except Exception as e:  # best effort: an exotic platform or Python without the attributes
        logger.debug("could not kill the forkserver (%s)", e)


def build_precomputed_oracle(source_dir: str, modules: list[RawModule], workers: int | None = None) -> PrecomputedOracle:
    """Fan per-file Jedi inference across a process pool, then return a lookup-only oracle.
    `workers=1` (or a single file) runs inline, skipping pool overhead."""
    workers = resolve_workers(workers)
    per_file = [(m.path, *_collect_queries(m)) for m in modules]

    results: list = []
    if workers <= 1 or len(per_file) <= 1:
        results = _infer_worker((source_dir, per_file))
    else:
        payloads = [(source_dir, batch) for batch in _batches(per_file, _BATCH_SIZE)]
        results = _run_pool(source_dir, payloads, workers)

    types: dict[tuple[str, int, int], str] = {}
    calls: dict[tuple[str, int, int], str] = {}
    # Callees are re-anchored here, in the parent: a worker returns each as Jedi named it plus
    # the file defining it, so the project-wide file map never rides along with every batch.
    dotted_by_file = _dotted_by_file(source_dir, modules)
    for module_path, file_types, file_calls in results:
        for (line, col), value in file_types.items():
            types[(module_path, line, col)] = value
        for (line, col), callee in file_calls.items():
            calls[(module_path, line, col)] = _callee_name(*callee, dotted_by_file)
    return PrecomputedOracle(types, calls)
