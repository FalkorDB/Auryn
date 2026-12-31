"""Offline tests for the Jedi engine -- the default deep engine.

Jedi runs in-process (pure-Python pip dep), so this needs no FalkorDB and no external
toolchain. It asserts the semantic upgrade over the ast engine: inferred variable/attribute
types, and receiver-typed call resolution (`conn.execute` -> `Connection.execute`), all with
honest provenance. This is the payoff of choosing Jedi over both a plain ast parser and an
out-of-process type checker.
"""

from __future__ import annotations

import signal
import tracemalloc
import unicodedata
from pathlib import Path

import pytest

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.python import ids, resolution
from auryn.ingestors.python.file_parser import _Source, parse_module
from auryn.ingestors.python.jedi_engine import JediOracle, _callee_name, build_precomputed_oracle

_SAMPLE = Path(__file__).resolve().parents[3] / "demo" / "python-ingestor" / "sample"
_PROJ = "python://demo"


@pytest.fixture
def items():
    files = sorted(_SAMPLE.rglob("*.py"))
    modules = [parse_module(f.read_bytes(), str(f.relative_to(_SAMPLE))) for f in files]
    oracle = JediOracle(str(_SAMPLE))
    return list(resolution.resolve(modules, _PROJ, oracle=oracle))


def _nodes(items):
    return [i for i in items if isinstance(i, GraphNode)]


def _edges_of(items, rel):
    return [i for i in items if isinstance(i, GraphEdge) and i.rel_type == rel]


def _node(items, node_id):
    for n in _nodes(items):
        if n.key["id"] == node_id:
            return n
    raise AssertionError(f"no node {node_id}")


def test_attribute_types_are_inferred(items):
    def attr(cid, name):
        return _node(items, f"{cid}.attr.{name}").properties

    widget = "python://demo/module/app.widget.class.widget"
    entity = "python://demo/module/app.models.class.entity"
    assert (attr(entity, "id")["type"], attr(entity, "id")["type_source"]) == ("int", "inferred")
    assert (attr(widget, "name")["type"], attr(widget, "name")["type_source"]) == ("str", "inferred")
    assert attr(widget, "tags")["type_source"] == "inferred"  # list


def test_receiver_typed_call_resolves_as_inferred(items):
    calls = {
        str(e.to_key["id"]): e.properties
        for e in _edges_of(items, "CALLS")
        if e.from_key["id"] == "python://demo/module/app.widget.class.widget.method.render(self)"
    }
    execute = calls["python://demo/module/app.db.class.connection.method.execute(self,sql)"]
    assert execute["resolution"] == "inferred"
    assert execute["receiver_type"] == "Connection"
    # the direct import-bound call stays "resolved"
    assert calls["python://demo/module/app.db.func.get_connection()"]["resolution"] == "resolved"


def test_self_param_type_is_inferred_to_the_class(items):
    self_p = _node(items, "python://demo/module/app.widget.class.widget.method.render(self).param.0.self")
    assert self_p.properties["type"] == "Widget"
    assert self_p.properties["type_source"] == "inferred"


def test_unannotated_param_inferred_from_call_site(items):
    # Widget.__init__'s `id` has no annotation, but Jedi infers `int` from the call site
    # `Widget(widget_id, ...)` in app/api.py where `widget_id: int` -- cross-file call-site
    # inference a plain ast parser can't do (the ast engine leaves this `unresolved`).
    p = _node(items, "python://demo/module/app.widget.class.widget.method.__init__(self,id,name).param.1.id")
    assert p.properties["type"] == "int"
    assert p.properties["type_source"] == "inferred"


def test_provenance_covers_annotated_and_inferred(items):
    # On this fully-connected sample Jedi resolves every type, so only annotated + inferred
    # appear (`unresolved` is exercised by the ast engine, which never infers).
    sources = {
        n.properties["type_source"]
        for n in _nodes(items)
        if n.label in ("Field", "Parameter")
    }
    assert sources == {"annotated", "inferred"}


def test_external_calls_become_placeholder_nodes(items):
    # ADR 0004 (reverses the old drop-behavior): json.dumps (stdlib) and getattr (builtin) now
    # surface as placeholder Function nodes (resolved=false + origin), reached by ordinary CALLS
    # edges -- so "what calls json.dumps / getattr / eval" is a one-hop query even though the
    # oracle bound them outside the project.
    render = "python://demo/module/app.widget.class.widget.method.render(self)"
    ext = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
           if e.from_key["id"] == render and e.properties["resolution"] == "external"}
    assert "extern://python/json::dumps" in ext
    assert "extern://python/builtins::getattr" in ext

    dumps = _node(items, "extern://python/json::dumps")
    assert dumps.label == "Function"
    assert dumps.properties["resolved"] is False
    assert dumps.properties["origin"] == "stdlib"
    assert dumps.properties["linkage_key"] == "extern://python/json::dumps"
    assert _node(items, "extern://python/builtins::getattr").properties["origin"] == "builtin"

    # a still-dynamic call (the result of getattr(...)() ) remains unnameable -> no edge
    assert not any("execute" in str(e.to_key["id"]) and e.properties["resolution"] == "external"
                   for e in _edges_of(items, "CALLS"))


# -- instantiation -> constructor (the deep engine, end-to-end over a materialized dir) ---------


def test_instantiation_resolves_to_constructor(tmp_path):
    """`Service()` -- at module scope and inside a function -- edges to the class's __init__ with
    resolution `constructor`; a class with no __init__ draws no such edge."""
    (tmp_path / "app.py").write_text(
        "class Service:\n"
        "    def __init__(self):\n"
        "        self.ready = True\n"
        "    def run(self):\n"
        "        pass\n"
        "\n"
        "class Bare:\n"
        "    def run(self):\n"
        "        pass\n"
        "\n"
        "def boot():\n"
        "    Service()\n"
        "\n"
        "Service()\n"
        "Bare()\n"
    )
    m = parse_module((tmp_path / "app.py").read_bytes(), "app.py")
    items = list(resolution.resolve([m], _PROJ, oracle=JediOracle(str(tmp_path))))

    init_id = "python://demo/module/app.class.service.method.__init__(self)"
    ctor = [e for e in _edges_of(items, "CALLS")
            if e.to_key["id"] == init_id and e.properties["resolution"] == "constructor"]
    froms = {e.from_key["id"] for e in ctor}
    assert "python://demo/module/app" in froms            # module-scope `Service()`
    assert "python://demo/module/app.func.boot()" in froms  # in-function `Service()`
    assert all(e.properties["receiver_type"] == "Service" for e in ctor)

    # Bare has no __init__ -> no edge to a __init__ METHOD (it now edges to the Class node instead, #785)
    assert not any(str(e.to_key["id"]).endswith("bare.method.__init__()") for e in _edges_of(items, "CALLS"))


# -- src/ layout: a callee must be named the way the ast pass named the file defining it --------


def _materialize(root, files):
    """Write `files` under `root` and parse them the way _jedi_sync_at does (ingest-wide package
    context, sorted paths)."""
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    pkg_dirs = ids.package_dirs_from_paths(files)
    return [parse_module(text, rel, pkg_dirs) for rel, text in sorted(files.items())]


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_src_layout_calls_bind_to_project_callables(tmp_path, oracle_kind):
    """Jedi names `src/pkg/db.py` by its path under the project root (`src.pkg.db`); the ast pass
    anchors it at its import root (`pkg.db`). A same-module, relative-import or receiver-typed
    callee must still land on the project node -- not degrade to an `extern://python/src.pkg...`
    placeholder -- through both oracles (the precomputed one is what _jedi_sync_at runs)."""
    modules = _materialize(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/db.py": (
            "class Connection:\n"
            "    def execute(self, sql):\n"
            "        return sql\n"
            "\n"
            "\n"
            "def get_connection():\n"
            "    return Connection()\n"
        ),
        "src/pkg/api.py": (
            "from .db import get_connection\n"
            "\n"
            "\n"
            "def _sql():\n"
            "    return 'select 1'\n"
            "\n"
            "\n"
            "def run():\n"
            "    conn = get_connection()\n"
            "    return conn.execute(_sql())\n"
        ),
    })
    if oracle_kind == "inline":
        oracle = JediOracle(str(tmp_path), modules)
    else:
        oracle = build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))

    calls = {
        str(e.to_key["id"]): e.properties
        for e in _edges_of(items, "CALLS")
        if e.from_key["id"] == "python://demo/module/pkg.api.func.run()"
    }
    # the same-module and the `from .db` callee are bound by name -> "resolved"
    assert calls["python://demo/module/pkg.api.func._sql()"]["resolution"] == "resolved"
    assert calls["python://demo/module/pkg.db.func.get_connection()"]["resolution"] == "resolved"
    # the receiver-typed call still reaches the method, as "inferred"
    execute = calls["python://demo/module/pkg.db.class.connection.method.execute(self,sql)"]
    assert (execute["resolution"], execute["receiver_type"]) == ("inferred", "Connection")
    # nothing here is defined outside the project -> not one placeholder
    assert not [e for e in _edges_of(items, "CALLS") if e.properties["resolution"] == "external"]


