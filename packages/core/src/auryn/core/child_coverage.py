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
environment and is measured. Where the project has coverage.py measure child processes itself (its
`patch = subprocess`: a `.pth` file, read even under `-E`), a child this can't measure still records,
under the context `under` put in coverage's own settings: its test's. A Python started isolated and without `site` (`python -I -S
script.py`) can't measure itself either, but when the script can run no code but its own and the
standard library's (`isolated_script`), what it runs is known: the whole script is credited to
the context that started it, as source_compile credits what runs unseen, and it isn't counted.
"""

from __future__ import annotations

import json
import os
import re
import sys

CFG = "AURYN_COV_CHILD"       # json: how the test run measures, while it records per-test contexts
CTX = "AURYN_COV_CONTEXT"     # the context coverage records under now, in the test run
PATCHED = "COVERAGE_PROCESS_CONFIG"  # coverage.py's `patch = subprocess`: its settings, for the children it measures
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


def under(ctx):
    """Children started from now on are `ctx`'s. coverage.py's own measurement of them (`patch =
    subprocess`) names no test: what a child only it can measure (`python -E`, a $PYTHONPATH of its
    own) ran would count as run outside any test, and a change to any of that would run every one. A
    static context in the settings it hands them says whose it is."""
    os.environ[CTX] = ctx
    raw = os.environ.get(PATCHED)
    if not raw or not ctx:
        return
    _st.setdefault("patched", raw)
    try:
        import base64
        conf = json.loads(base64.b64decode(raw))
        conf.update(context=ctx + RUN, dynamic_context=None)
        os.environ[PATCHED] = base64.b64encode(json.dumps(conf).encode()).decode()
    except (ValueError, TypeError, AttributeError):  # another format: it stays as coverage wrote it
        pass


def between():
    """No test is running: a child only coverage.py measures (a session's end starts one) is no test's again."""
    if "patched" in _st:
        os.environ[PATCHED] = _st["patched"]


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
    _st["ctx"] = ctx
    under(ctx)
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
            # until our handler runs; a handler of the process's own (for now) gets its signals once.
            # Each one re-sent writes a byte too: still unhandled after 5 s, the next round starts
            for _ in range(100):
                time.sleep(0.05)
                if _st.get("term_seen") or not getattr(signal.getsignal(signal.SIGTERM), "_auryn", False):
                    break
                try:
                    signal.pthread_kill(main, signal.SIGTERM)
                except (OSError, ValueError):
                    return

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
            under(ctx)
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


# A self-contained script (`isolated_script`) may import only these modules of the standard library:
# none of them runs code from a file (no importlib, runpy, pickle, doctest, unittest, code, site...)
# or starts another Python of its own. An allowlist: whatever isn't on it, the script is counted.
_SAFE_MODULES = frozenset({
    "__future__", "base64", "binascii", "collections", "contextlib", "datetime", "enum", "errno",
    "fcntl", "hashlib", "itertools", "json", "math", "os", "random", "re", "select",
    "shutil", "signal", "socket", "stat", "struct", "subprocess", "sys", "textwrap", "threading", "time",
    "uuid"})  # (not typing: get_type_hints evaluates strings; not dataclasses: code from field names; not
# operator, functools or string: attrgetter,
# partial, Formatter.get_field; not io: a file written)
# what writes a file by its path (the script's own, which a start of "itself" would then run): none of
# it. A file object's `write` stays: one written to comes only from `open` (read modes only, below)
_WRITES = frozenset({"rename", "renames", "replace", "link", "symlink", "fdopen", "dup", "dup2",
                     "truncate", "ftruncate", "sendfile", "copy_file_range", "mkfifo", "mknod", "copy", "copy2",
                     "copyfile", "copyfileobj", "copytree", "move", "write_text", "write_bytes", "dump"})
# names that run code from a string or a file, or reach what does (builtins under another name)
_DYNAMIC = frozenset({"exec", "eval", "compile", "__import__", "globals", "vars", "locals", "__builtins__",
                      "breakpoint", "breakpointhook", "type", "__dict__", "__loader__", "__spec__", "builtins", "open_code", "modules",
                      # and the environment a program started by its name is looked up in (PATH)
                      "environ", "environb", "putenv", "unsetenv",
                      # sets of os functions, `execve` among them, reached by iterating
                      "supports_fd", "supports_dir_fd", "supports_effective_ids", "supports_follow_symlinks"})
_CHECKED = frozenset({"getattr", "hasattr", "setattr", "delattr", "open", "isinstance"})  # trusted as builtins
_FRAMES = ("f_", "tb_", "gi_", "cr_", "ag_")  # a frame's, traceback's, generator's... attributes
_IMPORT_PATH = frozenset({"path", "meta_path", "path_hooks", "path_importer_cache"})
_STARTS = ("exec", "spawn", "posix_spawn")  # os.execv, os.spawnl, os.posix_spawnp, ...
_SHELLS = frozenset({"system", "popen", "startfile", "getoutput", "getstatusoutput", "executable",
                     "_base_executable"})
_SPAWN = frozenset({"run", "Popen", "call", "check_call", "check_output"})
# the programs a self-contained script may start: none runs a command it is given, nor Python. Only
# by an absolute path in a system folder (`/bin/ps`): a bare `ps` is looked up on PATH, where a
# project folder ahead of the system's could hold a same-named script that runs unseen
_SAFE_PROGRAMS = frozenset({"ps", "kill", "pkill", "pgrep", "true", "false", "sleep", "uname", "hostname", "id",
                            "date"})
_SYSTEM_DIRS = frozenset({"/bin", "/usr/bin", "/sbin", "/usr/sbin"})


def _safe_program(word: str) -> bool:
    """Whether `word`, a program a self-contained script starts, is one of `_SAFE_PROGRAMS` by its
    absolute path in a system folder: `/bin/ps`, `/usr/bin/kill`; not `ps` (PATH), `./ps`,
    `/bin/../tmp/ps` or `/bin//ps`."""
    head, sep, name = word.rpartition("/")
    return bool(sep) and head in _SYSTEM_DIRS and name in _SAFE_PROGRAMS
_FLAGS = frozenset("bBdEIOPqsSuvR")  # interpreter options taking no value that run no code of their own
# (not -x: it skips the first line, so the script that runs isn't the one parsed)
_scripts: dict = {}  # (path, mtime, size) -> its line count, or None: not self-contained


def _contained(tree) -> bool:
    """Whether a parsed script can run no code but its own and the standard library's: see
    `_self_contained`. Anything this can't vouch for is a no."""
    import ast
    alias: dict = {}  # name -> the module an import bound it to

    def bind(name, module):  # one module per name, whatever the scope: else which a use means is unknown
        return alias.setdefault(name, module) == module

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] not in _SAFE_MODULES or ("." in a.name and a.name != "os.path"):
                    return False
                if not bind(a.asname or a.name.split(".")[0], a.name if a.asname else a.name.split(".")[0]):
                    return False
        elif isinstance(node, ast.ImportFrom):
            # only `from __future__ import ...` and `from os import path`: any other name a module
            # exports may be a module itself (`subprocess.sys`, `dataclasses.inspect`)
            if node.level or node.module not in ("__future__", "os"):
                return False
            for a in node.names:
                if node.module == "os" and (a.name != "path" or not bind(a.asname or a.name, "os.path")):
                    return False
                if node.module == "__future__" and a.asname:
                    return False
    allowed: set = set()  # nodes vouched for: a start this checks; a type annotation never evaluated
    owners: set = set()   # module names used as `module.attribute`, the only use a module's name may have
    callees: set = set()  # names called right where they stand: `getattr(...)`, not `g = getattr`
    owners_of_attr: set = set()  # attributes that own a further attribute: `os.path` in `os.path.join`
    docs: set = set()     # strings standing alone as statements (filled as the walk below meets them)
    postponed = any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
                    and any(a.name == "annotations" for a in n.names) for n in tree.body)
    for node in ast.walk(tree):
        notes = [getattr(node, "returns", None)] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
        notes += [node.annotation] if isinstance(node, (ast.arg, ast.AnnAssign)) else []
        notes = notes if postponed else []  # evaluated, `x: subprocess.Popen` keeps the callable around
        for note in notes:
            if note is not None and not any(isinstance(n, ast.Call) for n in ast.walk(note)):
                allowed.update(id(n) for n in ast.walk(note))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owners.add(id(node.value))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
            owners_of_attr.add(id(node.value))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            callees.add(id(node.func))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
                "getattr", "hasattr") and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            owners.add(id(node.args[0]))  # `hasattr(os, "fork")`: an attribute by its name (checked below)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _SPAWN \
                and isinstance(node.func.value, ast.Name) and alias.get(node.func.value.id) == "subprocess":
            if not _spawns_safely(node, alias, allowed):
                return False
            allowed.add(id(node.func))
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and (node.arg == "__file__" or node.arg in alias):
            return False  # a parameter shadowing a module, or the file a start of "itself" names
        if isinstance(node, (ast.Global, ast.Nonlocal)) and ("__file__" in node.names or _CHECKED & set(node.names)):
            return False
        if _CHECKED & {getattr(node, "name", None), getattr(node, "asname", None), getattr(node, "arg", None),
                       getattr(node, "rest", None)} - {None} and not (isinstance(node, ast.alias) and node.asname is None):
            return False  # a builtin the checks trust (`def hasattr(x, n): return x`) rebound
        if isinstance(node, ast.Name) and node.id in _CHECKED and not isinstance(node.ctx, ast.Load):
            return False
        if "__file__" in (getattr(node, "name", None), getattr(node, "asname", None), getattr(node, "rest", None)):
            return False  # `def`/`class`/`except ... as`/`import ... as`/a `match` capture binding it
        if not isinstance(node, ast.alias) and (getattr(node, "name", None) in alias
                                                or getattr(node, "rest", None) in alias):
            return False  # a `def`, `class`, `except ... as` or `match` capture rebinding a module's name
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            docs.add(id(node.value))  # a docstring, or any string standing alone: never a value
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value != "__main__" \
                and "__" in node.value and id(node) not in docs:
            return False  # a dunder name in a string: what attrgetter, a format field... reach it by
        if isinstance(node, getattr(ast, "Match", ())):  # (none before Python 3.10)
            return False  # a class pattern looks attributes up by name (`case F(__globals__=g)`)
        if isinstance(node, ast.Call) and (any(isinstance(x, ast.Starred) for x in node.args)
                                           or any(k.arg is None for k in node.keywords)):
            return False  # `f(*args)`, `f(**kw)`: what a call is handed, unchecked
        if isinstance(node, ast.Name):
            if node.id in _DYNAMIC:
                return False
            if node.id in ("getattr", "setattr", "delattr", "open") and id(node) not in callees:
                return False  # handed on (`g = getattr`, `f = open`): what it's called with goes unchecked
            if node.id.startswith("__") and node.id.endswith("__") and node.id not in ("__file__", "__name__"):
                return False  # `__annotations__ = {...}`, `__builtins__`...: what Python reads behind the code
            if node.id == "__file__" and not isinstance(node.ctx, ast.Load):
                return False  # what a start of "itself" names would be another file
            if node.id in alias and (not isinstance(node.ctx, ast.Load) or id(node) not in owners | allowed):
                return False  # a module bound or handed on under another name: what it reaches is unknown
        elif isinstance(node, ast.Attribute) and id(node) not in allowed and not _attribute_ok(node, alias):
            return False
        if isinstance(node, ast.Attribute) and id(node) not in owners_of_attr and id(node) not in allowed \
                and _module_valued(node, alias):
            return False  # `p = os.path`: a module as a value, under a name nothing tracks
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
            if len(node.args) > 2 or any(k.arg not in ("mode", "encoding", "errors") for k in node.keywords) or not (
                    mode is None or (isinstance(mode, ast.Constant) and isinstance(mode.value, str)
                                     and set(mode.value) <= set("rbt"))):
                return False  # opened for writing, or a mode or opener it can't read
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
                "getattr", "setattr", "delattr", "hasattr"):
            if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                return False
            # an attribute by its name: checked as the attribute written out, and as read (no
            # setattr of a private name standing in for a store)
            looked_up = ast.Attribute(value=node.args[0], attr=str(node.args[1].value), ctx=ast.Load())
            if not _attribute_ok(looked_up, alias) or _module_valued(looked_up, alias):
                return False  # (`getattr(os, "path")`: a module as a value, as `p = os.path`)
    return True


