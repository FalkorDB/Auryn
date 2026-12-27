"""Credit the code a test runs in a child process to that test (issue #1218): a `multiprocessing`
child (spawn, forkserver or fork: `torch.multiprocessing.spawn`, a `ProcessPoolExecutor`), or a
Python started by `subprocess` (`subprocess.run([sys.executable, ...])`, a console script).

Like `coverage_reader`, it runs under the PROJECT's Python, with no Auryn imports: `coverage
collect` copies it next to its pytest plugins as `auryn_childcov.py`, which a plugin of the test run
(`-p auryn_children`) imports, and puts a `sitecustomize.py` beside it that calls `child_main()` in
every Python started from the run (the folder is on $PYTHONPATH, which children inherit).

In the test run, at its first test (not in an xdist controller, which runs none), `arm()` exports
$AURYN_COV_CHILD: where and how the run measures (its data file, source, branch, omit), read off
the Coverage pytest-cov started. The fixture plugin keeps $AURYN_COV_CONTEXT at the context
coverage records under (`<test>|setup`, `|run`, `|teardown`, a shared fixture's own). A Python
started then measures itself from its first line, under that context: its data goes to a
parallel data file beside the run's (`.coverage.<host>.<pid>.<n>`, written under another name and
renamed, so a child killed mid-write leaves nothing half-written to combine), which pytest-cov
combines at the end of the run (and `coverage collect` after it, for any it left). A
multiprocessing child takes the context of the test that started it (`Process.start`), even from
a forkserver started by an earlier test; a forked one stops the tracer it inherited and measures
afresh, saving before `os._exit`. A SIGTERM (`terminate()`) saves too, where the process has no
handler of its own.

What can't be measured that way -- a child of another Python whose coverage.py differs, one
started with `-E`/`-I` or an environment without these variables, one killed, one that never
exits -- is told apart: per context, the test run counts the Python children it starts with
`subprocess.Popen` (the interpreter, `python*`, or a script whose `#!` names one), a
multiprocessing child counts itself as it runs its target (a pool worker terminated while it still
starts up ran nothing of the test's), and each child that saved its coverage writes its context to
$AURYN_COV_CHILD's `out` file. A context with fewer saved than started belongs to a test whose
coverage is incomplete: `coverage collect` marks it to run on every change. A non-Python child
(git, a compiler) runs none of the project's Python; a Python it starts in turn inherits the
environment and is measured.
"""

from __future__ import annotations

import json
import os
import re
import sys

CFG = "AURYN_COV_CHILD"       # json: how the test run measures, while it records per-test contexts
CTX = "AURYN_COV_CONTEXT"     # the context coverage records under now, in the test run
IMPORT = "|child-import"      # a child's import-time code, under `<its context>|child-import` (issue #1223)
RUN = "|child"                # the rest of what it runs, under `<its context>|child`
_POPEN_CORE = ("COV_CORE_SOURCE", "COV_CORE_CONFIG", "COV_CORE_DATAFILE", "COV_CORE_BRANCH", "COV_CORE_CONTEXT")

_st = {"cov": None, "pid": None, "ctx": None, "done": True, "cfg": None, "part": None, "final": None,
       "cur": None, "depth": 0, "preparing": False}
_started: dict = {}           # test run: context -> Python children started under it
_PY = re.compile(r"(python|pypy|py)[0-9.]*w?(\.exe)?$")


def _cfg():
    raw = os.environ.get(CFG)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


# -- in a child --------------------------------------------------------------------------------
def start(ctx):
    """Measure this process under `ctx` from here on: True if it does. Whatever Coverage runs now
    stops first -- inherited through a fork, or another starter's (pytest-cov's .pth, coverage's
    own subprocess or multiprocessing support), which would record the child under no test."""
    cfg = _cfg()
    if cfg is None:
        return False
    try:
        import random
        import socket

        import coverage
        if coverage.__version__ != cfg["version"]:  # another Python's: its data might not combine
            return False
        cur = coverage.Coverage.current()
        if cur is not None:
            cur.stop()
        suffix = "%s.%d.%06d" % (socket.gethostname(), os.getpid(), random.randint(0, 999999))
        part = cfg["data"] + "-auryn"
        cov = coverage.Coverage(data_file=part, data_suffix=suffix, config_file=False, source=cfg["source"],
                                branch=cfg["branch"], omit=cfg["omit"] or None)
        cov._warn = lambda *a, **k: None  # no "no data collected" in the child's own stderr
        cov.start()
    except Exception:
        return False
    _started.clear()  # counted by the process this one forked from, not by this one
    # forked mid-import, the import never returns here: this process's own imports count from none
    _st.update(cov=cov, pid=os.getpid(), ctx=ctx, ctxs=[ctx], ppid=os.getppid(), done=False, cfg=cfg,
               part=part + "." + suffix, final=cfg["data"] + "." + suffix, cur="", depth=0)
    _apply()
    return True