def test_callee_name_is_left_alone_when_jedi_names_it_as_the_importer_spelled_it():
    """Jedi stopped at an import inside a project file (a re-export of something it can't follow):
    the name is the import path, not `<module>.<name>` -- there is no module prefix to re-anchor."""
    by_file = {"/repo/src/pkg/__init__.py": "pkg"}
    assert _callee_name("src.pkg.boot", "src.pkg", "/repo/src/pkg/__init__.py", by_file) == "pkg.boot"
    assert _callee_name("lib.fetch", "src.pkg", "/repo/src/pkg/__init__.py", by_file) == "lib.fetch"
    assert _callee_name("src.pkgs.fetch", "src.pkg", "/repo/src/pkg/__init__.py", by_file) == "src.pkgs.fetch"


def test_callee_in_a_namespace_dir_binds_by_file(tmp_path):
    """`plugins/` is a PEP-420 namespace dir (no __init__.py), so the ast pass keeps the
    context-free name for its modules (`src.pkg.plugins.hooks`) while Jedi follows the import and
    names the callee `pkg.plugins.hooks.fire`. Matching the callee on the *file* that defines it
    binds it to whatever dotted name that file was indexed under."""
    modules = _materialize(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/plugins/hooks.py": "def fire():\n    return 1\n",
        "src/pkg/api.py": "from pkg.plugins.hooks import fire\n\n\ndef run():\n    return fire()\n",
    })
    hooks = next(m for m in modules if m.path == "src/pkg/plugins/hooks.py")
    items = list(resolution.resolve(modules, _PROJ, oracle=JediOracle(str(tmp_path), modules)))

    targets = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
               if e.from_key["id"] == "python://demo/module/pkg.api.func.run()"}
    assert targets == {f"python://demo/module/{hooks.dotted}.func.fire()"}


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_call_jedi_cannot_follow_falls_back_to_the_ast_rules(tmp_path, oracle_kind):
    """Jedi can't follow `from pkg.core import helper` out of tests/ (`src/` isn't on its path), nor
    an import of a library that isn't installed here, and answers nothing for those calls. They
    must still bind the way the fast pass binds them -- by the import -- not vanish from the graph."""
    modules = _materialize(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/core.py": "def helper():\n    return 1\n",
        "tests/test_core.py": (
            "from notinstalled_lib import fetch\n"
            "from pkg import core\n"
            "from pkg import core as rebound\n"
            "from pkg.core import helper\n"
            "\n"
            "\n"
            "def test_it():\n"
            "    fetch(helper())\n"
            "\n"
            "\n"
            "def test_shadowed(fetch, helper):\n"
            "    fetch(helper())\n"
            "\n"
            "\n"
            "def test_shadowed_by_a_local(make):\n"
            "    core = make()\n"
            "    core.helper()\n"
            "\n"
            "\n"
            "def test_shadowed_by_an_except_name():\n"
            "    try:\n"
            "        pass\n"
            "    except ValueError as core:\n"
            "        core.helper()\n"
            "\n"
            "\n"
            "def test_shadowed_by_a_local_import():\n"
            "    from notinstalled_lib import core\n"
            "    core.helper()\n"
            "\n"
            "\n"
            "def test_shadowed_by_the_module():\n"
            "    rebound.helper()\n"
            "\n"
            "\n"
            "rebound = object()  # its own name: the function-local cases above rest on their own guards\n"
            "rebound.helper()\n"
        ),
    })
    oracle = JediOracle(str(tmp_path), modules) if oracle_kind == "inline" else build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))

    calls = {str(e.to_key["id"]): e.properties["resolution"] for e in _edges_of(items, "CALLS")
             if e.from_key["id"] == "python://demo/module/tests.test_core.func.test_it()"}
    assert calls == {
        "python://demo/module/pkg.core.func.helper()": "resolved",
        "extern://python/notinstalled_lib::fetch": "external",
    }
    # ...but not where the scope's own parameter or local (an assignment, `except ... as`, an
    # import in the body) shadows the import: that call IS dynamic. Nor where the top-level code
    # rebinds the name -- at module scope, or in a function that calls through that global.
    assert not [e for e in _edges_of(items, "CALLS") if "test_shadowed" in str(e.from_key["id"])]
    top_level = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
                 if e.from_key["id"] == "python://demo/module/tests.test_core"}
    assert [callee.rsplit("::", 1)[-1] for callee in top_level] == ["object"]  # `object()`, nothing else


def test_fallback_steps_aside_for_a_name_the_module_binds_twice(tmp_path):
    """The ast rules don't look at order: `def helper` followed by `from missing_lib import helper`
    reads as the module's own function, and `from pkg import core` wins over a `from otherlib
    import core` under an `if`. Where Jedi found nothing the deep pass has no edge to add there:
    a name with two module-level bindings stays unresolved, as on main."""
    modules = _materialize(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/core.py": "def helper():\n    return 1\n",
        "tests/test_core.py": (
            "import sys\n"
            "from pkg import core\n"
            "\n"
            "\n"
            "def helper():\n"
            "    return 0\n"
            "\n"
            "\n"
            "from missing_lib import helper\n"
            "\n"
            "if sys.platform == 'win32':\n"
            "    from otherlib import core\n"
            "\n"
            "\n"
            "def test_it():\n"
            "    helper()\n"
            "    core.helper()\n"
        ),
    })
    items = list(resolution.resolve(modules, _PROJ, oracle=JediOracle(str(tmp_path), modules)))

    assert not [e for e in _edges_of(items, "CALLS")
                if e.from_key["id"] == "python://demo/module/tests.test_core.func.test_it()"]


def test_a_stalled_pool_falls_back_to_inline_instead_of_hanging(tmp_path, monkeypatch):
    """A worker pool that never finishes a batch (workers that never start, or wedge) must not hang
    the deep pass forever: after the stall timeout it is abandoned and the batches run inline."""
    from concurrent.futures import Future

    from auryn.ingestors.python import jedi_engine

    class _StuckPool:
        def __init__(self, *a, **k):
            self.shut = False

        def submit(self, fn, *args):
            return Future()  # never completes

        def shutdown(self, wait=True, cancel_futures=False):
            self.shut = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.shutdown()

    files = {f"pkg/m{i}.py": f"def f{i}():\n    return {i}\n\n\ndef g{i}():\n    return f{i}()\n" for i in range(12)}
    files["pkg/__init__.py"] = ""
    modules = _materialize(tmp_path, files)
    expected = build_precomputed_oracle(str(tmp_path), modules, workers=1)

    monkeypatch.setattr(jedi_engine, "make_process_pool", _StuckPool)
    monkeypatch.setenv("AURYN_POOL_STALL_SECONDS", "0.2")
    got = build_precomputed_oracle(str(tmp_path), modules, workers=3)

    assert got._calls == expected._calls and got._calls


class _Proc:
    def __init__(self):
        self.killed = False

    def is_alive(self):
        return True

    def kill(self):
        self.killed = True


