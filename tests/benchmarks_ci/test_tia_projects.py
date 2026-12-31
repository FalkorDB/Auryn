"""The replay of real projects (benchmarks/tia_projects): which commits count, its numbers, its faults."""
from __future__ import annotations

import shutil
import ast
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmarks" / "tia_projects"))
import faults
import gate
import replay
import tia


@pytest.mark.parametrize("files, counts", [
    (["src/a.py"], True), (["src/a.py", "docs/x.rst"], True), (["README.md"], False),
    (["src/a.py", "pyproject.toml"], False), (["a.go", "go.mod"], False), (["A.java", ".github/workflows/ci.yml"], False),
    (["src/a.py", "uv.lock"], False)])
def test_a_change_is_code_and_no_build_file(files, counts):
    assert replay.is_change(files) is counts


def test_the_numbers_count_tests_and_misses():
    out = replay.summarize([{"test_share": 0.1}, {"test_share": 1.0}, {"test_share": 0.1}],
                           [{"failing": ["a", "b"], "missed": ["b"]}, {"failing": [], "missed": []}, {"not_scored": "x"}])
    assert out == {"changes": 3, "tests_saved": 0.6, "median_tests_saved": 0.9, "every_test": 1, "faults": 1,
                   "failing": 2, "missed": 1}


def test_a_python_fault_fails_the_function_and_nothing_as_it_loads():
    src = 'def f():\n    """Doc."""\n    return 1\n\n\ndef stub(): ...\n\n\nclass A:\n    def g(self):\n        @f\n        def h(): return 2\n        return h\n'
    got = faults.places("a.py", src)
    assert [at for at, _ in got] == [3, 11]
    for at, stmt in got:
        ast.parse(faults.insert(src, at, stmt))
    ns: dict = {}
    exec(faults.insert(src, *got[0]), ns)
    with pytest.raises(RuntimeError, match="fault"):
        ns["f"]()


def test_go_and_java_faults_go_inside_methods_only():
    go = "func init() {\n}\n\nfunc (l *L) With(a int) *L {\n\treturn l\n}\n"
    assert [at for at, _ in faults.places("a.go", go)] == [5]
    java = "class A {\n    A() {\n    }\n    public A(int a) {\n        super(a);\n    }\n    public int n(String s) throws X {\n        if (s == null) {\n        }\n    }\n}\n"
    assert [at for at, _ in faults.places("A.java", java)] == [8]


def test_the_same_faults_every_time_and_none_in_tests():
    files = {"src/a.py": "def f():\n    return 1\n\n\ndef g():\n    return 1\n", "tests/test_a.py": "def test_f():\n    pass\n"}
    assert faults.pick(files, 5, "p") == faults.pick(files, 5, "p")
    assert {p for p, *_ in faults.pick(files, 5, "p")} == {"src/a.py"} and len(faults.pick(files, 5, "p")) == 2


def test_a_failing_cases_whole_id_is_read():
    out = ("FAILED tests/a.py::test_d[Sun, 06 Nov 1994 - x] - ValueError: bad [1] - no\nERROR tests/a.py::A::test_b - boom\n"
           "FAILED tests/a.py::test_c[a[0]-b]\nFAILED tests/a.py::test_e[1] - assert [1] == [2]\n")
    assert tia._pytest_failures(out) == ["tests/a.py::A::test_b", "tests/a.py::test_c[a[0]-b]",
                                         "tests/a.py::test_d[Sun, 06 Nov 1994 - x]", "tests/a.py::test_e[1]"]


def test_a_case_named_like_the_line_itself_is_told_by_the_projects_list():
    out = "FAILED tests/a.py::test_x[a[0] - b] - boom - x\n"
    assert tia._pytest_failures(out, ["tests/a.py::test_x[a[0] - b]", "tests/a.py::test_x"]) == ["tests/a.py::test_x[a[0] - b]"]


def test_a_selection_is_counted_by_the_cases_it_runs():
    ids = [f"t.py::test_many[{i}]" for i in range(5)] + ["t.py::test_one", "u.py::test_other"]
    assert tia._kept({"t.py::test_many"}, set(), ids) == ids[:5]
    # by case: the listed one, and those no recording measured
    assert tia._kept({"t.py::test_many[1]"}, {f"t.py::test_many[{i}]" for i in range(4)}, ids) == [ids[1], ids[4]]


@pytest.mark.skipif(not shutil.which("go"), reason="needs Go")
def test_the_go_tests_after_a_panic_are_found_failing_too(tmp_path):
    (tmp_path / "go.mod").write_text("module m\n\ngo 1.20\n")
    (tmp_path / "p").mkdir()
    (tmp_path / "p/a_test.go").write_text("""package p
import "testing"
func TestA(t *testing.T) { panic("x") }
func TestB(t *testing.T) {}
func TestC(t *testing.T) { panic("x") }
""")
    assert tia._failing(tmp_path) == ["p::TestA", "p::TestC"]