def _apply():
    """Record under the context code runs under now: the test's `|child` one, or while a module is
    being imported (or a spawned child prepares: its `__main__` run again, its target unpickled) its
    `|child-import` one. Code a child runs as it imports is code every process importing it runs,
    not the test's: in the test run it ran at collection, outside any test (issue #1223)."""
    cov, ctx = _st["cov"], _st["ctx"]
    if cov is None or _st["pid"] != os.getpid() or _st["done"]:
        return
    want = (ctx + (IMPORT if _st["depth"] or _st["preparing"] else RUN)) if ctx else ctx
    if want != _st["cur"]:
        try:
            cov.switch_context(want)
        except Exception:
            return
        _st["cur"] = want


def _main_thread():
    threading = sys.modules.get("threading")
    return threading is None or threading.current_thread() is threading.main_thread()


def _patch_imports():
    """Tell the code a module runs as it is first imported (`importlib`'s `_load_unlocked`, behind
    every `import` statement and `importlib.import_module`) from the code run after."""
    try:
        import importlib._bootstrap as boot
        orig = boot._load_unlocked
    except (ImportError, AttributeError):
        return
    if getattr(orig, "_auryn", False):
        return

    def _load_unlocked(spec):
        if _st["cov"] is None or _st["pid"] != os.getpid() or _st["done"] or not _main_thread():
            return orig(spec)  # another thread's import: the context is the process's, its run goes on
        _st["depth"] += 1
        if _st["depth"] == 1:
            _apply()
        try:
            return orig(spec)
        finally:
            _st["depth"] = max(_st["depth"] - 1, 0)
            if not _st["depth"]:
                _apply()
    _load_unlocked._auryn = True
    boot._load_unlocked = _load_unlocked


def enter(ctx):
    """In a measured pool worker: the task about to run is `ctx`'s (InContext)."""
    cov = _st["cov"]
    if not ctx or ctx == _st["ctx"]:
        return
    if cov is None or _st["pid"] != os.getpid() or _st["done"]:
        # a worker that couldn't measure itself (in a pool process, not the test run's thread
        # pool): the task's test counts it, never to be saved
        import multiprocessing
        seen = _st.setdefault("unmeasured", set())
        if multiprocessing.parent_process() is not None and _cfg() is not None and ctx not in seen:
            seen.add(ctx)
            _record({"ctx": ctx, "started": 1, "by": os.getppid()})
        return
    _st["ctx"] = os.environ[CTX] = ctx
    _apply()
    if ctx not in _st["ctxs"]:  # a later test's task: it counts on this worker's save too
        _st["ctxs"].append(ctx)
        _record({"ctx": ctx, "started": 1, "by": _st["ppid"]})


class InContext:
    """A task handed to a process pool, with the context of the test that handed it: a worker
    started by one test runs later tests' tasks too (a pool kept in a module global)."""

    def __init__(self, fn, ctx):
        self.fn, self.ctx = fn, ctx

    def __call__(self, *args, **kwargs):
        enter(self.ctx)
        return self.fn(*args, **kwargs)


def _task(fn):
    ctx = os.environ.get(CTX)
    return InContext(fn, ctx) if ctx and CFG in os.environ and not isinstance(fn, InContext) else fn


def finish():
    """Save this process's coverage, once, then say so in the run's `out` file."""
    cov = _st["cov"]
    if cov is None or _st["done"] or _st["pid"] != os.getpid():
        return
    _st["done"] = _st["saving"] = True
    try:
        _save(cov)
        for ctx, n in _started.items():  # the Python children this one started
            _record({"ctx": ctx, "started": n, "by": os.getpid()})
    finally:
        _st["saving"] = False
        if _st.get("term"):  # a SIGTERM came while saving: its turn now
            _die()