def test_abandoning_a_stalled_pool_kills_its_workers(tmp_path, monkeypatch):
    """CPython's shutdown() drops the pool's process table, so the workers must be read before it,
    or a wedged worker outlives the pass and keeps the interpreter from exiting."""
    from concurrent.futures import Future

    from auryn.ingestors.python import jedi_engine

    procs = [_Proc(), _Proc()]

    class _StuckPoolWithWorkers:
        def __init__(self, *a, **k):
            self._processes = {i: p for i, p in enumerate(procs)}

        def submit(self, fn, *args):
            return Future()

        def shutdown(self, wait=True, cancel_futures=False):
            self._processes = None  # what ProcessPoolExecutor.shutdown does

    files = {f"pkg/m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(12)}
    files["pkg/__init__.py"] = ""
    modules = _materialize(tmp_path, files)
    monkeypatch.setattr(jedi_engine, "make_process_pool", _StuckPoolWithWorkers)
    monkeypatch.setenv("AURYN_POOL_STALL_SECONDS", "0.2")
    build_precomputed_oracle(str(tmp_path), modules, workers=2)

    assert all(p.killed for p in procs)


def test_a_stall_after_partial_progress_runs_only_the_unfinished_batches_inline(tmp_path, monkeypatch):
    from concurrent.futures import Future

    from auryn.ingestors.python import jedi_engine

    class _HalfStuckPool:
        def __init__(self, *a, **k):
            self.n = 0

        def submit(self, fn, *args):
            f = Future()
            self.n += 1
            if self.n == 1:  # the first batch finishes, the rest never do
                f.set_result(fn(*args))
            return f

        def shutdown(self, wait=True, cancel_futures=False):
            pass

    files = {f"pkg/m{i}.py": f"def f{i}():\n    return {i}\n\n\ndef g{i}():\n    return f{i}()\n" for i in range(20)}
    files["pkg/__init__.py"] = ""
    modules = _materialize(tmp_path, files)
    expected = build_precomputed_oracle(str(tmp_path), modules, workers=1)

    seen: list[str] = []
    real = jedi_engine._infer_worker

    def counting(payload):
        seen.extend(path for path, *_ in payload[1])
        return real(payload)

    monkeypatch.setattr(jedi_engine, "_infer_worker", counting)
    monkeypatch.setattr(jedi_engine, "make_process_pool", _HalfStuckPool)
    monkeypatch.setenv("AURYN_POOL_STALL_SECONDS", "0.2")
    got = build_precomputed_oracle(str(tmp_path), modules, workers=3)

    assert got._calls == expected._calls and got._calls
    assert sorted(seen) == sorted(m.path for m in modules)  # each file inferred exactly once


@pytest.mark.parametrize("value", ["inf", "nan", "-1", "0", "abc", "", "1e100"])
def test_a_stall_timeout_that_is_not_a_positive_finite_number_uses_the_default(monkeypatch, value):
    from auryn.ingestors.python import jedi_engine

    monkeypatch.setenv("AURYN_POOL_STALL_SECONDS", value)
    assert jedi_engine._stall_seconds() == jedi_engine._STALL_SECONDS


def test_a_stall_timeout_can_be_set(monkeypatch):
    from auryn.ingestors.python import jedi_engine

    monkeypatch.setenv("AURYN_POOL_STALL_SECONDS", "42")
    assert jedi_engine._stall_seconds() == 42.0


_WEDGED_FORKSERVER_SCRIPT = '''
import os, pathlib, signal, sys, threading, time
from multiprocessing import forkserver

from auryn.ingestors.python import jedi_engine
from auryn.ingestors.python.file_parser import parse_module

if __name__ == "__main__":
    src = pathlib.Path(sys.argv[1])
    (src / "pkg").mkdir()
    (src / "pkg/__init__.py").write_text("")
    mods = []
    for i in range(24):
        text = f"def f{i}():\\n    return {i}\\n\\n\\ndef g{i}():\\n    return f{i}()\\n"
        (src / f"pkg/m{i}.py").write_text(text)
        mods.append(parse_module(text.encode(), f"pkg/m{i}.py"))
    real, holder = jedi_engine.make_process_pool, {}

    def capture(*a, **k):
        holder["pool"] = real(*a, **k)
        return holder["pool"]

    def wedge():
        # Freeze each worker as it starts so no batch finishes; once all three exist, freeze the
        # forkserver and kill the workers: the pool never hears they died.
        stopped = set()
        while len(stopped) < 3:
            pool = holder.get("pool")
            for pid in list((getattr(pool, "_processes", None) or {})):
                if pid not in stopped:
                    os.kill(pid, signal.SIGSTOP)
                    stopped.add(pid)
            time.sleep(0.005)
        fs_pid = forkserver._forkserver._forkserver_pid
        print("wedged", fs_pid, flush=True)
        os.kill(fs_pid, signal.SIGSTOP)
        for pid in stopped:
            os.kill(pid, signal.SIGKILL)

    jedi_engine.make_process_pool = capture
    threading.Thread(target=wedge, daemon=True).start()
    oracle = jedi_engine.build_precomputed_oracle(str(src), mods, workers=3)
    print("calls", len(oracle._calls), flush=True)
'''


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="POSIX only")
def test_a_pool_whose_forkserver_is_wedged_still_lets_the_process_exit(tmp_path):
    """The field state: no live workers, the pool still waiting. The pass must finish inline and
    the interpreter must exit, not join the pool's manager thread forever."""
    import contextlib
    import os
    import subprocess
    import sys

    script = tmp_path / "wedge.py"
    script.write_text(_WEDGED_FORKSERVER_SCRIPT)
    (tmp_path / "src").mkdir()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "AURYN_POOL_STALL_SECONDS": "1"}
    proc = subprocess.Popen([sys.executable, str(script), str(tmp_path / "src")], env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        for word in out.split("wedged ", 1)[1:]:  # a frozen forkserver can survive the group kill
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(word.split()[0]), signal.SIGKILL)
        pytest.fail(f"the process did not exit: {out!r} {err[-2000:]!r}")
    assert proc.returncode == 0, err[-2000:]
    assert "wedged" in out and "calls 24" in out, out


def test_the_forkserver_is_left_alone_while_another_pool_uses_it(monkeypatch):
    """Killing the shared forkserver would break every other pool in the process (a server running
    another ingest), so the last resort is skipped while another executor is alive."""
    import concurrent.futures.process as cfp
    import threading

    from auryn.ingestors.python import jedi_engine

    class _Wakeup:
        def wakeup(self):
            pass

    stuck = threading.Event()
    ours = threading.Thread(target=stuck.wait, daemon=True)
    other = threading.Thread(target=stuck.wait, daemon=True)
    ours.start()
    other.start()
    monkeypatch.setattr(cfp, "_threads_wakeups", {ours: _Wakeup(), other: _Wakeup()})
    monkeypatch.setattr(jedi_engine, "_ABANDON_GRACE_SECONDS", 0.05)
    killed = []
    monkeypatch.setattr(jedi_engine, "_kill_forkserver", lambda: killed.append(True))

    class _Pool:
        _processes = {}
        _executor_manager_thread = ours

        def shutdown(self, wait=True, cancel_futures=False):
            pass

    try:
        jedi_engine._abandon(_Pool())
        assert killed == []
        monkeypatch.setattr(cfp, "_threads_wakeups", {ours: _Wakeup()})
        monkeypatch.setattr(jedi_engine.multiprocessing, "active_children", lambda: [])
        jedi_engine._abandon(_Pool())
        assert killed == [True]
    finally:
        stuck.set()


def test_the_forkserver_is_left_alone_while_another_child_process_lives(monkeypatch):
    """A multiprocessing.Pool or a forkserver-context Process elsewhere in the process may share the
    forkserver without any executor thread: a live child that isn't one of our workers keeps it."""
    import concurrent.futures.process as cfp
    import threading

    from auryn.ingestors.python import jedi_engine

    class _Wakeup:
        def wakeup(self):
            pass

    def _popen(module):  # stands in for the Popen a Process of that start method carries
        return type("Popen", (), {"__module__": module})()

    _ForkserverPopen = lambda: _popen("multiprocessing.popen_forkserver")  # noqa: E731

    class _Proc:
        def __init__(self, pid, popen=None):
            self.pid = pid
            self._popen = popen if popen is not None else _ForkserverPopen()

        def kill(self):
            pass

    stuck = threading.Event()
    ours = threading.Thread(target=stuck.wait, daemon=True)
    ours.start()
    monkeypatch.setattr(cfp, "_threads_wakeups", {ours: _Wakeup()})
    monkeypatch.setattr(jedi_engine, "_ABANDON_GRACE_SECONDS", 0.05)
    killed = []
    monkeypatch.setattr(jedi_engine, "_kill_forkserver", lambda: killed.append(True))

    worker = _Proc(1001)

    class _Pool:
        _processes = {1: worker}
        _executor_manager_thread = ours

        def shutdown(self, wait=True, cancel_futures=False):
            pass

    def run(children):
        killed.clear()
        monkeypatch.setattr(jedi_engine.multiprocessing, "active_children", lambda: children)
        jedi_engine._abandon(_Pool())
        return killed == [True]

    try:
        assert not run([worker, _Proc(2002)])  # another forkserver child: leave the server alone
        # a different child that reuses our killed worker's pid is still someone else's
        assert not run([_Proc(1001)])
        # only our own (killed, not yet reaped) worker left: the forkserver is ours to stop
        assert run([worker])
        # a fork-context child doesn't use the forkserver, so it doesn't hold the kill back
        assert run([worker, _Proc(3003, _popen("multiprocessing.popen_fork"))])
    finally:
        stuck.set()


