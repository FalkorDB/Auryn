"""Auryn's reader of coverage.py data (core/coverage_reader.py): what `auryn coverage collect` reads
a pytest run's per-test coverage with instead of `coverage json --show-contexts`. It must read
exactly what that report holds; the report stays the fallback."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import types

import pytest
from auryn.core import coverage_reader, test_collect, test_impact

pytest.importorskip("pytest_cov")


def _write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))


# enough modules for the reader to read them in a process pool (it reads a few files inline)
_MODS = {f"pkg/m{i}.py": f"def f{i}(x):\n    if x:\n        return {i}\n    return -{i}\n" for i in range(24)}
PROJECT = {
    "pytest.ini": "[pytest]\n",
    "pkg/__init__.py": "",
    "pkg/lib.py": "def build():\n    return 1\n\n\ndef plain():\n    return 2\n",
    "pkg/reg.py": "def register():\n    return 3\n\n\nREG = register()\n",
    "conftest.py": "import pkg.lib\n",
    **_MODS,
    "tests/test_a.py": """\
        import os

        import pytest
        import pkg.reg
        from pkg.lib import build
        from pkg import m1, m2, m3

        BUILT = build()


        def test_a():
            assert BUILT == 1 and m1.f1(1) == 1


        @pytest.mark.parametrize("x", ["a|b", "c[0]", ""])
        def test_cases(x):
            assert m2.f2(x) in (2, -2)


        def test_generated():
            # code without a source file (attrs' tests exec generated code under a made-up name)
            fake = os.path.join(os.path.dirname(__file__), "..", "__init__")
            exec(compile("x = 1\\ny = 2\\n", os.path.abspath(fake), "exec"), {})
            assert m3.f3(0) == -3
    """,
    "tests/test_b.py": """\
        import pkg
        from pkg.lib import plain


        class TestB:
            def test_b(self):
                import importlib
                for i in range(24):
                    importlib.import_module(f"pkg.m{i}").__dict__[f"f{i}"](i % 2)
                assert plain() == 2
    """,
}


def _record(tmp_path):
    """A pytest-cov run of PROJECT with per-test contexts: the data file."""
    _write(tmp_path, PROJECT)
    data = tmp_path / ".coverage"
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly",
                          "-n", "0", "--cov=.", "--cov-context=test", "--cov-report="],
                         cwd=tmp_path, env={**_env(), "COVERAGE_FILE": str(data)}, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    return data


def _env():
    import os

    return {k: v for k, v in os.environ.items() if not k.startswith(("COV_CORE", "COVERAGE"))}


def test_the_reader_reads_what_coverage_json_reports(tmp_path):
    data = _record(tmp_path)
    js, grouped = tmp_path / "cov.json", tmp_path / "grouped.json"
    subprocess.run([sys.executable, "-m", "coverage", "json", "-q", "-i", "--show-contexts", "-o", str(js)],
                   cwd=tmp_path, env={**_env(), "COVERAGE_FILE": str(data)}, check=True)
    res = subprocess.run([sys.executable, coverage_reader.__file__, str(data), str(grouped), "4"],
                         cwd=tmp_path, env=_env(), capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    report = json.loads(grouped.read_text())
    want = json.loads(js.read_text())["files"]
    import coverage

    measured = coverage.CoverageData(basename=str(data))
    measured.read()
    assert str(tmp_path / "__init__") in measured.measured_files()
    # the same files: the one coverage.py finds no source for is skipped by both
    assert sorted(f for f, _ in report["files"]) == sorted(want) and "__init__" not in want
    # the same contexts for every line of every file
    for f, groups in report["files"]:
        by_line: dict[str, set[str]] = {}
        for lines, ctxs in groups:
            for ln in lines:
                by_line.setdefault(str(ln), set()).update(report["contexts"][c] for c in ctxs)
        assert by_line == {ln: set(cs) for ln, cs in want[f]["contexts"].items()}, f
    assert "tests/test_a.py::test_cases[a|b]|run" in report["contexts"]
    # and read into the same tests, parameter cases (a `|` in one) included
    every_a, every_b = {}, {}
    a = test_impact.read_pytest_json(str(grouped), str(tmp_path), everywhere=every_a)
    b = test_impact.read_pytest_json(str(js), str(tmp_path), everywhere=every_b)
    assert a == b and every_a == every_b
    assert {"tests/test_a.py::test_cases[a|b]", "tests/test_a.py::test_cases[c[0]]",
            "tests/test_a.py::test_cases[]"} <= set(a)


def test_the_reader_reads_inline_and_in_a_pool_alike(tmp_path):
    data = _record(tmp_path)
    one, many = tmp_path / "one.json", tmp_path / "many.json"
    for dest, jobs in ((one, "1"), (many, "3")):
        subprocess.run([sys.executable, coverage_reader.__file__, str(data), str(dest), jobs],
                       cwd=tmp_path, env=_env(), check=True)
    assert test_impact.read_pytest_json(str(one), str(tmp_path)) == test_impact.read_pytest_json(str(many), str(tmp_path))


def test_the_reader_says_when_there_is_nothing_to_report(tmp_path):
    import coverage

    data = tmp_path / ".coverage"
    coverage.CoverageData(basename=str(data)).write()
    res = subprocess.run([sys.executable, coverage_reader.__file__, str(data), str(tmp_path / "o.json"), "2"],
                         cwd=tmp_path, env=_env(), capture_output=True, text=True)
    assert res.returncode == 2 and not (tmp_path / "o.json").exists()


@pytest.mark.parametrize("setting", ["omit = pkg/*", "include = tests/*", "omit = pkg/*\nfail_under = 100"])
@pytest.mark.parametrize("by", ["the reader", "coverage json"])
def test_what_the_report_leaves_out_is_read_all_the_same(tmp_path, monkeypatch, setting, by):
    """[report] include/omit choose what people are shown: the file was measured, and a change to it
    would otherwise select every test, as code no test is known to run."""
    _write(tmp_path, {**PROJECT, ".coveragerc": f"[report]\n{setting}\n"})
    broken = tmp_path / "broken.py"
    broken.write_text("import sys\nsys.exit(3)\n")
    out, _ = _collect(tmp_path, monkeypatch, None if by == "the reader" else broken)
    assert "pkg/lib.py" in out.coverage["tests/test_b.py::TestB::test_b"]


def test_the_reader_leaves_paths_remapping_to_coverage_json(tmp_path):
    """coverage.py remaps file names under [paths] (chained groups included) as it reports; the
    data file alone doesn't hold every step, so the reader hands such a project to `coverage json`."""
    data = _record(tmp_path)
    (tmp_path / ".coveragerc").write_text("[paths]\nsrc =\n    pkg/\n    /elsewhere/pkg/\n")
    res = subprocess.run([sys.executable, coverage_reader.__file__, str(data), str(tmp_path / "o.json"), "2"],
                         cwd=tmp_path, env=_env(), capture_output=True, text=True)
    assert res.returncode == 3 and not (tmp_path / "o.json").exists()