def _attribute_ok(node, alias) -> bool:
    """Whether `node` (an `ast.Attribute`: written out, or getattr's by its literal name) is one a
    self-contained script may use: see `_contained`."""
    import ast
    attr, module = node.attr, alias.get(node.value.id) if isinstance(node.value, ast.Name) else None
    if not _plain_member(node, alias):
        return False  # a module reached through another (`os.sys`, `dataclasses.inspect`)
    if attr in _DYNAMIC or attr in _SHELLS or attr.startswith(_STARTS):
        return False
    if attr.startswith("_") and attr != "_exit" and not isinstance(node.ctx, ast.Store):
        return False  # `__globals__`, `os._execvpe`, `sys._getframe`...: a way back to the builtins
    if isinstance(node.ctx, ast.Store) and (module is not None or (attr.startswith("__") and attr.endswith("__"))):
        return False  # a module's attribute (`collections.__path__ = [...]`), or any dunder, replaced
    if attr in _WRITES or (module == "os" and attr in ("open", "write", "writev", "pwrite", "pwritev")):
        return False  # a file written (`os.open` gives a descriptor to write; `os.write` to one inherited)
    if module == "shutil" and attr != "rmtree":
        return False  # of shutil only rmtree: the rest copies, moves or unpacks files
    if attr.startswith(_FRAMES):
        return False  # a frame's globals (a traceback's, a signal handler's): the builtins again
    if attr in _SPAWN and module == "subprocess":
        return False  # handed on, not called here: what it starts is unknown
    if attr in _IMPORT_PATH and not (module == "os" and attr == "path"):
        return False  # sys.path (under any name), not os.path
    return True


