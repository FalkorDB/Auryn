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
import re
import unicodedata
from collections.abc import Callable, Sequence
from importlib.machinery import PathFinder
from pathlib import Path
from threading import TIMEOUT_MAX

import jedi
import parso.cache

from auryn.core.parallel import make_process_pool, resolve_workers
from auryn.ingestors.python.raw_model import RawCall, RawFunction, RawModule
from auryn.ingestors.python.resolution import _Index, may_hand_on

logger = logging.getLogger(__name__)


def _tolerate_torn_parso_cache() -> None:
    """Make an unreadable parso cache file a cache miss, as a missing one already is.

    parso writes its on-disk pickle cache in place (open 'wb', then dump), and every Jedi process
    on the machine shares it -- our pool workers, and an editor's language server. A process can
    so read a file another is still writing, typically a typeshed stub (builtins.pyi, functools.pyi)
    on a cold cache. parso lets that EOFError / UnpicklingError escape, Jedi passes it up, and the
    call being resolved silently lost its edge: which edges went missing depended on timing. On a
    miss parso parses the source again, so the answer no longer depends on the cache.
    Installed on import, so the forkserver and every worker started from it carry it. The function
    is private to parso: a release without it skips the patch (a torn file then fails as before)
    rather than breaking the import of this module."""
    load = getattr(parso.cache, "_load_from_file_system", None)
    if load is None:
        logger.debug("parso.cache._load_from_file_system is gone; torn cache files aren't tolerated")
        return
    if getattr(load, "_auryn_tolerant", False):
        return

    def load_or_miss(hashed_grammar, path, p_time, cache_path=None):
        try:
            return load(hashed_grammar, path, p_time, cache_path=cache_path)
        except Exception as exc:  # a torn or foreign file: any failure to read a cache is a miss
            logger.debug("unreadable parso cache file for %s (%r); parsing the source", path, exc)
            return None

    load_or_miss._auryn_tolerant = True
    parso.cache._load_from_file_system = load_or_miss


_tolerate_torn_parso_cache()


# parso keeps the files it parsed in memory. Once it holds this many, reading one more makes it drop every
# file it takes for unused for ten minutes -- and a file it read only once counts as last used on the day
# it was last changed. Jedi needs each file a Script has used to stay there: with the one being answered
# dropped, or a base class's, it answered nothing more for that file, and which files that hit changed
# from run to run. So parso drops nothing by itself here; _infer_worker empties its memory instead,
# between two files.
_PARSED_FILES_LIMIT = 600
parso.cache._CACHED_SIZE_TRIGGER = float("inf")


def _find_submodules_named_like_builtins() -> None:
    """Make Jedi find a file or folder of a package that shares its name with a module built into
    Python, as `heat/engine/resource.py` does.

    Jedi looks a submodule up by its bare name and asks Python's finder for built-in modules first. Since
    Python 3.11 that finder ignores the package: for `from heat.engine import resource` it reported the
    built-in `resource`, Jedi never looked at the file, and what only Jedi can link through it was lost,
    such as `self.x()` to a method inherited from one of its classes. `time` and `itertools` are built
    into every Python; `resource`, `select`, `math`, `array` and more into the builds uv installs. A
    built-in module is never part of a package, so for such a name the package's own folders are searched
    too, and have the last word.
    Installed on import and skipped when a Jedi release lacks these private names, like
    _tolerate_torn_parso_cache. Jedi asks the finders in a helper process, out of reach of a patch made
    here; what is wrapped is this process's side of the question."""
    try:
        subprocess = jedi.inference.compiled.subprocess
        process, functions = subprocess._InferenceStateProcess, subprocess.functions
        from_loader, namespace, _ = functions._from_loader, functions.ImplicitNSInfo, functions.get_builtin_module_names
    except AttributeError as exc:
        logger.debug("Jedi's module lookup has changed (%s); files named like built-in modules aren't found", exc)
        return

    def get_module_info(self, *args, **kwargs):
        found = self.__getattr__("get_module_info")(*args, **kwargs)
        name, folders = kwargs.get("string"), kwargs.get("path")  # no folders: not looked for in a package
        builtin = found == (None, False) and folders and name in self.get_builtin_module_names()
        spec = PathFinder.find_spec(name, folders) if builtin else None
        if spec is None:
            return found
        if spec.loader is None:  # a folder without an __init__.py
            return namespace(kwargs["full_name"], list(spec.submodule_search_locations)), True
        return from_loader(spec.loader, name)

    process.get_module_info = get_module_info