def test_a_real_pool_gives_the_same_answers_as_inline(tmp_path):
    """The normal path through a real ProcessPoolExecutor: every batch's results are collected (in
    order) and the pool shuts down, matching the inline run exactly."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/__init__.py").write_text("")
    modules = []
    for i in range(20):  # > 2 batches of _BATCH_SIZE, so several futures complete
        text = f"from pkg import m{(i + 1) % 20}\n\n\ndef f{i}():\n    return m{(i + 1) % 20}.f{(i + 1) % 20}()\n"
        (tmp_path / f"pkg/m{i}.py").write_text(text)
        modules.append(parse_module(text.encode(), f"pkg/m{i}.py"))
    inline = build_precomputed_oracle(str(tmp_path), modules, workers=1)
    pooled = build_precomputed_oracle(str(tmp_path), modules, workers=2)
    assert len(inline._calls) == 20
    assert (pooled._calls, pooled._types) == (inline._calls, inline._types)


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX only (no forkserver or SIGKILL on Windows)")
def test_the_forkserver_is_killed_only_while_its_reaping_lock_is_held(monkeypatch):
    """multiprocessing reaps the forkserver (freeing its pid for reuse) only in ensure_running(),
    under its lock: holding that lock across reading the pid and killing it means the pid can't
    belong to another process. If the lock can't be had, nothing is killed."""
    import threading
    from multiprocessing import forkserver

    from auryn.ingestors.python import jedi_engine

    class _FakeServer:
        _forkserver_pid = 4242

        def __init__(self):
            self._lock = threading.Lock()

    fake = _FakeServer()
    monkeypatch.setattr(forkserver, "_forkserver", fake)
    monkeypatch.setattr(jedi_engine, "_ABANDON_GRACE_SECONDS", 0.05)
    sent = []
    monkeypatch.setattr(jedi_engine.os, "kill", lambda pid, sig: sent.append((pid, sig, fake._lock.locked())))

    jedi_engine._kill_forkserver()
    assert sent == [(4242, signal.SIGKILL, True)]

    sent.clear()
    with fake._lock:  # another thread is inside ensure_running()
        jedi_engine._kill_forkserver()
    assert sent == []


def test_abandoning_a_pool_signals_only_workers_still_alive():
    """A forkserver worker is the forkserver's child: once it exits, its pid is reaped (and may be
    reused) before our Process object learns of it. Only a worker is_alive() still reports is
    signalled, so abandoning a pool can't kill an unrelated process holding a recycled pid."""
    from auryn.ingestors.python import jedi_engine

    signalled = []

    class _Proc:
        def __init__(self, pid, alive):
            self.pid, self._alive = pid, alive

        def is_alive(self):
            return self._alive

        def kill(self):
            signalled.append(self.pid)

    class _Pool:
        _processes = {1: _Proc(1, alive=False), 2: _Proc(2, alive=True)}
        _executor_manager_thread = None

        def shutdown(self, wait=True, cancel_futures=False):
            pass

    jedi_engine._abandon(_Pool())
    assert signalled == [2]


def test_abandoning_a_pool_logs_each_workers_exit_code(caplog):
    """The log says why the pool stopped: None is a worker alive but stuck, a negative code a
    worker killed by a signal, and an empty table a pool whose workers never started."""
    import logging

    from auryn.ingestors.python import jedi_engine

    class _Proc:
        def __init__(self, pid, exitcode):
            self.pid, self.exitcode = pid, exitcode

        def is_alive(self):
            return self.exitcode is None

        def kill(self):
            pass

    def _pool(procs):
        class _Pool:
            _processes = dict(enumerate(procs))
            _executor_manager_thread = None

            def shutdown(self, wait=True, cancel_futures=False):
                pass

        return _Pool()

    with caplog.at_level(logging.WARNING, logger=jedi_engine.logger.name):
        jedi_engine._abandon(_pool([_Proc(101, None), _Proc(102, -9)]))
        jedi_engine._abandon(_pool([]))
    assert "worker exit codes: pid 101: None, pid 102: -9" in caplog.text
    assert "worker exit codes: no workers" in caplog.text


def test_collect_queries_includes_module_scope_calls():
    # a top-level (module-scope) call -- e.g. a module-level lambda's body -- must be in the jedi query
    # set, else the precomputed oracle returns no target for it during deep ingestion (#785 review)
    from auryn.ingestors.python.jedi_engine import _collect_queries

    m = parse_module(b"def helper():\n    return 1\n\nx = helper()\n", "m.py")
    assert m.calls  # the parser captured the module-scope call
    _types, call_positions = _collect_queries(m)
    assert (m.calls[0].line, m.calls[0].col) in call_positions


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_call_through_a_module_level_alias_reaches_the_aliased_function(tmp_path, oracle_kind):
    """neutron's `agent/common/utils.py` re-exports helpers by assignment (`execute = utils.execute`)
    and callers go through that module (`utils.execute(...)`). Jedi's goto stops at the assignment,
    which is no callable node -- the call must follow the alias to the real function, not vanish."""
    modules = _materialize(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/linux/__init__.py": "",
        "pkg/linux/utils.py": "def execute(cmd):\n    return cmd\n",
        "pkg/common/__init__.py": "",
        "pkg/common/utils.py": "from pkg.linux import utils\n\nexecute = utils.execute\n",
        "pkg/agent.py": "from pkg.common import utils\n\n\ndef run():\n    return utils.execute('ls')\n",
    })
    if oracle_kind == "inline":
        oracle = JediOracle(str(tmp_path), modules)
    else:
        oracle = build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))

    targets = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
               if e.from_key["id"] == "python://demo/module/pkg.agent.func.run()"}
    assert targets == {"python://demo/module/pkg.linux.utils.func.execute(cmd)"}


def _call_targets(tmp_path, files, caller_id, oracle_kind):
    modules = _materialize(tmp_path, files)
    if oracle_kind == "inline":
        oracle = JediOracle(str(tmp_path), modules)
    else:
        oracle = build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))
    return {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
            if e.from_key["id"] == caller_id and e.properties["resolution"] != "reference"}