def _stdlib_module(name):
    """The standard library's module `name`, imported only if it is the standard library's own
    (built in, frozen, or a file under the interpreter's stdlib folders: never a same-named project
    file on this process's path); None when that can't be told."""
    import importlib
    import importlib.util
    import sysconfig
    if name in sys.modules:
        mod = sys.modules[name]
    else:
        try:
            spec = importlib.util.find_spec(name)
        except BaseException:
            return None
        origin = getattr(spec, "origin", None) if spec is not None else None
        roots = {os.path.realpath(p) + os.sep for p in (sysconfig.get_paths().get("stdlib"),
                                                        sysconfig.get_paths().get("platstdlib")) if p}
        if origin not in ("built-in", "frozen") and not (
                origin and any(os.path.realpath(origin).startswith(r) for r in roots)):
            return None
        try:
            mod = importlib.import_module(name)
        except BaseException:
            return None
    origin = getattr(getattr(mod, "__spec__", None), "origin", None)
    roots = {os.path.realpath(p) + os.sep for p in (sysconfig.get_paths().get("stdlib"),
                                                    sysconfig.get_paths().get("platstdlib")) if p}
    if origin in ("built-in", "frozen") or (origin and any(os.path.realpath(origin).startswith(r) for r in roots)):
        return mod
    return None


