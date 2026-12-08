"""Offline tests for the Jedi engine -- the default deep engine.

Jedi runs in-process (pure-Python pip dep), so this needs no FalkorDB and no external
toolchain. It asserts the semantic upgrade over the ast engine: inferred variable/attribute
types, and receiver-typed call resolution (`conn.execute` -> `Connection.execute`), all with
honest provenance. This is the payoff of choosing Jedi over both a plain ast parser and an
out-of-process type checker.
"""

from __future__ import annotations

import signal
from pathlib import Path

import pytest

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.python import ids, resolution
from auryn.ingestors.python.file_parser import parse_module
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


def test_collect_queries_includes_module_scope_calls():
    # a top-level (module-scope) call -- e.g. a module-level lambda's body -- must be in the jedi query
    # set, else the precomputed oracle returns no target for it during deep ingestion (#785 review)
    from auryn.ingestors.python.jedi_engine import _collect_queries

    m = parse_module(b"def helper():\n    return 1\n\nx = helper()\n", "m.py")
    assert m.calls  # the parser captured the module-scope call
    _types, call_positions = _collect_queries(m)
    assert (m.calls[0].line, m.calls[0].col) in call_positions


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