_LOCAL_ALIASES = {
    # a local rebound on a branch: one value would be a guess
    "rebind": ({
        "pkg/__init__.py": "",
        "pkg/d.py": "def a():\n    pass\n\n\ndef b():\n    pass\n\n\n"
                    "def go(flag):\n    h = a\n    if flag:\n        h = b\n    h()\n",
    }, "python://demo/module/pkg.d.func.go(flag)"),
    # a local copied from a parameter
    "parameter": ({
        "pkg/__init__.py": "",
        "pkg/p.py": "def one():\n    pass\n\n\ndef two():\n    pass\n\n\n"
                    "def apply(fn):\n    f = fn\n    f()\n\n\napply(one)\napply(two)\n",
    }, "python://demo/module/pkg.p.func.apply(fn)"),
    # a module-level alias with two values, one per branch
    "conditional": ({
        "pkg/__init__.py": "",
        "pkg/a.py": "def x():\n    pass\n\n\ndef y():\n    pass\n",
        "pkg/c.py": "import sys\n\nfrom pkg import a\n\nif sys.platform == 'win32':\n    f = a.x\nelse:\n    f = a.y\n",
        "pkg/m.py": "from pkg import c\n\n\ndef go():\n    c.f()\n",
    }, "python://demo/module/pkg.m.func.go()"),
    # the same, but both branches infer to one shared value (the decorator's wrapper)
    "conditional_shared_value": ({
        "pkg/__init__.py": "",
        "pkg/lib.py": "def deco(fn):\n    def wrapper(*a):\n        return fn(*a)\n    return wrapper\n\n\n"
                      "@deco\ndef x():\n    pass\n\n\n@deco\ndef y():\n    pass\n",
        "pkg/c.py": "import sys\n\nfrom pkg import lib\n\nif sys.platform == 'win32':\n    f = lib.x\nelse:\n    f = lib.y\n",
        "pkg/m.py": "from pkg import c\n\n\ndef go():\n    c.f()\n",
    }, "python://demo/module/pkg.m.func.go()"),
    # one alias, but its right-hand side's module is imported two ways (and the targets share a
    # decorator's wrapper, so they infer to one value)
    "rhs_imported_two_ways": ({
        "pkg/__init__.py": "",
        "pkg/lib.py": "def deco(fn):\n    def wrapper(*a):\n        return fn(*a)\n    return wrapper\n",
        "pkg/a.py": "from pkg.lib import deco\n\n\n@deco\ndef execute():\n    pass\n",
        "pkg/b.py": "from pkg.lib import deco\n\n\n@deco\ndef execute():\n    pass\n",
        "pkg/u.py": "try:\n    from pkg import a as impl\nexcept ImportError:\n    from pkg import b as impl\n\n"
                    "execute = impl.execute\n",
        "pkg/m.py": "from pkg import u\n\n\ndef go():\n    u.execute()\n",
    }, "python://demo/module/pkg.m.func.go()"),
}


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
@pytest.mark.parametrize("case", sorted(_LOCAL_ALIASES))
def test_an_alias_with_no_single_certain_target_binds_no_project_function(tmp_path, case, oracle_kind):
    """Only a module-level alias with exactly one value is followed. A local or a branch-dependent
    alias would bind to whichever value inference happens to see first."""
    files, caller = _LOCAL_ALIASES[case]
    targets = _call_targets(tmp_path, files, caller, oracle_kind)
    assert not {t for t in targets if t.startswith("python://demo/")}, targets


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_stdlib_calls_keep_their_public_names(tmp_path, oracle_kind):
    """Aliases inside the stdlib (`Lock = _allocate_lock`, `open = TarFile.open`) are not
    followed: the extern keeps the name the caller used, not `_thread::*` or a descriptor."""
    targets = _call_targets(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/s.py": "import tarfile\nimport threading\n\n\ndef go():\n    tarfile.open('x')\n"
                    "    threading.Lock()\n    threading.get_ident()\n",
    }, "python://demo/module/pkg.s.func.go()", oracle_kind)
    assert {"extern://python/tarfile::open", "extern://python/threading::Lock",
            "extern://python/threading::get_ident"} <= targets, targets
    assert not any("_thread" in t or "__get__" in t for t in targets), targets


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_an_alias_of_a_classmethod_gets_no_descriptor_edge(tmp_path, oracle_kind):
    targets = _call_targets(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/b.py": "class Box:\n    @classmethod\n    def make(cls):\n        return cls()\n\n\nmake = Box.make\n",
        "pkg/u.py": "from pkg import b\n\n\ndef go():\n    b.make()\n",
    }, "python://demo/module/pkg.u.func.go()", oracle_kind)
    assert {t for t in targets if t.startswith("python://demo/")} == {
        "python://demo/module/pkg.b.class.box.method.make(cls)"}, targets
    assert not any("builtins.classmethod" in t for t in targets), targets


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_an_alias_reaches_the_function_a_direct_call_would(tmp_path, oracle_kind):
    """Calling through `name = mod.func` binds where calling `mod.func` directly does: a decorated
    function (wrapper, cache, context manager) is the def itself, not what its decorator returns,
    and a project alias of a stdlib name keeps the public name."""
    deco = "import functools\n\n\ndef logged(fn):\n    @functools.wraps(fn)\n    def wrapper(*a, **k):\n" \
           "        return fn(*a, **k)\n    return wrapper\n\n\ndef disabled(fn):\n    return _stub\n\n\n" \
           "def _stub(*a, **k):\n    pass\n"
    lib = "import contextlib\nimport functools\n\nfrom pkg.deco import disabled, logged\n\n\n@logged\n" \
          "def execute(cmd):\n    return cmd\n\n\n@functools.lru_cache\ndef cached():\n    pass\n\n\n" \
          "@contextlib.contextmanager\ndef cm():\n    yield\n\n\n@disabled\ndef work():\n    pass\n"
    common = "import tarfile\nimport threading\n\nfrom pkg import lib\n\nexecute = lib.execute\n" \
             "cached = lib.cached\ncm = lib.cm\nwork = lib.work\nLock = threading.Lock\nopen_tar = tarfile.open\n"
    use = "from pkg import common\n\n\ndef go():\n    common.execute('ls')\n    common.cached()\n" \
          "    common.cm()\n    common.work()\n    common.Lock()\n    common.open_tar('x')\n"
    targets = _call_targets(tmp_path, {"pkg/__init__.py": "", "pkg/deco.py": deco, "pkg/lib.py": lib,
                                       "pkg/common.py": common, "pkg/use.py": use},
                            "python://demo/module/pkg.use.func.go()", oracle_kind)
    assert {"python://demo/module/pkg.lib.func.execute(cmd)", "python://demo/module/pkg.lib.func.cached()",
            "python://demo/module/pkg.lib.func.cm()", "python://demo/module/pkg.lib.func.work()",
            "extern://python/threading::Lock", "extern://python/tarfile::open"} <= targets, targets
    assert not any("_stub" in t or "_thread" in t for t in targets), targets


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_an_alias_is_followed_under_a_symlinked_root(tmp_path, oracle_kind):
    """A git ingest on macOS works in a temp dir under /var -> /private/var. Following an alias
    must stay inside the project as Jedi sees it, not jump to the resolved path."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    files = {
        "pkg/__init__.py": "",
        "pkg/linux/__init__.py": "",
        "pkg/linux/utils.py": "def execute(cmd):\n    return cmd\n",
        "pkg/common/__init__.py": "",
        "pkg/common/utils.py": "from pkg.linux import utils\n\n\ndef _local():\n    pass\n\n\n"
                               "execute = utils.execute\nlocal = _local\n",
        "pkg/agent.py": "from pkg.common import utils\n\n\ndef run():\n    utils.execute('ls')\n    utils.local()\n",
    }
    _materialize(real, files)
    modules = [parse_module((link / rel).read_bytes(), rel) for rel in sorted(files)]
    if oracle_kind == "inline":
        oracle = JediOracle(str(link), modules)
    else:
        oracle = build_precomputed_oracle(str(link), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))
    targets = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
               if e.from_key["id"] == "python://demo/module/pkg.agent.func.run()"}
    assert targets == {"python://demo/module/pkg.linux.utils.func.execute(cmd)",
                       "python://demo/module/pkg.common.utils.func._local()"}, targets


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_an_alias_of_a_property_is_not_followed(tmp_path, oracle_kind):
    """`_ = _translators.primary` (oslo_i18n's idiom): the call runs what the getter returned at
    import time, not the getter, so no edge to the property."""
    targets = _call_targets(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/fac.py": "def _impl(msg):\n    return msg\n\n\nclass Factory:\n    @property\n    def primary(self):\n"
                      "        return _impl\n\n\n_translators = Factory()\n",
        "pkg/i18n.py": "from pkg.fac import _translators\n\n_ = _translators.primary\n",
        "pkg/use.py": "from pkg.i18n import _\n\n\ndef go():\n    _('hi')\n",
    }, "python://demo/module/pkg.use.func.go()", oracle_kind)
    assert not {t for t in targets if t.startswith("python://demo/")}, targets


_CHAIN_OF_FOUR = {
    "pkg/__init__.py": "",
    "pkg/a0.py": "def real():\n    pass\n",
    "pkg/a1.py": "from pkg import a0\n\nf1 = a0.real\n",
    "pkg/a2.py": "from pkg import a1\n\nf2 = a1.f1\n",
    "pkg/a3.py": "from pkg import a2\n\nf3 = a2.f2\n",
    "pkg/a4.py": "from pkg import a3\n\nf4 = a3.f3\n",
    "pkg/m.py": "from pkg import a4\n\n\ndef go():\n    a4.f4()\n",
}


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_chain_of_four_aliases_reaches_the_function(tmp_path, oracle_kind):
    targets = _call_targets(tmp_path, _CHAIN_OF_FOUR, "python://demo/module/pkg.m.func.go()", oracle_kind)
    assert {t for t in targets if t.startswith("python://demo/")} == {
        "python://demo/module/pkg.a0.func.real()"}, targets


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_an_alias_is_followed_in_a_checkout_under_a_site_packages_folder(tmp_path, oracle_kind):
    """Only a site-packages folder inside the project marks dependency code, not one above it."""
    root = tmp_path / "site-packages" / "repo"
    root.mkdir(parents=True)
    targets = _call_targets(root, {
        "pkg/__init__.py": "",
        "pkg/a.py": "def real():\n    pass\n",
        "pkg/b.py": "from pkg import a\n\nf = a.real\n",
        "pkg/m.py": "from pkg import b\n\n\ndef go():\n    b.f()\n",
    }, "python://demo/module/pkg.m.func.go()", oracle_kind)
    assert {t for t in targets if t.startswith("python://demo/")} == {
        "python://demo/module/pkg.a.func.real()"}, targets


def test_an_alias_of_a_property_that_rebinds_a_def_gives_no_answer(tmp_path):
    """`def f(): ...` then `f = factory.primary`: Jedi must not answer with the stale `pkg.i18n.f`,
    which names the def the alias replaced."""
    modules = _materialize(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/fac.py": "def _impl(msg):\n    return msg\n\n\nclass Factory:\n    @property\n    def primary(self):\n"
                      "        return _impl\n\n\n_translators = Factory()\n",
        "pkg/i18n.py": "from pkg.fac import _translators\n\n\ndef f(msg):\n    return msg\n\n\nf = _translators.primary\n",
        "pkg/use.py": "from pkg.i18n import f\n\n\ndef go():\n    f('hi')\n",
    })
    oracle = JediOracle(str(tmp_path), modules)
    assert oracle.resolve_call(str(tmp_path / "pkg/use.py"), 5, 4) is None


def test_an_alias_chain_past_the_hop_limit_gives_no_answer(tmp_path):
    """Five aliases, the last rebinding a def of its own name: when the hops run out, Jedi must
    not answer with the alias statement, whose name is the def it replaced."""
    files = dict(_CHAIN_OF_FOUR)
    files["pkg/a5.py"] = "from pkg import a4\n\n\ndef f5():\n    pass\n\n\nf5 = a4.f4\n"
    files["pkg/m.py"] = "from pkg import a5\n\n\ndef go():\n    a5.f5()\n"
    oracle = JediOracle(str(tmp_path), _materialize(tmp_path, files))
    assert oracle.resolve_call(str(tmp_path / "pkg/m.py"), 5, 7) is None


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_an_undotted_alias_reaches_the_function_it_names(tmp_path, oracle_kind):
    """`run = _run` (or an imported name, `run = real`) is the same re-export as `run = mod.real`:
    one certain value at module scope, so the call reaches the function, not the assignment."""
    modules = {
        "pkg/__init__.py": "",
        "pkg/a.py": "def real():\n    return 1\n",
        "pkg/b.py": "from pkg.a import real\n\n\ndef _impl():\n    return 2\n\n\nrun = real\nstart = _impl\n",
        "pkg/m.py": "from pkg import b\n\n\ndef go():\n    b.run()\n    b.start()\n",
    }
    targets = _call_targets(tmp_path, modules, "python://demo/module/pkg.m.func.go()", oracle_kind)
    assert {t for t in targets if t.startswith("python://demo/")} == {
        "python://demo/module/pkg.a.func.real()", "python://demo/module/pkg.b.func._impl()"}, targets


def test_a_branch_dependent_alias_that_rebinds_a_def_gives_no_answer(tmp_path):
    """`def f(): ...` then `f = a.x` or `f = a.y` by branch: the alias has no single target, and
    Jedi must not fall back to the stale `brpkg.mod.f`, which names the def the alias replaced."""
    modules = _materialize(tmp_path, {
        "brpkg/__init__.py": "",
        "brpkg/a.py": "def x():\n    return 1\n\n\ndef y():\n    return 2\n",
        "brpkg/mod.py": "import os\n\nfrom brpkg import a\n\n\ndef f():\n    return 0\n\n\n"
                      "if os.environ.get('W'):\n    f = a.x\nelse:\n    f = a.y\n",
        "brpkg/m.py": "from brpkg import mod\n\n\ndef go():\n    mod.f()\n",
    })
    oracle = JediOracle(str(tmp_path), modules)
    assert oracle.resolve_call(str(tmp_path / "brpkg/m.py"), 5, 8) is None


def test_an_alias_whose_right_hand_side_resolves_to_nothing_gives_no_answer(tmp_path):
    """`def f(): ...` then `f = gone.f` (a module Jedi can't find): once an alias is being
    followed, a dead end must not fall back to the alias statement, whose name is the stale def."""
    modules = _materialize(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/b.py": "from pkg import mod\n\n\nrun = mod.f\n",
        "pkg/mod.py": "import gone_module_xyz as gone\n\n\ndef f():\n    return 0\n\n\nf = gone.f\n",
        "pkg/m.py": "from pkg import b\n\n\ndef go():\n    b.run()\n",
    })
    oracle = JediOracle(str(tmp_path), modules)
    assert oracle.resolve_call(str(tmp_path / "pkg/m.py"), 5, 6) is None


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_torn_parso_cache_file_is_a_cache_miss_not_a_lost_edge(tmp_path, monkeypatch, oracle_kind):
    """parso writes its pickle cache in place, so a process can read a stub's cache file (here
    typeshed's builtins.pyi, for `classmethod`) while another Jedi process is still writing it.
    That read raised EOFError, the call lost its edge, and which edges went missing depended on
    timing: a cold cache under parallel workers (CI, a first ingest) dropped some. A torn file is
    now a cache miss, so parso parses the source again."""
    import parso.cache

    import jedi

    files = {
        "pkg/__init__.py": "",
        "pkg/b.py": "class Box:\n    @classmethod\n    def make(cls):\n        return cls()\n\n\nmake = Box.make\n",
        "pkg/u.py": "from pkg import b\n\n\ndef go():\n    b.make()\n",
    }
    want = {"python://demo/module/pkg.b.class.box.method.make(cls)"}
    cache = tmp_path / "jedi-cache"
    monkeypatch.setattr(jedi.settings, "cache_directory", str(cache))
    # parso's in-memory cache would answer before the files are read; Jedi holds the dict itself,
    # so it is emptied in place and refilled afterwards rather than replaced
    saved = {grammar: dict(items) for grammar, items in parso.cache.parser_cache.items()}
    try:
        parso.cache.parser_cache.clear()
        targets = _call_targets(tmp_path / "warm", files, "python://demo/module/pkg.u.func.go()", oracle_kind)
        assert {t for t in targets if t.startswith("python://demo/")} == want, targets

        pickles = list(cache.rglob("*.pkl"))
        assert pickles, "jedi wrote no parso cache files"
        for p in pickles:  # what a reader sees mid-write: the first half of the pickle
            p.write_bytes(p.read_bytes()[: p.stat().st_size // 2])
        parso.cache.parser_cache.clear()  # so the next parse reads the torn files
        targets = _call_targets(tmp_path / "torn", files, "python://demo/module/pkg.u.func.go()", oracle_kind)
        assert {t for t in targets if t.startswith("python://demo/")} == want, targets
    finally:
        parso.cache.parser_cache.clear()
        parso.cache.parser_cache.update(saved)


def test_a_parso_without_the_private_cache_loader_leaves_the_ingestor_importable():
    """The torn-cache patch wraps a private parso function and runs when jedi_engine is imported.
    A parso release without that function must cost only the patch, not the import of the Python
    ingestor. A fresh interpreter, so the import really runs (here it already happened)."""
    import os
    import subprocess
    import sys

    code = (
        "import parso.cache\n"
        "if hasattr(parso.cache, '_load_from_file_system'):\n"
        "    del parso.cache._load_from_file_system\n"
        "import auryn.ingestors.python.jedi_engine\n"
        "assert not hasattr(parso.cache, '_load_from_file_system')\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
@pytest.mark.parametrize("path, imports, owner", [
    ("pkg/time.py", "from pkg.time import Clock", "module/pkg.time"),
    ("pkg/time/__init__.py", "from .time import Clock", "package/pkg.time"),
    ("pkg/time/clock.py", "from pkg.time.clock import Clock", "module/pkg.time.clock"),  # no __init__.py
])
def test_a_submodule_named_like_a_builtin_module_is_the_packages_own(
        tmp_path, monkeypatch, path, imports, owner, oracle_kind):
    """Regression: `pkg/time.py` shares its name with a module built into Python, so Jedi never looked at
    the file, and a method inherited from a class of it drew no CALLS edge (heat's `engine/resource.py`,
    where the Python has `resource` built in). A plain `import time` is still Python's, even where
    Auryn's own path leads to that file."""
    monkeypatch.syspath_prepend(tmp_path / "pkg")
    targets = _call_targets(tmp_path, {
        "pkg/__init__.py": "",
        path: "def sleep(n):\n    pass\n\n\nclass Clock:\n    def now(self):\n        return 0\n",
        "pkg/watch.py": f"import time\n\n{imports}\n\n\nclass Watch(Clock):\n    def read(self):\n"
                        "        time.sleep(1)\n        return self.now()\n",
    }, "python://demo/module/pkg.watch.class.watch.method.read(self)", oracle_kind)
    assert targets == {f"python://demo/{owner}.class.clock.method.now(self)", "extern://python/time::sleep"}


def test_a_jedi_without_the_private_lookup_names_keeps_its_own_lookup(monkeypatch):
    """The lookup patch leans on private Jedi names and runs on import. A release without one of them
    must cost only the patch, not the import of the Python ingestor."""
    from jedi.inference.compiled import subprocess

    from auryn.ingestors.python import jedi_engine

    monkeypatch.delattr(subprocess._InferenceStateProcess, "get_module_info")
    monkeypatch.delattr(subprocess.functions, "_from_loader")
    jedi_engine._find_submodules_named_like_builtins()
    assert not hasattr(subprocess._InferenceStateProcess, "get_module_info")


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_file_keeps_its_calls_while_jedi_reads_hundreds_of_others(tmp_path, oracle_kind):
    """Regression: once parso held 600 parsed files it dropped, in the middle of a file, all it took for
    unused: in a checkout older than ten minutes also that file and its base class's, and Jedi answered
    nothing more for it. Here one file calls into more than 600 others and then an inherited method."""
    import os
    import time

    count = 650
    files = {f"pkg/m{i}.py": "def work():\n    pass\n" for i in range(count)}
    files["pkg/__init__.py"] = ""
    files["pkg/base.py"] = "class Base:\n    def finish(self):\n        pass\n"
    files["pkg/driver.py"] = (
        "from pkg.base import Base\n"
        + "".join(f"from pkg import m{i}\n" for i in range(count))
        + "\n\nclass Driver(Base):\n    def run(self):\n"
        + "".join(f"        m{i}.work()\n" for i in range(count))
        + "        self.finish()\n"
    )
    modules = _materialize(tmp_path, files)
    yesterday = time.time() - 86400
    for rel in files:
        os.utime(tmp_path / rel, (yesterday, yesterday))
    oracle = (JediOracle(str(tmp_path), modules) if oracle_kind == "inline"
              else build_precomputed_oracle(str(tmp_path), modules, workers=1))
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))

    callees = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
               if e.from_key["id"] == "python://demo/module/pkg.driver.class.driver.method.run(self)"}
    assert "python://demo/module/pkg.base.class.base.method.finish(self)" in callees
    assert len(callees) == count + 1