@pytest.mark.skipif(not shutil.which("go"), reason="needs Go")
def test_a_go_package_that_fails_without_naming_a_test_is_looked_into(tmp_path):
    """A panic in a goroutine is no test's: go reports the package alone, beside another's failing test."""
    (tmp_path / "go.mod").write_text("module m\n\ngo 1.20\n")
    for pkg, body in (("p", 'func TestA(t *testing.T) { go func() { panic("x") }(); time.Sleep(5 * time.Second) }\nfunc TestB(t *testing.T) {}'),
                      ("q", 'func TestQ(t *testing.T) { time.Sleep(0); t.Fail() }')):
        (tmp_path / pkg).mkdir()
        (tmp_path / pkg / "a_test.go").write_text(f'package {pkg}\nimport (\n"testing"\n"time"\n)\n{body}\n')
    assert tia._failing(tmp_path) == ["p::TestA", "q::TestQ"]


def test_a_java_test_is_named_by_the_folder_its_file_is_in(tmp_path):
    for folder, cls in (("java", "ATest"), ("java11", "BTest")):
        f = tmp_path / "src" / "test" / folder / "org" / f"{cls}.java"
        f.parent.mkdir(parents=True)
        f.write_text("")
    (tmp_path / "TEST-x.xml").write_text("<testsuite>" + "".join(
        f'<testcase classname="org.{c}" name="t"><failure/></testcase>' for c in ("ATest", "BTest")) + "</testsuite>")
    assert tia._junit_failures(tmp_path, tmp_path) == ["src/test/java/org/ATest.java::ATest::t",
                                                       "src/test/java11/org/BTest.java::BTest::t"]


@pytest.mark.skipif(sys.platform == "win32", reason="the gate runs on Linux: a process group is stopped")
def test_a_hanging_suite_is_stopped_with_what_it_started(tmp_path):
    code = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="hang"):
        tia._suite([sys.executable, "-c", code], tmp_path, dict(os.environ), 1)
    assert time.monotonic() - began < 30   # the child holding the pipe is gone too


GOOD = {"project": "p", "base": "b", "changes": 9, "tests_saved": 0.7, "missed": 0, "failing": 5}
BEFORE = {"1.9.0": {"p": {"base": "b", "changes": 9, "tests_saved": 0.9}},
          "1.10.0": {"p": {"base": "b", "changes": 9, "tests_saved": 0.7}}}


@pytest.mark.parametrize("change, spec, stops", [
    ({}, {}, []),                                                       # held to 1.10.0, the newest, not to 1.9.0
    ({"tests_saved": 0.695}, {}, []),
    ({"tests_saved": 0.6}, {}, ["saves less than 1.10.0 did"]),
    ({"missed": 1}, {}, ["1 failing tests were not selected"]),
    ({"tests_saved": 1.0, "missed": 5}, {}, ["5 failing tests were not selected"]),   # selecting nothing
    ({"failing": 0}, {}, ["nothing was measured"]),
    ({"changes": 8}, {}, ["measured over other changes than 1.10.0: measure that release again"]),
    ({"tests_saved": 0.4}, {}, ["saves less than 1.10.0 did", "under 50%"]),
    ({"tests_saved": 0.4}, {"under_floor": "why"}, ["saves less than 1.10.0 did"]),   # known, but no worse
])
def test_what_stops_a_release(change, spec, stops):
    assert gate.judge({"p": spec}, {"p": {**GOOD, **change}}, BEFORE)[0]["stops"] == stops


def test_a_project_without_a_result_stops_a_release_and_a_new_one_has_no_past():
    assert gate.judge({"p": {}}, {}, BEFORE)[0]["stops"] == ["no result: the replay failed"]
    assert gate.judge({"q": {}}, {"q": GOOD}, BEFORE)[0]["stops"] == []


def test_every_kept_list_is_of_the_projects_and_whole():
    root = Path(gate.__file__).parent
    projects = gate.json.loads((root / "projects.json").read_text())
    history = gate.json.loads((root / "history.json").read_text())
    for f in (root / "failing").glob("*.json"):
        kept = gate.json.loads(f.read_text())
        assert f.stem in projects and kept["faults"]
        assert not [t for x in kept["faults"] for t in x["failing"] if "[" in t and not t.endswith("]")]
        assert all(h.get(f.stem, kept)["base"] == kept["base"] for h in history.values())