def _save(cov):
    try:
        cov.stop()
        cov.save()
        data = cov.get_data()
        close = getattr(data, "close", None) or getattr(data, "_reset", None)  # Windows renames no open file
        if close is not None:
            close()
        if os.path.exists(_st["part"]):
            os.replace(_st["part"], _st["final"])
    except Exception:
        return
    for ctx in _st["ctxs"]:
        _record({"ctx": ctx, "by": _st["ppid"]})


def _record(rec):
    """A line of this process's in the run's `out` file: children started under a context by
    process `by`, or (no `started`) a child of `by` that saved its coverage."""
    cfg = _cfg()
    if not rec["ctx"] or cfg is None:
        return
    try:
        with open("%s.c%d" % (cfg["out"], os.getpid()), "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _on_sigterm():
    """Save on SIGTERM (`terminate()`), then die of it, where the process has no handler of its own."""
    if os.name == "nt":  # TerminateProcess: no handler runs
        return
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        return
    current = signal.getsignal(signal.SIGTERM)
    if current == signal.SIG_DFL:
        def handler(signum, frame):
            _st["term_seen"] = True
            if _st.get("saving"):  # exiting already (a pool's worker, terminated as it ends): save first
                _st["term"] = True
                return
            finish()
            _die()
        handler._auryn = True
        signal.signal(signal.SIGTERM, handler)
    elif not getattr(current, "_auryn", False):  # the process's own
        return
    _watch_sigterm()  # also in a child forked with ours: the watch is per process


def _watch_sigterm():
    """Python runs a signal's handler in the main thread only, between bytecodes or when a blocking
    call returns EINTR. A SIGTERM that lands just before the main thread blocks in C is taken by the
    C-level handler, but the call is never interrupted: a pool worker taking its queue's lock, which
    `Pool.terminate()` holds for good, then waits forever with the handler pending, and so does the
    parent joining it (#1279). The signal wakeup fd tells a thread of ours at once; until the handler
    runs, it sends SIGTERM again to the main thread, which interrupts the call."""
    import signal
    import threading
    import time
    if not hasattr(signal, "pthread_kill") or _st.get("watch") == os.getpid():
        return
    try:
        r, w = os.pipe()
        os.set_blocking(w, False)
        old = signal.set_wakeup_fd(w, warn_on_full_buffer=False)
    except (OSError, ValueError):
        return
    if old != -1:  # the process's own (an event loop's): it stays
        signal.set_wakeup_fd(old)
        os.close(r)
        os.close(w)
        return
    pid, main = os.getpid(), threading.main_thread().ident
    _st["watch"], _st["term_seen"] = pid, False

    def watch():
        while True:
            try:
                got = os.read(r, 64)
            except OSError:
                return
            if not got:
                return
            if signal.SIGTERM not in got or os.getpid() != pid:
                continue
            for _ in range(100):
                time.sleep(0.05)
                if _st.get("term_seen"):
                    break
                if not getattr(signal.getsignal(signal.SIGTERM), "_auryn", False):
                    return  # the process put in its own handler: its signals are its own
                try:
                    signal.pthread_kill(main, signal.SIGTERM)
                except (OSError, ValueError):
                    return
            else:
                return  # 5 s without the handler running: the re-sent signals' own bytes stop here

    def forget():  # a forked child: its signals would wake the parent's watch, the pipe being shared
        _st["watch"] = _st["forget"] = None  # once: these descriptors may be another's in the child's children
        try:
            cur = signal.set_wakeup_fd(-1)
            if cur != w:  # not ours any more: it stays
                signal.set_wakeup_fd(cur)
            os.close(r)
            os.close(w)
        except (OSError, ValueError):
            pass

    if not _st.get("at_fork"):
        _st["at_fork"] = True
        os.register_at_fork(after_in_child=lambda: _st.get("forget") and _st["forget"]())
    _st["forget"] = forget
    threading.Thread(target=watch, name="auryn-sigterm", daemon=True).start()


def _die():
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)