def test_emptying_parsos_memory_between_two_files_loses_no_answer(tmp_path, monkeypatch):
    """A worker that holds many parsed files empties parso's memory before its next file, and drops the
    Scripts of alias files with it, which still rely on it. Done before every file, that changes no
    answer, and no earlier file stays in memory."""
    import parso.cache

    from auryn.ingestors.python import jedi_engine

    files = {f"pkg/use{i}.py": "from pkg import alias\n\n\ndef go():\n    alias.run()\n" for i in range(3)}
    files |= {"pkg/__init__.py": "", "pkg/real.py": "def work():\n    pass\n",
              "pkg/alias.py": "from pkg import real\n\nrun = real.work\n"}
    modules = _materialize(tmp_path, files)
    monkeypatch.setattr(jedi_engine, "_PARSED_FILES_LIMIT", 1)
    oracle = build_precomputed_oracle(str(tmp_path), modules, workers=1)

    assert {oracle.resolve_call(f"pkg/use{i}.py", 5, 10) for i in range(3)} == {"pkg.real.work"}
    held = {path.name for items in parso.cache.parser_cache.values() for path in items if path}
    assert "use2.py" in held and not {"use0.py", "use1.py"} & held


# -- several candidates: no answer may depend on the order Jedi lists them in (#933) -----------

