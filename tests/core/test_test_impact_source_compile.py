"""Code a test compiles from source is the test's (issue #1234): `torch.jit.script` reads a function's
source and runs it compiled, so coverage.py sees none of its lines run; the recording credits the
test with the body of each function it compiles (a module's `forward`, its submodules', the
functions they call), cached or not. Real pytest runs in a temp project.

Torch is too heavy for CI: the project carries a small `torch` of its own (`vendor/`) with
TorchScript's seams -- source read through `torch.jit.frontend.get_jit_def`, compilation through
`torch.jit._script._script_impl`, functions cached and a module class's methods compiled once,
the compiled code run under a file name of its own (no line of the project's runs). Where the real
torch is installed (in this Python, or the one $AURYN_TEST_TORCH_PYTHON names), the same project
runs against it too."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import auryn_select, ingest, source_compile, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

T = "tests/test_model.py::"

MODEL = """\
import torch


def helper(x):
    return x + 1


class Stem(torch.nn.Module):
    def forward(self, x):
        return helper(x) * 2


class Net(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.stem = Stem()

    def forward(self, x):
        return self.stem(x) + 3


def scripted(x):
    return helper(x) - 1


def eager(x):
    return x * 10


class Box:
    def __init__(self, x: torch.Tensor):
        self.x = x

    def get(self) -> torch.Tensor:
        return self.x + 1


def box_a(x):
    return Box(x).get()


def box_b(x):
    return Box(x).get() * 2


from pkg import shapes  # noqa: E402


def shape_a(x):
    return shapes.Shape(x).get()


def shape_b(x):
    return shapes.Shape(x).get() * 2


def box_c(b: Box) -> torch.Tensor:
    return b.get()


import pkg.shapes  # noqa: E402


def shape_c(x):
    return pkg.shapes.Shape(x).get() * 3
"""

SHAPES = """\
import torch


class Shape:
    def __init__(self, x: torch.Tensor):
        self.x = x

    def get(self) -> torch.Tensor:
        return self.x - 1
"""
HELPER, STEM, NET, SCRIPTED, EAGER = {5}, {10}, {19}, {23}, {27}  # the body lines of each
BOX, BOX_A, BOX_B = {32, 35}, {39}, {43}
SHAPE_A, SHAPE_B, BOX_C, SHAPE_C, SHAPE = {50}, {54}, {58}, {65}, {6, 9}  # SHAPE: in pkg/shapes.py
COMPILED = NET | STEM | HELPER | SCRIPTED | BOX | BOX_A | BOX_B | SHAPE_A | SHAPE_B | BOX_C | SHAPE_C

TESTS = """\
import pytest
import torch

from pkg import model


def _t(x):
    return torch.tensor(x) if hasattr(torch, "tensor") else x


def test_net():
    assert int(torch.jit.script(model.Net())(_t(1))) == 7


def test_net_again():  # the class's methods compiled already, `helper` cached
    assert int(torch.jit.script(model.Net())(_t(2))) == 9


def test_fn():
    assert int(torch.jit.script(model.scripted)(_t(1))) == 1


def test_fn_again():  # cached: its source isn't read again
    assert int(torch.jit.script(model.scripted)(_t(2))) == 2


@pytest.mark.parametrize("stem", [True, False])
def test_case(stem):
    if stem:
        assert int(torch.jit.script(model.Stem())(_t(1))) == 4
    else:
        assert model.eager(1) == 10


def test_eager():
    assert model.eager(1) == 10


def test_box_a():
    assert int(torch.jit.script(model.box_a)(_t(1))) == 2


def test_box_b():  # Box is in TorchScript's class cache: nothing of it is read again
    assert int(torch.jit.script(model.box_b)(_t(1))) == 4


def test_shape_a():
    assert int(torch.jit.script(model.shape_a)(_t(3))) == 2


def test_shape_b():  # a cached class named through its module
    assert int(torch.jit.script(model.shape_b)(_t(3))) == 4


def test_box_c():  # a cached class named only in an annotation
    torch.jit.script(model.box_c)


def test_shape_c():  # through a package and its module
    assert int(torch.jit.script(model.shape_c)(_t(3))) == 6
"""

# Real torch only: TorchScript resolves a class's names off the frame that called `script`
FRAMES = """\
import torch


def test_local_alias():
    Alias = torch.Tensor

    @torch.jit.script
    class Local:
        def __init__(self, x: Alias):
            self.x = x

    assert int(Local(torch.tensor(3)).x) == 3
"""

# TorchScript's seams, as torch 2 has them
FAKE = {
    "vendor/torch/__init__.py": "Tensor = int\nfrom torch import jit, nn\n",
    "vendor/torch/nn.py": """\
        class Module:
            def __init__(self):
                pass

            def __call__(self, *args):
                return self.forward(*args)
        """,
    "vendor/torch/jit/__init__.py": "from torch.jit import _recursive\nfrom torch.jit._script import script\n",
    "vendor/torch/jit/_recursive.py": """\
        import types

        from torch.jit.frontend import get_jit_def
        from torch.nn import Module

        _methods = {}
        _classes = {}


        def _compile_and_register_class(obj, rcb=None, qualified_name=None):
            from torch.jit._script import _compile
            if obj not in _classes:
                methods = {k: _compile(get_jit_def(v, k), v) for k, v in vars(obj).items()
                           if isinstance(v, types.FunctionType)}
                _classes[obj] = type(obj.__name__, (), methods)
            return _classes[obj]


        class ScriptModule:
            def __init__(self, fwd, attrs):
                self.__dict__.update(attrs)
                self._fwd = fwd

            def __call__(self, *args):
                return self._fwd(self, *args)


        def create_script_module_impl(m):
            from torch.jit._script import _compile
            cls = type(m)
            src = get_jit_def(cls.forward, "forward", self_name="RecursiveScriptModule")  # stubs: every time
            attrs = {k: create_script_module_impl(v) if isinstance(v, Module) else v for k, v in vars(m).items()}
            if cls not in _methods:  # compiled once per class
                _methods[cls] = _compile(src, cls.forward)
            return ScriptModule(_methods[cls], attrs)
        """,
    "vendor/torch/jit/frontend.py": """\
        import inspect


        def get_jit_def(fn, def_name, self_name=None):
            return inspect.getsource(fn)
        """,
    "vendor/torch/jit/_script.py": """\
        import textwrap
        import types

        import torch
        from torch.jit.frontend import get_jit_def
        from torch.nn import Module

        _functions = {}


        def _compile(src, fn):
            env = dict(fn.__globals__)
            def cls(value):  # a class compiled before comes from the cache, with no Python call (C++ resolver)
                return torch.jit._recursive._classes.get(value) or \
                    torch.jit._recursive._compile_and_register_class(value)

            def is_cls(value):
                return isinstance(value, type) and not issubclass(value, torch.nn.Module)

            def wrap(mod, names, seen=()):
                over = {}
                for n in names:
                    v = vars(mod).get(n)
                    if is_cls(v):
                        over[n] = cls(v)
                    elif isinstance(v, types.ModuleType) and v not in seen:
                        over[n] = wrap(v, names, seen + (mod,))
                return types.SimpleNamespace(**{**vars(mod), **over})

            for name in fn.__code__.co_names:  # what it calls, compiled (recursive scripting)
                value = env.get(name)
                if isinstance(value, types.FunctionType):
                    env[name] = script(value)
                elif is_cls(value):
                    env[name] = cls(value)
                elif isinstance(value, types.ModuleType):  # `module.Class`, `pkg.module.Class`
                    env[name] = wrap(value, fn.__code__.co_names)
            for value in fn.__annotations__.values():
                if is_cls(value):
                    cls(value)
            ns = {}
            exec(compile(textwrap.dedent(src), "<torchscript>", "exec"), env, ns)
            return next(iter(ns.values()))


        def _script_impl(obj, optimize=None, _frames_up=0, _rcb=None):
            if isinstance(obj, Module):
                return torch.jit._recursive.create_script_module_impl(obj)
            if obj not in _functions:
                _functions[obj] = _compile(get_jit_def(obj, obj.__name__), obj)
            return _functions[obj]


        def script(obj):
            return _script_impl(obj)
        """,
}


def _torch_python():
    """A Python with the real torch, pytest and pytest-cov, else None."""
    cands = [os.environ.get("AURYN_TEST_TORCH_PYTHON"), sys.executable]
    for py in filter(None, cands):
        res = subprocess.run([py, "-c", "import torch, pytest_cov"], capture_output=True)
        if res.returncode == 0:
            return py
    return None


def _project(tmp_path, fake=True, ini=""):
    root = tmp_path / "proj"
    files = {"pytest.ini": "[pytest]\n" + ("pythonpath = vendor\n" if fake else "") + ini,
             "pkg/__init__.py": "", "pkg/model.py": MODEL, "pkg/shapes.py": SHAPES, "tests/__init__.py": "", "tests/test_model.py": TESTS}
    if fake:
        files.update(FAKE)
    else:
        files["tests/test_frames.py"] = FRAMES
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:  # a CI runner has no git identity
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return root, repo


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _run(root, jobs=1, python=None):
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=python or sys.executable, jobs=jobs)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    return out


def _model(out, test, path="pkg/model.py"):
    return out.coverage.get(T + test, {}).get(path, set())


def _check(out):
    """Each test is credited with what it compiled, and only that."""
    for test in ("test_net", "test_net_again"):  # a submodule's forward, and the function it calls
        assert NET | STEM | HELPER <= _model(out, test), test
    for test in ("test_fn", "test_fn_again"):
        got = _model(out, test)
        assert SCRIPTED | HELPER <= got and not (got & (NET | STEM)), test
    assert STEM | HELPER <= _model(out, "test_case[True]")
    assert not _model(out, "test_case[True]") & (NET | SCRIPTED)
    assert not _model(out, "test_case[False]") & COMPILED
    assert not _model(out, "test_eager") & COMPILED
    # a class compiled for one test, then found in the compiler's cache for another
    assert BOX | BOX_A <= _model(out, "test_box_a") and not _model(out, "test_box_a") & BOX_B
    assert BOX | BOX_B <= _model(out, "test_box_b") and not _model(out, "test_box_b") & BOX_A
    for test, own in (("test_shape_a", SHAPE_A), ("test_shape_b", SHAPE_B), ("test_shape_c", SHAPE_C)):
        assert own <= _model(out, test) and SHAPE <= _model(out, test, "pkg/shapes.py"), test
    assert BOX | BOX_C <= _model(out, "test_box_c")  # through an annotation
    assert not out.everywhere.get("pkg/model.py", set()) & COMPILED


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    pytest.importorskip("pytest_cov")
    return _project(tmp_path_factory.mktemp("compile"))


def test_the_functions_a_test_compiles_are_its_own(project):
    _check(_run(project[0]))


def test_pytest_xdist_workers_credit_what_their_tests_compile(project):
    pytest.importorskip("xdist")
    _check(_run(project[0], jobs=2))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="--forked: Linux only (macOS forks crash in BLAS)")
def test_forked_tests_credit_what_they_compile(tmp_path):
    pytest.importorskip("pytest_cov")
    pytest.importorskip("pytest_forked")
    root, _ = _project(tmp_path, ini="addopts = --forked\n")
    _check(_run(root))


def test_the_real_torch(tmp_path):
    python = _torch_python()
    if python is None:
        pytest.skip("torch isn't installed (set $AURYN_TEST_TORCH_PYTHON to a Python that has it)")
    root, _ = _project(tmp_path, fake=False)
    _check(_run(root, python=python))
    if subprocess.run([python, "-c", "import xdist"]).returncode == 0:
        _check(_run(root, jobs=2, python=python))
    if sys.platform.startswith("linux") and subprocess.run([python, "-c", "import pytest_forked"]).returncode == 0:
        root, _ = _project(tmp_path / "forked", fake=False, ini="addopts = --forked\n")
        _check(_run(root, python=python))


def test_a_change_to_a_compiled_function_selects_the_tests_compiling_it(monkeypatch, graph, tmp_path):
    pytest.importorskip("pytest_cov")
    root, repo = _project(tmp_path)
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out = _run(root)
    test_impact.mark_tests(graph, out.listed, str(root), unmark=True)
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded)
    model = root / "pkg" / "model.py"
    model.write_text(model.read_text().replace("return helper(x) * 2", "return helper(x) * 3"))
    head = _commit(repo, "stem")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    plugin = tmp_path / "select"
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json",
                                       "--pytest-plugin", str(plugin)])
    assert res.exit_code == 0, res.output
    # by case: the case that scripted it, not the one that didn't
    assert set(json.loads(res.stdout[res.stdout.index("{"):])["tests"]) == {T + "test_net", T + "test_net_again",
                                                                            T + "test_case[True]"}
    assert set((plugin / auryn_select.TESTS_FILE).read_text().split()) == set(
        [T + "test_net", T + "test_net_again", T + "test_case[True]"])


def test_without_the_hook_nothing_compiled_is_credited(project, tmp_path, monkeypatch):
    """The fake is faithful: no line of a compiled function runs under the tracer."""
    pytest.importorskip("pytest_cov")
    stub = tmp_path / "stub" / "source_compile.py"
    stub.parent.mkdir()
    stub.write_text(f"OUT = {source_compile.OUT!r}\n\ndef setup():\n    pass\n")
    monkeypatch.setattr(test_collect.source_compile, "__file__", str(stub))
    out = _run(project[0])
    for test in ("test_net", "test_net_again", "test_fn", "test_fn_again", "test_case[True]", "test_box_a",
                 "test_box_b", "test_shape_a", "test_shape_b", "test_box_c", "test_shape_c"):
        assert not _model(out, test) & COMPILED, test


def test_without_torch_nothing_is_hooked(tmp_path):
    """A run that never imports a compiler: nothing patched but the import watch, nothing written."""
    out = tmp_path / "compiled"
    shutil.copyfile(source_compile.__file__, tmp_path / "auryn_srccompile.py")
    code = ("import sys, auryn_srccompile as s; s.setup(); import json, email.parser; "
            "assert not s._done and 'torch' not in sys.modules; print('ok')")
    env = dict(os.environ, PYTHONPATH=str(tmp_path), **{source_compile.OUT: str(out)})
    res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=tmp_path)
    assert res.stdout.strip() == "ok", res.stderr
    assert not list(tmp_path.glob("compiled*"))