def _patch_bootstrap():
    """A multiprocessing child measures under its starter's context, and saves before `os._exit`."""
    import multiprocessing
    from multiprocessing import process
    orig = process.BaseProcess._bootstrap
    if getattr(orig, "_auryn", False):
        return
    # coverage's own `concurrency = multiprocessing` patches it again in a spawned child (its
    # Stowaway, unpickled with the child's preparation data), replacing this patch with one that
    # records under no test: it is told it has patched already
    setattr(multiprocessing, "_coverage$patched", True)

    def _bootstrap(self, *args, **kwargs):
        inner = orig
        mp = sys.modules.get("coverage.multiproc")  # coverage's own `concurrency = multiprocessing`
        if mp is not None and orig is getattr(getattr(mp, "ProcessWithCoverage", None), "_bootstrap", None):
            inner = mp.original_bootstrap
        if _cfg() is None:
            return inner(self, *args, **kwargs)
        ctx = getattr(self, "_auryn_ctx", None)
        if ctx is None:
            ctx = os.environ.get(CTX, "")
        elif ctx:  # a forkserver's environment is the test's that started it: the processes this one starts are this test's
            os.environ[CTX] = ctx
        cov = _st["cov"]
        if cov is not None and _st["pid"] == os.getpid() and not _st["done"]:  # spawned: measuring already
            try:
                import coverage
                cur = coverage.Coverage.current()
                if cur is not None and cur is not cov:  # coverage's multiprocessing child, on top of ours
                    cur.stop()
                if ctx and ctx != _st["ctx"]:
                    _st["ctx"], _st["ctxs"] = ctx, [ctx]
            except Exception:
                pass
            _st["preparing"] = False  # its target runs now
            _apply()
            ours = True
        else:  # forked (from the test run, or a forkserver): the tracer it inherited isn't its own
            ours = start(ctx)
            if ours:
                _on_sigterm()
        # it runs its target now: counted, to be matched by its saved coverage (a worker a pool
        # terminates while it still starts up ran none of the test's code, and counts for nothing)
        _record({"ctx": ctx, "started": 1, "by": os.getppid()})
        try:
            return inner(self, *args, **kwargs)
        finally:
            if ours:
                finish()
    _bootstrap._auryn = True
    process.BaseProcess._bootstrap = _bootstrap


def child_main():
    """sitecustomize: in a Python started while a test runs, measure it under that test."""
    if _cfg() is None:
        return
    argv = list(getattr(sys, "orig_argv", ()))
    code = argv[argv.index("-c") + 1] if "-c" in argv[:-1] else ""
    # multiprocessing's helpers (their own `-c` commands) run none of the project's code, and no one
    # counts them: their receipts would stand in for a lost child's (a forkserver's children
    # measure themselves)
    helper = code.startswith(("from multiprocessing.resource_tracker import main",
                              "from multiprocessing.forkserver import main"))
    # a spawned child prepares (runs `__main__` again, unpickles its target) before it runs it
    _st["preparing"] = code.startswith("from multiprocessing.spawn import spawn_main")
    if not helper and start(os.environ.get(CTX, "")):
        import atexit
        atexit.register(finish)
        _on_sigterm()
    try:
        _patch_imports()
        _patch_bootstrap()
        _wrap_starts()  # its own Python children count too
    except Exception:
        pass


# -- in the test run ---------------------------------------------------------------------------
def _count():
    ctx = os.environ.get(CTX)
    if ctx and CFG in os.environ:
        _started[ctx] = _started.get(ctx, 0) + 1
    return ctx


def _first_word(args):
    if isinstance(args, (str, bytes)):
        text = os.fsdecode(args)
        if os.name != "nt":  # not through a shell: the whole string is the program
            return text
        import shlex
        words = shlex.split(text, posix=False)  # a quoted path keeps its spaces
        return words[0].strip('"') if words else None
    try:
        return os.fsdecode(args[0]) if len(args) else None
    except (TypeError, IndexError):
        return os.fsdecode(args) if isinstance(args, os.PathLike) else None


def is_python(args, executable=None, cwd=None, env=None, shell=False) -> bool:
    """Whether a `subprocess.Popen(args, executable=..., cwd=..., env=...)` starts a Python: this
    interpreter, a `python*` / `pypy*` / `py` program, or (POSIX) a script whose `#!` line names
    one, found as Popen finds it (a relative path from `cwd`, a bare name on `env`'s PATH). Not
    through a shell: the Python it runs is the shell's child, measured as any is, not counted."""
    if shell and executable is None:
        return False
    try:
        prog = os.fsdecode(executable) if executable is not None else _first_word(args)
    except TypeError:
        return False
    if not prog:
        return False
    if _PY.match(os.path.basename(prog).lower()):
        return True
    try:
        if cwd is not None and os.sep in prog:
            prog = os.path.join(os.fsdecode(cwd), prog)
        if os.path.realpath(prog) == os.path.realpath(sys.executable):
            return True
        if os.name == "nt":
            return False
        import shutil
        path = prog if os.sep in prog else shutil.which(prog, path=(os.environ if env is None else env).get("PATH"))
        if not path:
            return False
        with open(path, "rb") as fh:
            head = fh.read(256)
        return head.startswith(b"#!") and b"python" in head.split(b"\n", 1)[0]
    except (OSError, ValueError):
        return False