_SEVERAL = {
    "pkg/__init__.py": "",
    "pkg/m.py": "class A:\n    def run(self):\n        pass\n\n\n"
                "class B:\n    def run(self):\n        pass\n\n\n"
                "class Holder:\n    def __init__(self, flag):\n        self.value = None\n"
                "        if flag:\n            self.value = 'text'\n        self.target = A() if flag else B()\n\n"
                "    def go(self):\n        self.target.run()\n",
}


def _resolved(tmp_path, oracle_kind):
    modules = _materialize(tmp_path, _SEVERAL)
    if oracle_kind == "inline":
        oracle = JediOracle(str(tmp_path), modules)
    else:
        oracle = build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))
    calls = {(str(e.from_key["id"]), str(e.to_key["id"])) for e in _edges_of(items, "CALLS")}
    fields = {n.key["id"]: n.properties["type"] for n in _nodes(items) if n.label == "Field"}
    return calls, fields


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_answers_do_not_depend_on_the_order_jedi_lists_candidates_in(tmp_path, monkeypatch, oracle_kind):
    """A pool worker's Jedi caches can reorder the definitions it answers with, so whichever came
    first used to win and the deep pass differed run to run. Reversing every answer changes nothing."""
    import jedi

    expected = _resolved(tmp_path, oracle_kind)
    infer, goto = jedi.Script.infer, jedi.Script.goto
    monkeypatch.setattr(jedi.Script, "infer", lambda self, *a, **k: list(reversed(infer(self, *a, **k))))
    monkeypatch.setattr(jedi.Script, "goto", lambda self, *a, **k: list(reversed(goto(self, *a, **k))))
    assert _resolved(tmp_path, oracle_kind) == expected


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_call_with_several_possible_callees_binds_none_of_them(tmp_path, oracle_kind):
    """`self.target` is an A or a B: an edge to either `run` would be a guess, so there is none.
    An attribute that may hold several types gets all of them, not one."""
    calls, fields = _resolved(tmp_path, oracle_kind)
    go = "python://demo/module/pkg.m.class.holder.method.go(self)"
    assert not {dst for src, dst in calls if src == go}, calls
    holder = "python://demo/module/pkg.m.class.holder"
    assert fields[ids.attribute_id(holder, "value")] == "NoneType | str"


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_long_method_binds_its_last_self_call(tmp_path, oracle_kind):
    """Regression: one Script answers every query of a file, and Jedi caps how much it infers in
    one function for the Script's whole life, so past about 300 queries in a method every later
    call in it -- here the final `self.target()` -- came back unbound and drew no CALLS edge."""
    body = "".join(f"        v{i} = self.helper()\n" for i in range(320))
    modules = _materialize(tmp_path, {
        "app.py": (
            "class C:\n"
            "    def run(self):\n"
            f"{body}"
            "        self.target()\n"
            "\n"
            "    def helper(self):\n"
            "        return 1\n"
            "\n"
            "    def target(self):\n"
            "        pass\n"
        ),
    })
    if oracle_kind == "inline":
        oracle = JediOracle(str(tmp_path), modules)
    else:
        oracle = build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))

    callees = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
               if e.from_key["id"] == "python://demo/module/app.class.c.method.run(self)"}
    assert "python://demo/module/app.class.c.method.target(self)" in callees


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_import_of_a_root_package_reexport_binds_to_its_definition(tmp_path, oracle_kind):
    """The ingested directory is itself a package whose `__init__.py` re-exports names. Jedi can't
    follow the root's relative imports, so `from . import work` falls back to the ast rules, which
    follow the re-export to `helper.work` -- as Jedi does for `from . import work` inside package
    `pkg`. They hop through a sub-package's own re-export, bind a class constructor alike, reach a
    re-exported module (`tools.run()`) and an external name (`dumps` -> json's placeholder), leave
    a name nothing defines unbound (no placeholder), and never apply to a bare `import
    notinstalled_lib` the root also re-exports."""
    modules = _materialize(tmp_path, {
        "__init__.py": "from json import dumps\nfrom .helper import work, Tool\nfrom .helper import work as notinstalled_lib\n"
                       "from .sub import deep, tools\n",
        "helper.py": "def work():\n    return 1\n\n\nclass Tool:\n    def __init__(self):\n        pass\n",
        "sub/__init__.py": "from .impl import deep\n",
        "sub/impl.py": "def deep():\n    return 3\n",
        "sub/tools.py": "def run():\n    return 4\n",
        "caller.py": "import notinstalled_lib\nfrom . import work, Tool, deep, tools, dumps, missing\n\n\n"
                     "def call():\n    work()\n    Tool()\n    deep()\n    tools.run()\n    dumps({})\n"
                     "    missing()\n    notinstalled_lib.fetch()\n",
    })
    oracle = JediOracle(str(tmp_path), modules) if oracle_kind == "inline" else build_precomputed_oracle(str(tmp_path), modules, workers=1)
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))

    targets = {str(e.to_key["id"]) for e in _edges_of(items, "CALLS")
               if e.from_key["id"] == f"{_PROJ}/module/caller.func.call()"}
    assert targets == {
        f"{_PROJ}/module/helper.func.work()",
        f"{_PROJ}/module/helper.class.tool.method.__init__(self)",
        f"{_PROJ}/module/sub.impl.func.deep()",
        f"{_PROJ}/module/sub.tools.func.run()",
        "extern://python/json::dumps",
        "extern://python/notinstalled_lib::fetch",
    }
    assert {str(n.key["id"]) for n in _nodes(items) if str(n.key["id"]).startswith("extern://")} >= {
        "extern://python/json::dumps"}
    assert not [n for n in _nodes(items) if "missing" in str(n.key["id"])]


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_defs_under_module_and_class_level_blocks_are_nodes_jedi_resolves(tmp_path, oracle_kind):
    """`if not settings.TEST_SERVER_MODE: def test_x(): ...` (moto) defines a module-level test: it
    is a node, its calls resolve, and so does a call to it; a method under a class-level `if` too."""
    modules = _materialize(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/lib.py": "def put_object():\n    return 1\n",
        "pkg/test_lib.py": (
            "import os\n"
            "from pkg.lib import put_object\n"
            "\n"
            "if not os.environ.get('SERVER_MODE'):\n"
            "    def test_guarded():\n"
            "        return put_object()\n"
            "\n"
            "try:\n"
            "    class TestK:\n"
            "        if True:\n"
            "            def test_m(self):\n"
            "                return test_guarded()\n"
            "except ImportError:\n"
            "    pass\n"
        ),
    })
    oracle = (JediOracle(str(tmp_path), modules) if oracle_kind == "inline"
              else build_precomputed_oracle(str(tmp_path), modules, workers=1))
    items = list(resolution.resolve(modules, _PROJ, oracle=oracle))
    guarded = "python://demo/module/pkg.test_lib.func.test_guarded()"
    method = "python://demo/module/pkg.test_lib.class.testk.method.test_m(self)"
    assert _node(items, guarded) and _node(items, method)
    calls = {(e.from_key["id"], str(e.to_key["id"])) for e in _edges_of(items, "CALLS")}
    assert (guarded, "python://demo/module/pkg.lib.func.put_object()") in calls
    assert (method, guarded) in calls