def _module_valued(node, alias) -> bool:
    """Whether an attribute chain rooted in an imported module is itself a module (`os.path`)."""
    import ast
    import types
    chain = []
    while isinstance(node, ast.Attribute):
        chain.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in alias:
        return False
    obj = _stdlib_module(alias[node.id])
    if obj is None:
        return True
    for attr in reversed(chain):
        obj = getattr(obj, attr, None)
    return isinstance(obj, types.ModuleType)


def _plain_member(node, alias) -> bool:
    """False when an attribute chain rooted in an imported module reaches another module than
    `os.path` (`os.sys.path`, `subprocess.os`, `dataclasses.inspect`): what that one exposes is
    not checked. Resolved on the standard library's own modules (the allowlist's)."""
    import ast
    import types
    chain = []
    while isinstance(node, ast.Attribute):
        chain.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in alias:
        return True
    obj = _stdlib_module(alias[node.id])
    if obj is None:
        return False
    for attr in reversed(chain):
        obj = getattr(obj, attr, None)
        if not isinstance(obj, types.ModuleType):
            return True
        if obj is not __import__("os").path:
            return False
    return True


def _spawns_safely(call, alias, allowed) -> bool:
    """Whether a `subprocess.run/Popen/...` call of a self-contained script starts no Python nothing
    counts: its program a literal of `_SAFE_PROGRAMS` by its absolute system path (`/bin/ps`: no
    shell, nothing that runs a command it is given, not looked up on PATH), or this very script again, isolated (`[sys.executable, "-I", "-S", __file__,
    ...]`: what it runs is credited already). The argument list written out, alone: no other
    positional argument (Popen's third is the executable), no `executable=`, `shell=`, `env=` (`PATH`),
    `cwd=` or `preexec_fn=`."""
    import ast
    if len(call.args) != 1 or any(k.arg in ("shell", "executable", "args", "env", "cwd", "preexec_fn")
                                  or k.arg is None for k in call.keywords) \
            or not isinstance(call.args[0], (ast.List, ast.Tuple)) or not call.args[0].elts:
        return False
    words = call.args[0].elts
    first = words[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return _safe_program(first.value)
    if not (isinstance(first, ast.Attribute) and first.attr == "executable" and isinstance(first.value, ast.Name)
            and alias.get(first.value.id) == "sys"):
        return False
    flags: set = set()
    for w in words[1:]:
        if isinstance(w, ast.Name) and w.id == "__file__":
            if {"I", "S"} <= flags:
                allowed.update((id(first), id(first.value)))
                return True
            return False
        if not (isinstance(w, ast.Constant) and isinstance(w.value, str) and w.value.startswith("-")
                and len(w.value) > 1 and all(c in _FLAGS for c in w.value[1:])):
            return False
        flags.update(w.value[1:])
    return False


def _self_contained(path):
    """The number of lines of the Python script at `path` if it can run no code but its own and the
    standard library's: it imports only modules of `_SAFE_MODULES`, uses a module's name only as
    `module.attribute`, runs no code from a string or another file (`_DYNAMIC`, the import path,
    getattr by a computed name) and starts no Python but itself, isolated (`_spawns_safely`). None
    otherwise."""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        if key in _scripts:
            return _scripts[key]
        with open(path, "rb") as fh:
            source = fh.read()
    except (OSError, ValueError):
        return None
    lines = None
    try:
        import ast
        if _contained(ast.parse(source)):
            lines = max(1, len(source.splitlines()))  # \n, \r\n or a lone \r, as Python reads it
    except Exception:  # anything this can't read through is a no
        lines = None
    _scripts[key] = lines
    return lines


def isolated_script(args, executable=None, cwd=None, shell=False):
    """(script path, its line count) when the Python `subprocess.Popen(args, ...)` starts can run no
    code but that script's (and the standard library's): it runs isolated and without `site` (`-I`
    and `-S`: no $PYTHON* variables, no script folder, no site-packages, so no other file on the
    import path), the interpreter this one is (by its path: no launcher a `#!` makes run one), and
    the script can run no code but its own and the standard library's (`_self_contained`). Such a child never measures itself (`-I` ignores $PYTHONPATH,
    so the run's sitecustomize never loads), but what it can run is known: the whole script, which
    `_credit` counts as run by the test that started it. None for anything else (`-c`, `-m`, an
    option this doesn't know): such a child is counted, as any Python is."""
    if shell or isinstance(args, (str, bytes, os.PathLike)):
        return None
    try:
        words = [os.fsdecode(a) for a in args]
        if executable is not None:  # argv[0] then names anything, and `sys.executable` may follow it
            return None
        prog = words[0]
        if cwd is not None and os.sep in prog and not os.path.isabs(prog):
            prog = os.path.join(os.fsdecode(cwd), prog)
        # this very interpreter, by its path: not a launcher whose #! names one, nor a name on PATH
        if not os.path.isabs(prog) or os.path.realpath(prog) != os.path.realpath(sys.executable):
            return None
    except (TypeError, IndexError, ValueError, OSError):
        return None
    seen, i = set(), 1
    while i < len(words):
        w = words[i]
        if w == "--":
            i += 1
            break
        if not w.startswith("-") or w == "-":
            break
        if w.startswith("--") or any(c not in _FLAGS for c in w[1:]):
            return None  # -c, -m, -i, a long option: not a script run alone; nor -X (`pycache_prefix`
            # loads compiled stdlib from elsewhere) or -W (a warning category is imported)
        seen.update(w[1:])
        i += 1
    if not {"I", "S"} <= seen or i >= len(words):
        return None
    path = words[i]
    if path == "-":  # stdin, even after `--` and with a file of that name
        return None
    if cwd is not None and not os.path.isabs(path):
        path = os.path.join(os.fsdecode(cwd), path)
    if not os.path.isfile(path):
        return None
    lines = _self_contained(path)
    return None if lines is None else (os.path.realpath(path), lines)


def _credit(ctx, script):
    """Count every line of an isolated child's script (`isolated_script`) as run under `ctx` in a
    child (`<ctx>|child`): written where source_compile writes the lines a test runs unseen, which
    `test_impact.read_pytest_json` reads as lines run. False when it couldn't be written."""
    out = os.environ.get("AURYN_COMPILED_OUT")
    if not out:
        return False
    try:
        with open("%s.child%d" % (out, os.getpid()), "a") as fh:
            fh.write("\n" + json.dumps({"ctx": ctx + RUN, "file": script[0], "lines": [1, script[1]]}) + "\n")
    except OSError:
        return False
    return True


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


def _popen_started(args, a, kw):
    """A child `Popen(args, *a, **kw)` started under a test's context: credited or counted."""
    executable = kw.get("executable", a[1] if len(a) > 1 else None)
    # Popen's options after `executable` by position: shell, cwd and env among them
    shell = kw.get("shell", a[7] if len(a) > 7 else False)
    cwd, env = kw.get("cwd", a[8] if len(a) > 8 else None), kw.get("env", a[9] if len(a) > 9 else None)
    if is_python(args, executable, cwd, env, shell):
        if kw.get("preexec_fn") is not None:  # it runs in the child first: the directory, what runs, unknown
            _count()
            return
        # a child that can run only its own script: that script, credited whole, instead of a child
        # whose coverage is lost (the test then runs on every change); an option past `executable`
        # given by position, which the credit would have to read right, is not worth the doubt
        script = None if len(a) > 2 else isolated_script(args, executable, cwd, shell)
        if script is None or _may_write(script[0], kw) or not _credit(os.environ[CTX], script):
            _count()


def _may_write(script, kw) -> bool:
    """Whether the child may write its own script through a descriptor it is handed: its input or
    output (the file may be the script, opened for writing), or any other it inherits
    (`pass_fds`, `close_fds=False`). Any doubt is a yes."""
    if kw.get("pass_fds") or kw.get("close_fds", True) is not True:
        return True
    try:
        mine = os.stat(script)
        for default, given in ((0, kw.get("stdin")), (1, kw.get("stdout")), (2, kw.get("stderr"))):
            fd = default if given is None else given if isinstance(given, int) else given.fileno()
            if fd >= 0:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) == (mine.st_dev, mine.st_ino):
                    return True
    except Exception:
        return True
    return False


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
            try:
                _popen_started(args, a, kw)
            except Exception:  # the child runs already: never fail its start, count it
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