def _wrap_pools():
    """Tasks handed to a process pool carry the handing test's context (InContext)."""
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import pool
    if getattr(ProcessPoolExecutor.submit, "_auryn", False):
        return
    submit, apply_async = ProcessPoolExecutor.submit, pool.Pool.apply_async
    tasks = getattr(pool.Pool, "_guarded_task_generation", None)  # map, imap, starmap (Python 3.8+)

    def _submit(*args, **kwargs):
        return submit(args[0], _task(args[1]), *args[2:], **kwargs)

    def _apply_async(self, func, *args, **kwargs):
        return apply_async(self, _task(func), *args, **kwargs)

    def _guarded_task_generation(self, result_job, func, iterable):
        return tasks(self, result_job, _task(func), iterable)
    _submit._auryn = True
    ProcessPoolExecutor.submit, pool.Pool.apply_async = _submit, _apply_async
    if tasks is not None:
        pool.Pool._guarded_task_generation = _guarded_task_generation


def _wrap_starts():
    import subprocess
    from multiprocessing import process
    if getattr(process.BaseProcess.start, "_auryn", False):
        return
    orig_start, orig_init = process.BaseProcess.start, subprocess.Popen.__init__

    def start(self):
        ctx = os.environ.get(CTX)
        if ctx is not None and CFG in os.environ:
            try:
                self._auryn_ctx = ctx  # pickled to a spawned or forkserver child with the process
            except Exception:
                pass
        return orig_start(self)  # counted as it runs its target, in the child (_patch_bootstrap)

    def __init__(self, args, *a, **kw):
        orig_init(self, args, *a, **kw)
        if CFG in os.environ and os.environ.get(CTX):
            executable = kw.get("executable", a[1] if len(a) > 1 else None)
            if is_python(args, executable, kw.get("cwd"), kw.get("env"), kw.get("shell", False)):
                _count()
    start._auryn = __init__._auryn = True
    process.BaseProcess.start = start
    subprocess.Popen.__init__ = __init__


def setup(config):
    """The test run's plugin, at configure: count the children its tests start."""
    _st["invocation"] = str(getattr(getattr(config, "invocation_params", None), "dir", None) or os.getcwd())
    _st["data"] = os.path.abspath(os.environ.get("COVERAGE_FILE", ".coverage"))
    _wrap_starts()
    _wrap_pools()
    _patch_imports()  # for the children it forks
    _patch_bootstrap()


def arm():
    """At the first test of this process (an xdist controller runs none, so the workers it starts
    aren't children): export how it measures, for the children to come."""
    if _st.get("armed") or "data" not in _st:
        return
    _st["armed"] = True
    out = os.environ.get("AURYN_COV_CHILD_OUT")
    try:
        import coverage
        cov = coverage.Coverage.current()
        if cov is None or not out:
            return
        conf, here = cov.config, _st["invocation"]
        source = [os.path.join(here, s) if os.path.exists(os.path.join(here, s)) else s
                  for s in (conf.source or [])] or [here]
        os.environ[CFG] = json.dumps({"version": coverage.__version__, "data": _st["data"], "source": source,
                                      "branch": bool(conf.branch), "omit": list(conf.run_omit or []), "out": out})
    except Exception:
        return
    for k in _POPEN_CORE:  # pytest-cov's own child measurement (before 7): under no test
        os.environ.pop(k, None)


def write_started():
    """At the end of the test run: the Python children started under each context."""
    out = os.environ.get("AURYN_COV_CHILD_OUT")
    if not _started or not out:
        return
    with open("%s.p%d" % (out, os.getpid()), "a") as fh:
        for ctx, n in _started.items():
            fh.write(json.dumps({"ctx": ctx, "started": n, "by": os.getpid()}) + "\n")