def _collect(tmp_path, monkeypatch, reader=None):
    """`collect` on PROJECT, the coverage commands it ran, with `reader` in place of Auryn's."""
    if reader is not None:
        monkeypatch.setattr(test_collect, "coverage_reader", types.SimpleNamespace(__file__=str(reader)))
    ran = []
    real = test_collect._sh

    def sh(cmd, *a, **kw):
        ran.append(cmd)
        return real(cmd, *a, **kw)

    monkeypatch.setattr(test_collect, "_sh", sh)
    out = test_collect.collect(str(tmp_path), jobs=2)
    assert out.errors == []
    reports = [c for c in ran if isinstance(c, list) and ("json" in c or any(str(x).endswith("auryn_covread.py") for x in c))]
    return out, reports


@pytest.mark.parametrize("broken", [
    "import sys\nsys.exit(3)\n",                   # this coverage.py can't be read the reader's way
    "def f(:\n",                                    # a Python the reader's syntax is too new for
], ids=["old-coverage", "old-python"])
def test_collect_falls_back_to_coverage_json_and_records_the_same(tmp_path, monkeypatch, broken):
    """The reader and `coverage json` give `collect` the same coverage: per test (import-time code of
    a test module in its tests, parameter cases apart), and what every test depends on."""
    _write(tmp_path, PROJECT)
    new, reports = _collect(tmp_path, monkeypatch)
    assert reports and not any("json" in c for c in reports)  # the reader read both, no fallback
    bad = tmp_path.parent / f"{tmp_path.name}-reader.py"
    bad.write_text(broken)
    old, reports = _collect(tmp_path, monkeypatch, reader=bad)
    assert sum("json" in c for c in reports) == 2  # the test run's and the imports'
    assert new.coverage == old.coverage and new.everywhere == old.everywhere
    assert new.listed == old.listed and new.failed == old.failed
    a = new.coverage["tests/test_a.py::test_a"]
    assert 2 in a["pkg/lib.py"] and 2 not in new.coverage["tests/test_b.py::TestB::test_b"].get("pkg/lib.py", set())
    assert 2 in new.everywhere["pkg/reg.py"]
    assert "tests/test_a.py::test_cases[a|b]" in new.coverage


def test_grouped_and_json_reports_read_alike_with_import_contexts(tmp_path):
    """The import-context rules (a test module's import-time lines are its tests'; a repository
    module first imported then is every test's) on both report shapes."""
    lib, reg = str(tmp_path / "pkg/lib.py"), str(tmp_path / "pkg/reg.py")
    js = {"files": {
        lib: {"contexts": {"1": [""], "2": ["", "t/test_a.py::test_x|run"], "5": ["t/test_b.py::test_y[1|2]|call"]}},
        reg: {"contexts": {"1": [""], "5": [""]}}}}
    imp = {"files": {
        lib: {"contexts": {"1": ["t/test_a.py|import", "t/test_b.py|import"], "2": ["t/test_a.py|import"]}},
        reg: {"contexts": {"1": ["t/test_a.py|import"], "5": ["t/test_a.py|import"]}}}}

    def grouped(report):
        names: dict[str, int] = {}
        files = []
        for f, fd in report["files"].items():
            by: dict[tuple, list[int]] = {}
            for ln, ctxs in fd["contexts"].items():
                by.setdefault(tuple(sorted(names.setdefault(c, len(names)) for c in ctxs)), []).append(int(ln))
            files.append([f, [[lines, list(cs)] for cs, lines in by.items()]])
        return {"auryn_contexts": 1, "contexts": list(names), "files": files}

    paths = {}
    for name, rep in (("j", js), ("ji", imp), ("g", grouped(js)), ("gi", grouped(imp))):
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps(rep))
    first = {"t/test_a.py": {"pkg/reg.py"}}
    for every in (None, {}):
        res = []
        for r, i in (("j", "ji"), ("g", "gi"), ("j", "gi"), ("g", "ji")):
            e = None if every is None else {}
            res.append((test_impact.read_pytest_json(str(paths[r]), str(tmp_path), str(paths[i]), first, e), e))
        assert all(x == res[0] for x in res)
    cov, every = res[0]
    assert cov["t/test_a.py::test_x"]["pkg/lib.py"] == {1, 2}
    assert cov["t/test_b.py::test_y[1|2]"]["pkg/lib.py"] == {1, 5}
    assert every == {"pkg/lib.py": set(), "pkg/reg.py": {1, 5}}