_find_submodules_named_like_builtins()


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
    an import inside a project file) -- there is no module prefix to swap. Jedi spells a name as
    the source does (an `é` typed as two characters), and `ast` as Python does, normalized (NFKC)."""
    dotted = dotted_by_file.get(module_path)
    if dotted is None or not (full_name + ".").startswith(module_name + "."):
        return unicodedata.normalize("NFKC", full_name)
    return dotted + unicodedata.normalize("NFKC", full_name[len(module_name):])


def _new_query(script: "jedi.Script") -> "jedi.Script":
    """`script`, with a full inference budget for the next query. Jedi stops inferring inside a
    function once it has inferred 300 nodes there, and keeps that count for the Script's life: a
    cap made for one query per Script. One Script answers every query of a file, so a function the
    file asks about a lot (or whose `self.x = ...` lines other queries infer) ran out of budget
    part way through, and every later query in it came back empty -- a plain `self._helper()`
    call included. What the Script already inferred stays cached; only the count starts again."""
    counts = getattr(getattr(script, "_inference_state", None), "inferred_element_counts", None)
    if isinstance(counts, dict):
        counts.clear()
    return script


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
        """The inferred type name at (line, col), e.g. 'str' / 'list' / 'Widget' (or
        'NoneType | Widget' when it may be several -- see _inferred_type). Jedi returns nothing for an un-inferrable name (unannotated param with no usable info),
        which becomes an honest `unresolved` in the graph."""
        if not line:
            return None
        try:
            return _inferred_type(_new_query(self._script(module_path)).infer(line, col))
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
            hit = _goto_callee(self._script(module_path), line, col, self._project, self._script)
            if hit:
                return _callee_name(hit[0], hit[1], hit[2], self._dotted_by_file)
        except Exception as e:
            logger.debug("jedi.goto failed at %s:%d:%d (%s)", module_path, line, col, e)
        return None


# -- several candidates ------------------------------------------------------------
#
# Jedi may answer a position with several definitions (a receiver typed `A | B`, a name bound
# in try/except), and lists them in an order its per-process caches decide: what a pool worker
# inferred earlier in its batch can reorder them, so "take the first" made the deep pass differ
# run to run and full ingest differ from a resync (#933). Every choice below is a function of
# the candidate SET, never of its order.


def _inferred_type(defs) -> str | None:
    """The inferred type name: `str`, or every candidate sorted (`NoneType | str`) when Jedi
    infers several, rather than one of them picked by Jedi's order."""
    names = sorted({d.name for d in defs if d.name})
    return " | ".join(names) or None


def _is_project_file(module_path, root: Path) -> bool:
    """`module_path` lies under the (resolved) project root and not in a vendored site-packages."""
    if not module_path:
        return False
    path = Path(module_path).resolve()
    return path.is_relative_to(root) and "site-packages" not in path.relative_to(root).parts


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


def _collect_queries(module: RawModule, names: frozenset[str] | set[str] = frozenset()) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """The exact positions resolution.py will query the oracle at for this module -- must
    mirror resolution's oracle calls: infer_type at each *unannotated* attribute/param name,
    resolve_call at each call and at each name used as a value that may be a function (`names`: the
    `value_names` of the project's index). (Querying a superset of attributes is harmless -- dedup on
    the resolution side just reads back the ones it needs.)"""
    type_positions: list[tuple[int, int]] = []
    call_positions: list[tuple[int, int]] = []

    def do_calls(calls: list[RawCall]) -> None:
        call_positions.extend((c.line, c.col) for c in calls
                              if not c.reference or may_hand_on(c, module.value_rebound, names))

    def do_func(fn: RawFunction) -> None:
        for p in fn.params:
            if p.annotation is None:
                type_positions.append((p.name_line, p.name_col))
        do_calls(fn.calls)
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
    do_calls(module.calls)  # module-scope (top-level) calls -- resolved like a function body (#785)
    return type_positions, call_positions


def _goto_callee(script: "jedi.Script", line: int, col: int, project: "jedi.Project",
                 script_for: Callable[[str], "jedi.Script"]) -> tuple[str, str, str] | None:
    """(full_name, module_name, module_path) of the callable a call at (line, col) binds to.
    goto stops at a module-level alias (`execute = utils.execute`), which is no callable node,
    so for such an alias we bind where calling its right-hand side directly would. `script_for`
    gives the (cached) Script of the alias's file."""
    first = None
    root = Path(project.path).resolve()
    for _ in range(_ALIAS_HOPS + 1):  # the call site's own goto, then one per alias followed
        named = [d for d in _new_query(script).goto(line, col, follow_imports=True) if d.full_name]
        if not named:
            # nothing at the call site, or an alias whose right-hand side leads nowhere: never
            # answer with the alias statement, whose name may be a project def it rebinds
            return None
        if len({d.full_name for d in named}) > 1:
            # several callees (`x.run()` with x an `A | B`, `f` imported in try/except): any one
            # of them would be a guess, so bind nothing and leave the call to the ast rules
            return None
        # one callee defined in several places (`def f` on both branches of an `if`, or a
        # project module that is also installed): the project's copy, then a fixed order
        target = min(named, key=lambda d: (not _is_project_file(d.module_path, root),
                                           str(d.module_path), d.line or 0, d.column or 0))
        if first is None:
            first = target
        elif target.type == "property":
            # `_ = factory.primary`: the call runs what the getter returned, not the getter. Bind
            # nothing: the alias's own name may also be a project def it rebinds (`f = x.prop`).
            return None
        several = len({(str(d.module_path), d.line) for d in named}) > 1
        if several and target is not first:
            # an alias's right-hand side names several definitions (its module imported two ways
            # in try/except): picking one would be a guess, even when they infer to one value
            return None
        if several and any(_project_module_alias_rhs(d, script, line, col, project) is not None
                           for d in named):
            # the name is (re)bound by a project alias on some path (`def f` then `f = a.x` on
            # one branch): goto lists the def and the assignments in no fixed order, and
            # answering with any one of them would be a guess
            return None
        rhs = _project_module_alias_rhs(target, script, line, col, project)
        if rhs is _UNCERTAIN:
            # an alias with no single value (assigned on several branches, or to something Jedi
            # can't infer): goto's answer would be the alias's own name, maybe a def it rebinds
            return None
        if rhs is None:
            return (target.full_name, target.module_name, str(target.module_path))
        path, line, col = rhs
        script = script_for(path)
    # out of hops on a longer chain (or a cycle): bind nothing rather than the alias statement,
    # whose name may be a project def it rebinds (`def f5(): ...` then `f5 = a4.f4`)
    return None