# -- text that isn't ASCII, earlier on the line (#1201) ---------------------------------------------

_ACCENTS = "'éééééééééééé'"  # 12 characters, 24 bytes: a byte column points well past the name


def _resolve_bytes(tmp_path, source, oracle_kind):
    (tmp_path / "m.py").write_bytes(source)
    modules = [parse_module(source, "m.py")]
    oracle = (JediOracle(str(tmp_path), modules) if oracle_kind == "inline"
              else build_precomputed_oracle(str(tmp_path), modules, workers=1))
    return list(resolution.resolve(modules, _PROJ, oracle=oracle))


def _callees(items, caller):
    return {str(e.to_key["id"]).replace("python://demo/module/m.", "") for e in _edges_of(items, "CALLS")
            if e.from_key["id"] == f"python://demo/module/m.{caller}"}


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
@pytest.mark.parametrize("expression, callees", [
    (f"({_ACCENTS}, self.close())", {"close"}),
    (f"[{_ACCENTS}, self.close]", {"close"}),  # a function used as a value
    ("('😀😀', self.close())", {"close"}),  # the byte column was on the `)`
    (f"({_ACCENTS}, self.close(), self.other())", {"close", "other"}),
    (f"f{_ACCENTS[:-1]}{{self.close()}}'", {"close"}),
    (f"('''é\n{_ACCENTS[1:-1]}''', self.close())", {"close"}),  # the line starts inside a string
    (f"({_ACCENTS}, self.été())", {"été"}),
])
def test_a_method_after_non_ascii_text_on_its_line_is_resolved(tmp_path, expression, callees, oracle_kind):
    source = ("class A:\n    def close(self): pass\n\n    def other(self): pass\n\n    def été(self): pass\n\n"
              f"    def go(self):\n        return {expression}\n")
    items = _resolve_bytes(tmp_path, source.encode(), oracle_kind)
    assert _callees(items, "class.a.method.go(self)") == {f"class.a.method.{name}(self)" for name in callees}


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_type_after_non_ascii_text_on_its_line_is_inferred(tmp_path, oracle_kind):
    source = (f"class B: pass\n\nclass A:\n    s = {_ACCENTS}; first = B()\n\n"
              f"    def __init__(self, label={_ACCENTS}, count=1):\n        s = {_ACCENTS}; self.conn = B()\n")
    items = _resolve_bytes(tmp_path, source.encode(), oracle_kind)
    types = {n.properties["name"]: n.properties["type"] for n in _nodes(items) if "type_source" in n.properties}
    assert {name: types[name] for name in ("first", "count", "conn")} == {"first": "B", "count": "int", "conn": "B"}


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
@pytest.mark.parametrize("name", ["e\u0301te\u0301", "\u0958", "\ufb01n"], ids=["combining", "longer-normalized", "ligature"])
def test_a_name_python_normalizes_is_resolved(tmp_path, name, oracle_kind):
    """Python normalizes a name (NFKC) and so does `ast`; Jedi gives it as the source spells it."""
    source = (f"def {name}(): pass\n\nclass B: pass\n\nclass A:\n    def {name}(self): pass\n\n"
              f"    def go(self):\n        self.{name}_b = B()\n        return {_ACCENTS}, {name}(), self.{name}()\n")
    items = _resolve_bytes(tmp_path, source.encode(), oracle_kind)
    known = unicodedata.normalize("NFKC", name)
    assert _callees(items, "class.a.method.go(self)") == {f"func.{known}()", f"class.a.method.{known}(self)", "class.b"}
    types = {n.properties["name"]: n.properties["type"] for n in _nodes(items) if "type_source" in n.properties}
    assert types[f"{known}_b"] == "B"


@pytest.mark.parametrize("oracle_kind", ["inline", "precomputed"])
def test_a_lone_carriage_return_ends_a_line(tmp_path, oracle_kind):
    """As for `ast` and Jedi. The accents are on the line after the call's: counted as its own, they
    would move it."""
    source = f"# x\ry = 2\nclass A:\n    def close(self): pass\n\n    def go(self):\n        self.close()\n        # {_ACCENTS * 3}\n"
    items = _resolve_bytes(tmp_path, source.encode(), oracle_kind)
    assert _callees(items, "class.a.method.go(self)") == {"class.a.method.close(self)"}
    assert _node(items, "python://demo/module/m.class.a.method.go(self)").properties["source"].startswith("def go(self):")


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_name_columns_count_characters(newline):
    """A name's position is on it, counted in characters as Jedi does, whatever ends the lines and with a
    BOM, which isn't part of the first one."""
    source = f"\ufeffrun({_ACCENTS}, fn, a.été, a.b())\ndef f(é, b):\n    {_ACCENTS}, b.é(), b.c()\n"
    module = parse_module(source.replace("\n", newline).encode(), "m.py")
    lines = source.removeprefix("\ufeff").split("\n")
    function = module.functions[0]
    names = [(c.name, c.line, c.col) for c in (*module.calls, *function.calls)]
    names += [(p.name, p.name_line, p.name_col) for p in function.params]
    assert [name for name, _, _ in names] == ["run", "fn", "été", "b", "é", "c", "é", "b"]
    for name, line, col in names:
        assert any(lines[line - 1].startswith(name, start) for start in range(col - len(name) + 1, col + 1))


def test_a_column_far_into_a_long_line_is_counted_without_keeping_every_byte():
    line = "x = '" + "é中😀a" * 50_000 + "', fn"
    source = _Source("# é\n" + line)
    columns = {len(line[:column].encode()): column for column in (0, 5, 1_000, 123_456, len(line) - 1)}
    tracemalloc.start()
    try:
        assert {col: source.character_column(2, col) for col in columns} == columns
        assert tracemalloc.get_traced_memory()[1] < len(line)  # it is 4 bytes to a character at most
    finally:
        tracemalloc.stop()