_ALIAS_HOPS = 4  # `a = b.f` re-exported again as `c = a.f`: follow a short chain, never a cycle
_PLAIN_ALIAS = re.compile(r"\s*[A-Za-z_]\w*\s*=\s*(?P<rhs>[A-Za-z_][\w.]*)\s*(#.*)?")


_UNCERTAIN = object()  # an alias statement in a project module with no single value to follow


def _project_module_alias_rhs(d, script, line: int, col: int, project) -> tuple[str, int, int] | object | None:
    """(path, line, col) of the last name on the right of `name = some.dotted.name` (or a plain
    `name = other`, the same re-export of a function defined in or imported into that module) when
    `d` is such a statement at module scope in a project file and has one value; _UNCERTAIN when
    it is such a statement without one value (a branch-dependent alias); else None. An assignment
    inside a function or a `self.x` callback is no such statement, and the stdlib's own aliases
    (`Lock = _allocate_lock`) lie outside the project root, so they keep goto's answer. The path is Jedi's own (unresolved):
    under a symlinked root (macOS temp dirs) a resolved path would fall outside the project."""
    if d.type != "statement" or d.parent().type != "module" or not d.module_path:
        return None
    if not _is_project_file(d.module_path, Path(project.path).resolve()):
        return None
    m = _PLAIN_ALIAS.fullmatch(d.get_line_code().rstrip("\n"))
    # (line, col) in `script` is the reference whose goto gave `d`, so this infers every value
    # the alias's name can hold. Inferring at d's own right-hand side would see one value per
    # branch and follow `if win: f = a.x else: f = a.y` as if it were certain.
    if not m:
        return None
    if len(script.infer(line, col)) != 1:
        return _UNCERTAIN
    return str(d.module_path), d.line, m.start("rhs") + m.group("rhs").rfind(".") + 1


def _infer_one(script: "jedi.Script", type_positions, call_positions, project: "jedi.Project",
                script_for: Callable[[str], "jedi.Script"]):
    types: dict[tuple[int, int], str] = {}
    for line, col in type_positions:
        if not line:
            continue
        try:
            inferred = _inferred_type(_new_query(script).infer(line, col))
            if inferred is not None:
                types[(line, col)] = inferred
        except Exception:
            pass
    calls: dict[tuple[int, int], tuple[str, str, str]] = {}
    for line, col in call_positions:
        if not line:
            continue
        try:
            hit = _goto_callee(script, line, col, project, script_for)
            if hit:
                calls[(line, col)] = hit
        except Exception:
            pass
    return types, calls


def _infer_worker(payload):
    """Runs in a pool worker: answer the queries for a *batch* of files against ONE Jedi
    project, so its in-memory cross-module analysis is reused across the batch (files in a
    batch are same-package neighbours). Takes/returns only picklable primitives."""
    source_dir, batch = payload
    project = jedi.Project(path=source_dir)
    scripts: dict[str, jedi.Script] = {}  # alias files, shared across the batch

    def script_for(path: str) -> jedi.Script:
        if path not in scripts:
            scripts[path] = jedi.Script(path=path, project=project)
        return scripts[path]

    out = []
    for module_path, type_positions, call_positions in batch:
        if sum(map(len, parso.cache.parser_cache.values())) >= _PARSED_FILES_LIMIT:
            scripts.clear()  # they rely on the files in parso's memory too
            parso.cache.parser_cache.clear()
        script = jedi.Script(path=str(Path(source_dir) / module_path), project=project)
        types, calls = _infer_one(script, type_positions, call_positions, project, script_for)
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
    names = _Index("", modules).value_names
    per_file = [(m.path, *_collect_queries(m, names)) for m in modules]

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
