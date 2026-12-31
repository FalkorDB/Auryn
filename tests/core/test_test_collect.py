"""`auryn coverage collect` (core/test_collect.py): runner detection and real per-test collection
on tiny projects, one per runner kind (each skipped when its toolchain is missing)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time

from pathlib import Path

import pytest
from auryn.core import auryn_select, dotnet_tools, test_collect


def _write(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))


def test_detection_from_build_files(tmp_path):
    _write(tmp_path, {
        "pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-q'\n",
        "sub/pytest.ini": "[pytest]\n",                      # under the root config: same runner
        "go.mod": "module example.com/m\n", "exp/go.mod": "module example.com/m/exp\n",
        "Cargo.toml": "[workspace]\nmembers = ['a']\n", "a/Cargo.toml": "[package]\nname = 'a'\n",
        "node_modules/x/go.mod": "module x\n",               # dependencies are not the project's
    })
    got = [(r.name, r.kind, r.root) for r in test_collect.detect(str(tmp_path))]
    assert got == [("pytest", "pytest", ""), ("go", "go", ""), ("cargo", "cargo", ""), ("go:exp", "go", "exp")]


@pytest.mark.parametrize("files", [
    {"pyproject.toml": "[project]\nname = 'x'\n\n[tool.pytest]\ntestpaths = ['tests']\n"},   # pytest 9 (attrs)
    {"pytest.toml": "[pytest]\n"},
    {".pytest.toml": "[pytest]\n"},
])
def test_detection_of_pytest_9_toml_configs(tmp_path, files):
    _write(tmp_path, files)
    assert [(r.kind, r.root) for r in test_collect.detect(str(tmp_path))] == [("pytest", "")]


def test_a_pyproject_without_pytest_settings_is_no_runner(tmp_path):
    _write(tmp_path, {"pyproject.toml": "[tool.pytest-foo]\nx = 1\n[tool.pytestx]\n"})
    assert test_collect.detect(str(tmp_path)) == []


def test_the_config_file_replaces_detection(tmp_path):
    _write(tmp_path, {"go.mod": "module m\n", ".auryn/tests.toml": """\
        [[runner]]
        name = "flow"
        root = "tests/flow"
        list = "printf 'a\\\\nb\\\\n'"
        run = "true"
        jobs = 2
    """})
    (r,) = test_collect.runners(str(tmp_path))
    assert (r.name, r.kind, r.root, r.jobs) == ("flow", "command", "tests/flow", 2)
    _write(tmp_path, {".auryn/tests.toml": "[[runner]]\nkind = 'command'\n"})
    with pytest.raises(ValueError):
        test_collect.runners(str(tmp_path))


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
def test_a_command_runner_runs_each_test_and_reads_its_coverage(tmp_path):
    _write(tmp_path, {
        "lib.py": "a = 1\nb = 2\n",
        "run_one.sh": """\
            #!/bin/sh
            # writes LCOV saying test $1 ran line 1 (t1) or 2 (t2); t2 fails
            n=$(echo "$1" | tr -dc 0-9)
            printf 'SF:lib.py\\nDA:%s,1\\nend_of_record\\n' "$n" > "$2"
            [ "$n" = 1 ]
        """,
        ".auryn/tests.toml": """\
            [[runner]]
            name = "custom"
            list = "printf 't1\\\\nt2\\\\n'"
            run = "sh run_one.sh {id} {coverage_out}"
        """,
    })
    res = test_collect.collect(str(tmp_path))
    assert (res.listed, res.failed, res.errors) == (["t1", "t2"], ["t2"], [])
    assert res.coverage == {"t1": {"lib.py": {1}}, "t2": {"lib.py": {2}}}
    # each passing test's own run is timed; a failed one's time is not its own
    assert list(res.durations) == ["t1"] and res.durations["t1"] > 0


def test_pytest_one_run_with_every_test_apart(tmp_path):
    pytest.importorskip("pytest_cov")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n\n\ndef two():\n    return 2\n",
        "tests/test_lib.py": """\
            from pkg.lib import one, two


            def test_one():
                assert one() == 1


            class TestTwo:
                def test_two(self):
                    assert two() == 3
        """,
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert sorted(out.listed) == ["tests/test_lib.py::TestTwo::test_two", "tests/test_lib.py::test_one"]
    assert out.coverage["tests/test_lib.py::test_one"]["pkg/lib.py"] >= {2}
    assert 6 in out.coverage["tests/test_lib.py::TestTwo::test_two"]["pkg/lib.py"]
    assert 2 not in out.coverage["tests/test_lib.py::TestTwo::test_two"]["pkg/lib.py"]
    assert out.failed == ["tests/test_lib.py::TestTwo::test_two"]
    # the junit report's time of each passing test
    assert list(out.durations) == ["tests/test_lib.py::test_one"] and out.durations["tests/test_lib.py::test_one"] >= 0


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_a_skipped_test_has_no_time(tmp_path):
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib.go": "package m\n\nfunc One() int {\n\treturn 1\n}\n",
        "lib_test.go": 'package m\n\nimport "testing"\n\nfunc TestOne(t *testing.T) {\n\tOne()\n}\n\n'
                       'func TestSkip(t *testing.T) {\n\tOne()\n\tt.Skip("not here")\n}\n',
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == [] and sorted(res.coverage) == [".::TestOne", ".::TestSkip"]
    assert list(res.durations) == [".::TestOne"]


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_a_skipped_test_is_unmeasured(tmp_path):
    """A test that skips here (a flag, a platform) never ran what it tests: it runs on every change."""
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib.go": "package m\n\nfunc One() int {\n\treturn 1\n}\n",
        "lib_test.go": 'package m\n\nimport "testing"\n\nfunc TestOne(t *testing.T) {\n\tOne()\n}\n\n'
                       'func TestSkip(t *testing.T) {\n\tt.Skip("needs a flag")\n}\n\n'
                       'func TestSuite(t *testing.T) {\n\tt.Run("a", func(t *testing.T) { t.Skip() })\n}\n\n'
                       'func TestMixed(t *testing.T) {\n\tt.Run("a", func(t *testing.T) { t.Skip() })\n'
                       '\tt.Run("b", func(t *testing.T) { One() })\n}\n\n'
                       'func TestNestedSkip(t *testing.T) {\n\tt.Run("g", func(t *testing.T) {\n'
                       '\t\tt.Run("a", func(t *testing.T) { t.Skip() })\n\t})\n}\n',
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == [] and sorted(res.unmeasured) == [".::TestNestedSkip", ".::TestSkip", ".::TestSuite"]
    assert sorted(res.measured) == [".::TestMixed", ".::TestOne"]


_REEXEC_TEST = """package m

import (
	"bufio"
	"os"
	"os/exec"
	"testing"
)

func TestMain(m *testing.M) {
	if os.Getenv("AS_TOOL") == "nest" {  // starts itself once more and kills that one
		killOne()
		os.Exit(0)
	}
	if os.Getenv("AS_TOOL") != "" {
		Two()
		if os.Getenv("AS_TOOL") == "hang" {
			os.Stdout.WriteString("ready\\n")
			select {}
		}
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// the test binary started again as the program under test, which exits
func TestTool(t *testing.T) {
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), "AS_TOOL=1")
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
}

func killOne() {
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), "AS_TOOL=hang")
	out, _ := cmd.StdoutPipe()
	if err := cmd.Start(); err != nil {
		panic(err)
	}
	bufio.NewReader(out).ReadString('\\n')  // it ran Two()
	cmd.Process.Kill()
	cmd.Wait()
}

// ... which the test kills: what it ran is lost
func TestKilled(t *testing.T) { killOne() }

// a child that exits, having killed a child of its own: what the grandchild ran is lost
func TestNested(t *testing.T) {
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), "AS_TOOL=nest")
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
}

func TestPlain(t *testing.T) { One() }
"""


@pytest.mark.skipif(not shutil.which("go") or not shutil.which("bash") or os.name == "nt",
                    reason="needs go and bash (without bash, every relaunched child leaves its test unrecorded)")
def test_go_a_test_binary_started_again_by_its_test_is_measured(tmp_path):
    """A test that starts its own test binary again as the program under test (a TestMain that runs
    main()): what the child ran is the test's; a child the test killed wrote nothing, so the test
    runs on every change."""
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib.go": "package m\n\nfunc One() int {\n\treturn 1\n}\n\nfunc Two() int {\n\treturn 2\n}\n",
        "lib_test.go": _REEXEC_TEST,
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == [] and res.failed == []
    assert 8 in res.coverage[".::TestTool"]["lib.go"]       # Two()'s body, run by the child
    assert 8 not in res.coverage[".::TestPlain"].get("lib.go", set())
    assert sorted(res.unrecorded) == [".::TestKilled", ".::TestNested"]


_GO_TOOL_TEST = """package m

import (
	"os"
	"os/exec"
	"testing"
)

func run(t *testing.T, name string, args ...string) {
	if out, err := exec.Command(name, args...).CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
}

func TestRuns(t *testing.T)   { run(t, "go", "run", "./tool") }
func TestBuilds(t *testing.T) { run(t, "go", "-C", "tool", "build", "-o", os.DevNull, ".") }
func TestScript(t *testing.T) { run(t, "sh", "-c", "cd tool && go vet .") }
func TestNoEnv(t *testing.T) {
	cmd := exec.Command("go", "test", "./tool")
	cmd.Env = []string{"HOME=" + t.TempDir(), "PATH=" + os.Getenv("PATH")}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatal(err, string(out))
	}
}

func TestAsks(t *testing.T) {
	run(t, "go", "version")
	run(t, "go", "env", "GOROOT")
	run(t, "go", "list", "./...")
	run(t, "go", "-C", "tool", "list", ".")
	run(t, "go", "mod", "verify")
}

func TestPlain(t *testing.T) { One() }
"""


@pytest.mark.skipif(not shutil.which("go") or os.name == "nt", reason="needs go and a POSIX shell")
def test_go_a_test_that_has_the_go_tool_build_or_run_code_is_unrecorded(tmp_path):
    """What that code ran of the repository is in no profile: the test runs on every change. Asking
    go a question builds nothing."""
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib.go": "package m\n\nfunc One() int {\n\treturn 1\n}\n",
        "tool/main.go": "package main\n\nfunc main() {}\n",
        "lib_test.go": _GO_TOOL_TEST,
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == [] and res.failed == []
    assert sorted(res.unrecorded) == [".::TestBuilds", ".::TestNoEnv", ".::TestRuns", ".::TestScript"]
    assert res.coverage[".::TestPlain"]["lib.go"]


@pytest.mark.skipif(os.name == "nt", reason="the shim is a shell script")
def test_go_the_go_a_test_starts_is_the_one_its_path_names_where_it_runs(monkeypatch, tmp_path):
    """A relative folder on PATH: the package's, or that of a folder a script changes to, not Auryn's."""
    import subprocess

    for d in ("auryn", "pkg", "pkg/sub"):
        go = tmp_path / d / "bin" / "go"
        _write(tmp_path, {f"{d}/bin/go": f"#!/bin/sh\necho {d} $PATH \"$@\"\n"})
        go.chmod(0o755)
    monkeypatch.chdir(tmp_path / "auryn")
    env = {"PATH": "bin:/usr/bin:/bin"}
    test_collect._go_tool_shim(str(tmp_path / "tally"), str(tmp_path / "shim"), env, str(tmp_path / "pkg"))
    for d in ("pkg", "pkg/sub"):
        out = subprocess.run(["sh", "-c", "go build 'a b'"], cwd=tmp_path / d, env=env, capture_output=True, text=True, check=True)
        assert out.stdout == f"{d} {env['PATH']} build a b\n"  # with the PATH it was started with
    assert test_collect._go_started(str(tmp_path / "tally")) == {"?"}


@pytest.mark.skipif(os.name == "nt", reason="the shim is a shell script")
def test_go_an_empty_path_entry_does_not_send_the_shim_back_to_itself(tmp_path):
    """The current folder: the shell answers `go`, with no folder."""
    import subprocess

    _write(tmp_path, {"go": "#!/bin/sh\necho here\n"})
    (tmp_path / "go").chmod(0o755)
    env = {"PATH": ":/usr/bin:/bin"}
    test_collect._go_tool_shim(str(tmp_path / "tally"), str(tmp_path / "shim"), env, str(tmp_path))
    out = subprocess.run(["sh", "-c", "go build"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert out.stdout == "here\n"


@pytest.mark.skipif(os.name == "nt", reason="fakes the test binary with a shell script")
def test_cargo_times_passing_tests_only_and_every_binary_an_id_runs_in(monkeypatch, tmp_path):
    """An `#[ignore]` test exits 0 having run nothing: no time. A test module built into a library
    and a binary is one id run twice: both runs make its time."""
    import json as _json
    import subprocess

    from auryn.core import test_collect as tc

    msgs = []
    for n in ("lib-0123abcd", "bin-4567ef01"):
        exe = tmp_path / n
        exe.write_text('#!/bin/sh\nif [ "$1" = --list ]; then printf "t: test\\nu: test\\n"; exit 0; fi\n'
                       'touch "$(dirname "$LLVM_PROFILE_FILE")/x.profraw"\n'
                       'if [ "$2" = u ]; then echo "test result: ok. 0 passed; 0 failed; 1 ignored"\n'
                       'else echo "test result: ok. 1 passed; 0 failed; 0 ignored"; fi\n')
        exe.chmod(0o755)
        msgs.append({"reason": "compiler-artifact", "executable": str(exe), "profile": {"test": True},
                     "target": {"src_path": str(tmp_path / "src" / "lib.rs")}, "manifest_path": str(tmp_path / "Cargo.toml")})
    real = tc._sh

    def fake(cmd, cwd, env, timeout=None):
        if cmd[:2] == ["cargo", "test"]:
            return subprocess.CompletedProcess(cmd, 0, "".join(_json.dumps(m) + "\n" for m in msgs), "")
        return real(cmd, cwd, env, timeout)

    # each binary's run covers its own line of src/lib.rs: the library line 1, the binary line 2
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("a\nb\nc\n")
    cov = tmp_path / "fake-llvm-cov"
    cov.write_text('#!/bin/sh\nfor a; do exe=$a; done\n'
                   'case "$exe" in *lib-*) n=1 ;; *) n=2 ;; esac\n'
                   f'printf "SF:{tmp_path}/src/lib.rs\\nDA:$n,1\\nend_of_record\\n"\n')
    cov.chmod(0o755)
    monkeypatch.setattr(tc, "_sh", fake)
    monkeypatch.setattr(tc, "_llvm_tool", lambda name, *a: str(cov) if name == "llvm-cov" else "true")
    out = tc.Collected()
    tc._cargo(str(tmp_path), tc.Runner(name="cargo", kind="cargo", root="", jobs=1), out, False, lambda *_: None)
    assert [rid.rsplit("::", 1)[1] for rid in out.durations] == ["t"]
    t = next(iter(out.durations))
    assert out.coverage[t] == {"src/lib.rs": {1, 2}}  # both binaries' lines, not the last run's


@pytest.mark.skipif(os.name == "nt", reason="fakes the test binary with a shell script")
@pytest.mark.parametrize("profile, untested", [(True, {"src/cold.rs"}), (False, set())])
def test_cargo_a_failed_test_with_a_profile_keeps_the_untested_files(monkeypatch, tmp_path, profile, untested):
    """u fails: it runs on every change (#1398), so its report counts. With no profile, what it
    measured is unknown: no file is untested."""
    import json as _json
    import subprocess

    from auryn.core import test_collect as tc

    exe = tmp_path / "lib-0123abcd"
    exe.write_text('#!/bin/sh\nif [ "$1" = --list ]; then printf "t: test\\nu: test\\n"; exit 0; fi\n'
                   + ('touch "$(dirname "$LLVM_PROFILE_FILE")/x.profraw"\n' if profile else
                      'if [ "$2" = t ]; then touch "$(dirname "$LLVM_PROFILE_FILE")/x.profraw"; fi\n')
                   + 'if [ "$2" = u ]; then echo "test result: FAILED. 0 passed; 1 failed"; exit 101; fi\n'
                   'echo "test result: ok. 1 passed; 0 failed; 0 ignored"\n')
    exe.chmod(0o755)
    msg = {"reason": "compiler-artifact", "executable": str(exe), "profile": {"test": True},
           "target": {"src_path": str(tmp_path / "src" / "lib.rs")}, "manifest_path": str(tmp_path / "Cargo.toml")}
    real = tc._sh

    def fake(cmd, cwd, env, timeout=None):
        if cmd[:2] == ["cargo", "test"]:
            return subprocess.CompletedProcess(cmd, 0, _json.dumps(msg) + "\n", "")
        return real(cmd, cwd, env, timeout)

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("a\nb\n")
    (tmp_path / "src" / "cold.rs").write_text("a\n")
    cov = tmp_path / "fake-llvm-cov"
    cov.write_text(f'#!/bin/sh\nprintf "SF:{tmp_path}/src/lib.rs\\nDA:1,1\\nend_of_record\\n'
                   f'SF:{tmp_path}/src/cold.rs\\nDA:1,0\\nend_of_record\\n"\n')
    cov.chmod(0o755)
    monkeypatch.setattr(tc, "_sh", fake)
    monkeypatch.setattr(tc, "_llvm_tool", lambda name, *a: str(cov) if name == "llvm-cov" else "true")
    out = tc.Collected()
    tc._cargo(str(tmp_path), tc.Runner(name="cargo", kind="cargo", root="", jobs=1), out, False, lambda *_: None)
    assert [r.rsplit("::", 1)[1] for r in out.failed] == ["u"] and out.untested_files == {"cargo": untested}


def test_go_pass_lines_are_read_without_rescanning_blank_output():
    assert test_collect._go_passed("TestOne", "=== RUN   TestOne\n    --- PASS: TestOne (0.00s)\nPASS\n")
    assert not test_collect._go_passed("TestOne", "--- SKIP: TestOne (0.00s)\n")
    start = time.monotonic()
    assert not test_collect._go_passed("TestOne", "\n" * 60000 + "--- SKIP: TestOne (0.00s)\n")
    assert time.monotonic() - start < 1.0  # crossing lines, `\s*` took ~6 s here


@pytest.mark.skipif(sys.platform == "win32", reason="test-impact collection is POSIX-only")
def test_vitest_times_a_file_only_when_a_test_of_it_passed(tmp_path):
    fake = _FAKE_VITEST.replace(
        '"status": "passed"}]}',
        '"status": "passed", "startTime": 1000, "endTime": 1500, '
        '"assertionResults": [{"status": os.environ.get("CASE", "passed")}]}]}').replace("sys.exit(1)", "sys.exit(0)")
    assert fake != _FAKE_VITEST
    _write(tmp_path, {"package.json": '{"devDependencies": {"vitest": "*"}}', "fakevitest.py": fake, "a.test.ts": ""})
    runner = test_collect.Runner(name="vitest", kind="vitest", root="", command=f"{sys.executable} {tmp_path / 'fakevitest.py'}")
    out = test_collect.Collected()
    test_collect._vitest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.durations == {"a.test.ts": 0.5}
    runner.env = {"CASE": "skipped"}  # every test of the file skipped: it ran none
    out = test_collect.Collected()
    test_collect._vitest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == [] and out.durations == {}


def test_family_times_need_every_listed_case():
    listed = ["t.py::a[1]", "t.py::a[2]", "t.py::b"]
    assert test_collect._family_times(listed, {"t.py::a[1]": 1.0, "t.py::a[2]": 0.5, "t.py::b": 2.0}) == \
        {"t.py::a": 1.5, "t.py::b": 2.0}
    # a case missing (failed, skipped, a part run): no time for the family, never a part of it
    assert test_collect._family_times(listed, {"t.py::a[1]": 4.0}) == {}
    # case ids that changed since the listing (an object's repr) still count, by number
    assert test_collect._family_times(listed, {"t.py::a[x1]": 1.0, "t.py::a[x2]": 1.0}) == {"t.py::a": 2.0}
    # one id run twice (two binaries): both runs, as pairs
    assert test_collect._family_times(["x", "x"], [("x", 1.0), ("x", 2.0)]) == {"x": 3.0}


def test_pytest_credits_a_shared_line_to_every_test_that_runs_it(tmp_path, monkeypatch):
    """coverage.py's sys.monitoring core (Python 3.14's default, or a project's COVERAGE_CORE)
    records a line once: only the first test running it would be credited."""
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("COVERAGE_CORE", "sysmon")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n",
        "tests/test_lib.py": """\
            from pkg.lib import one


            def test_a():
                assert one() == 1


            def test_b():
                assert one() == 1


            def test_c():
                assert one() == 1
        """,
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    for name in ("test_a", "test_b", "test_c"):
        assert 2 in out.coverage[f"tests/test_lib.py::{name}"]["pkg/lib.py"], name
    # coverage.py without its C extension: the Python tracer, which credits every test too
    _write(tmp_path, {"shadow/coverage/tracer.py": "raise ImportError('no C tracer')\n"})
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "shadow"))
    import coverage
    (tmp_path / "shadow" / "coverage" / "__init__.py").write_text(
        f"__path__ = [{os.path.dirname(coverage.__file__)!r}, {str(tmp_path / 'shadow' / 'coverage')!r}][::-1]\n"
        f"exec(open({coverage.__file__!r}).read())\n")
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    for name in ("test_a", "test_b", "test_c"):
        assert 2 in out.coverage[f"tests/test_lib.py::{name}"]["pkg/lib.py"], name


def test_pytest_times_skip_skipped_cases_and_follow_the_ids_the_run_recorded(tmp_path, monkeypatch):
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n",
        "tests/test_lib.py": """\
            import os

            import pytest

            from pkg.lib import one


            @pytest.mark.parametrize("x", [1, 2], ids=lambda x: f"{x}-{os.getpid()}")
            def test_cases(x):
                assert one() == 1


            def test_skips():
                one()
                pytest.skip("not here")


            def test_passes():
                assert one() == 1
        """,
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert sorted(out.durations) == ["tests/test_lib.py::test_cases", "tests/test_lib.py::test_passes"]


def test_pytest_code_without_a_source_file_is_skipped_not_fatal(tmp_path):
    # attrs' tests exec generated code under a made-up file name inside the repository
    pytest.importorskip("pytest_cov")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n",
        "tests/test_lib.py": """\
            import os

            from pkg.lib import one


            def test_generated():
                fake = os.path.join(os.path.dirname(__file__), "..", "__init__")
                exec(compile("x = 1\\ny = 2\\n", os.path.abspath(fake), "exec"), {})
                assert one() == 1
        """,
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.coverage["tests/test_lib.py::test_generated"]["pkg/lib.py"] >= {2}


def test_pytest_subset_runs_only_the_tests_asked_for(tmp_path):
    """A push re-records only the tests it changed: the rest are listed (so marks stay right) but
    not run. Ids come in through a file and a plugin, never the command line; a parametrized test
    matches its bare id."""
    pytest.importorskip("pytest_cov")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n\n\ndef two():\n    return 2\n",
        "tests/test_lib.py": """\
            import pytest
            from pkg.lib import one, two


            def test_one():
                assert one() == 1


            @pytest.mark.parametrize("x", [1, 2])
            def test_two(x):
                assert two() == 2
        """,
    })
    os.environ.pop("AURYN_TESTS_FILE", None)
    sel = {"tests/test_lib.py::test_two", "tests/test_lib.py::gone"}
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable,
                                 want=test_collect._wanted(sel), subset=True)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert len(out.listed) == 3                                   # all listed
    assert sorted(out.coverage) == ["tests/test_lib.py::test_two[1]", "tests/test_lib.py::test_two[2]"]
    assert out.failed == []


def test_keep_plugin_keeps_only_the_tests_asked_for_in_a_bracketed_directory(tmp_path):
    test = """\
        import pytest


        @pytest.mark.parametrize("x", ["1", "a::b"])
        def test_one(x):
            pass


        @pytest.mark.parametrize("x", ["1", "a::b"])
        def test_other(x):
            pass
    """
    _write(tmp_path, {
        "pytest.ini": "[pytest]\naddopts = --import-mode=importlib\n",
        "auryn_select.py": Path(auryn_select.__file__).read_text(), "keep.txt": "tests/[one]/test_x.py::test_one[1]\n",
        "tests/[one]/test_x.py": test, "tests/[two]/test_x.py": test,
    })
    def collected(**env):
        base = {k: v for k, v in os.environ.items() if k not in (auryn_select.WHOLE_ENV, auryn_select.CASES_ENV)}
        res = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "auryn_select"], cwd=tmp_path,
                             env={**base, "PYTHONPATH": str(tmp_path), "AURYN_TESTS_FILE": str(tmp_path / "keep.txt"),
                                  **env}, capture_output=True, text=True)
        return [line for line in res.stdout.splitlines() if "::" in line] or res.stdout + res.stderr
    # as `coverage collect --tests` runs it: a listed case keeps every case of its test
    assert collected(**{auryn_select.WHOLE_ENV: "1"}) == ["tests/[one]/test_x.py::test_one[1]",
                                                          "tests/[one]/test_x.py::test_one[a::b]"]
    assert collected() == ["tests/[one]/test_x.py::test_one[1]"]  # as `tests-for` hands it on: that case


@pytest.mark.parametrize("asked, rid, runs", [
    ("tests/[one]/t.py::test_a", "tests/[one]/t.py::test_a[1]", True),
    ("tests/[one]/t.py::test_a[1]", "tests/[one]/t.py::test_a[2]", True),   # the test's other cases too
    ("tests/[one]/t.py::test_a[1]", "tests/[one]/t.py::test_b[1]", False),
    ("tests/[one]/t.py::test_a[1]", "tests/[two]/t.py::test_a[1]", False),
    ("t.py::test_ip", "t.py::test_ip[ff::aa:1::2]", True),                  # a parameter holding `::`
    ("t.py::T::test_a", "t.py::T::test_a[x[0]]", True),
    ("adds", "adds[1]", True),                                              # an id with no file
])
def test_wanted_matches_a_parameter_case_to_its_test(asked, rid, runs):
    assert test_collect._wanted({asked})(rid) is runs


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
def test_progress_lines_while_tests_run(tmp_path, monkeypatch):
    """A recording of the whole suite takes minutes: a line every AURYN_PROGRESS_EVERY seconds says
    how far it is (here every test; none after the last, whose result follows anyway)."""
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "run_one.sh": "#!/bin/sh\nprintf 'SF:lib.py\\nDA:1,1\\nend_of_record\\n' > \"$2\"\n",
        "lib.py": "a = 1\n",
        ".auryn/tests.toml": """\
            [[runner]]
            name = "custom"
            list = "printf 't1\\\\nt2\\\\nt3\\\\n'"
            run = "sh run_one.sh {id} {coverage_out}"
            jobs = 1
        """,
    })
    lines = []
    test_collect.collect(str(tmp_path), log=lines.append)
    progress = [ln for ln in lines if "coverage:" in ln]
    assert [ln.split(" tests")[0].strip() for ln in progress] == ["coverage: 1 of 3", "coverage: 2 of 3"]
    assert "so far, about" in progress[0]


def test_pytest_progress_reaches_our_stderr(tmp_path, monkeypatch, capfd):
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "tests/test_a.py": "def test_1():\n    pass\n\n\ndef test_2():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable)
    test_collect._pytest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)
    assert "coverage: 1 of 2 tests (50%)" in capfd.readouterr().err


def test_pytest_xdist_records_each_test_apart(tmp_path, monkeypatch, capfd):
    """With pytest-xdist, the tests run in parallel processes and each keeps its own coverage."""
    pytest.importorskip("pytest_cov")
    pytest.importorskip("xdist")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n\n\ndef two():\n    return 2\n",
        "tests/test_lib.py": "from pkg.lib import one, two\n\n\ndef test_one():\n    assert one() == 1\n\n\n"
                             "def test_two():\n    assert two() == 2\n\n\ndef test_three():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=2)
    out, lines = test_collect.Collected(), []
    test_collect._pytest(str(tmp_path), runner, out, False, lines.append)
    assert any("2 processes (pytest-xdist)" in ln for ln in lines)
    assert 2 in out.coverage["tests/test_lib.py::test_one"]["pkg/lib.py"]
    assert 6 not in out.coverage["tests/test_lib.py::test_one"]["pkg/lib.py"]
    assert 6 in out.coverage["tests/test_lib.py::test_two"]["pkg/lib.py"]
    assert "of 3 tests" in capfd.readouterr().err


# A fixture wider than a test sets up once, inside the first test needing it (#1207): its code is
# every user's -- a bug there fails them all -- and tests-for selects by what each test covers.
_SHARED_FIXTURES = {
    "pytest.ini": "[pytest]\n",
    "pkg/__init__.py": "",
    "pkg/lib.py": "".join(f"def {n}():\n    return {i}\n\n\n" for i, n in enumerate(
        ["make", "close", "inner", "klass", "xunit", "auto", "package", "plain", "unit", "broken", "dyn",
         "over", "sess", "ind", "early", "skips"], 1)),
    # make: L2, close: L6, inner: L10, klass: L14, xunit: L18, auto: L22, package: L26, plain: L30,
    # unit: L34, broken: L38, dyn: L42, over: L46, sess: L50, ind: L54, early: L58, skips: L62
    "tests/__init__.py": "",
    "tests/test_mod.py": """\
        import unittest
        import pytest
        from pkg import lib


        @pytest.fixture(scope="module")
        def mod():
            yield lib.make()
            lib.close()


        @pytest.fixture(scope="module")
        def inner():
            return lib.inner()


        @pytest.fixture(scope="module")
        def outer(inner):
            return inner


        def test_first(mod):
            pass


        def test_second(mod):
            pass


        @pytest.mark.parametrize("x", [1, 2])
        def test_param(mod, x):
            pass


        def test_outer_1(outer):
            pass


        def test_outer_2(outer):
            pass


        def test_plain():
            lib.plain()


        @pytest.mark.skip
        def test_skipped(mod):
            pass


        @pytest.fixture(scope="module")
        def broken():
            lib.broken()
            raise RuntimeError("setup fails")


        def test_broken_1(broken):
            pass


        def test_broken_2(broken):  # gets the error pytest cached: no setup of its own
            pass


        @pytest.fixture(scope="module")
        def dyn_inner():
            return lib.dyn()


        @pytest.fixture(scope="module")
        def dyn_outer(request):
            return request.getfixturevalue("dyn_inner")


        def test_dyn_1(dyn_outer):
            pass


        def test_dyn_2(dyn_outer):
            pass


        @pytest.fixture(scope="module")
        def early():
            return lib.early()


        @pytest.fixture(scope="module")
        def late(request):  # finds `early` set up already
            return request.getfixturevalue("early")


        def test_early(early):
            pass


        @pytest.fixture(scope="module")
        def skipping():
            lib.skips()
            pytest.skip("not here")


        def test_skipping_1(skipping):
            pass


        def test_skipping_2(skipping):  # the skip pytest cached
            pass


        def test_late_1(late):
            pass


        def test_late_2(late):
            pass


        @pytest.fixture
        def ind(request):
            lib.ind()
            return request.param


        @pytest.mark.parametrize("ind", [1], indirect=True, scope="module")
        class TestIndirect:
            def test_1(self, ind):
                pass

            def test_2(self, ind):
                pass


        class TestClassFixture:
            @pytest.fixture(scope="class")
            def klass(self):
                return lib.klass()

            def test_1(self, klass):
                pass

            def test_2(self, klass):
                pass


        class TestSetupClass:
            @classmethod
            def setup_class(cls):
                lib.xunit()

            def test_1(self):
                pass

            def test_2(self):
                pass


        class TestUnit(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                lib.unit()

            def test_1(self):
                pass

            def test_2(self):
                pass
    """,
    "tests/test_auto.py": """\
        import pytest
        from pkg import lib


        @pytest.fixture(scope="module", autouse=True)
        def auto():
            lib.auto()


        def test_1():
            pass


        def test_2():
            pass
    """,
    "tests/sub/__init__.py": "",
    "tests/sub/conftest.py": """\
        import pytest
        from pkg import lib


        @pytest.fixture(scope="package")
        def package():
            return lib.package()
    """,
    "tests/sub/test_pkg.py": "def test_1(package):\n    pass\n\n\ndef test_2(package):\n    pass\n",
    # overriding a fixture and asking for it by its own name: both are the tests'
    "tests/sub/test_over.py": """\
        import pytest
        from pkg import lib


        @pytest.fixture(scope="module")
        def package(package):
            lib.over()
            return package


        def test_1(package):
            pass


        def test_2(package):
            pass
    """,
    "tests/conftest.py": """\
        import pytest
        from pkg import lib


        @pytest.fixture(scope="session")
        def sess():
            return lib.sess()
    """,
    "tests/test_sess.py": "def test_1(sess):\n    pass\n\n\ndef test_2(sess):\n    pass\n",
    # overriding it without asking for it: the session's instance, still up, isn't this test's
    "tests/test_sess_override.py": "import pytest\n\n\n@pytest.fixture\ndef sess():\n    return 0\n\n\n"
                                   "def test_1(sess):\n    pass\n",
}


@pytest.fixture(scope="module")
def shared_fixture_run(tmp_path_factory):
    pytest.importorskip("pytest_cov")
    root = tmp_path_factory.mktemp("shared-fixtures")
    _write(root, _SHARED_FIXTURES)
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    return out


def _lib_lines(out, test):
    return out.coverage.get(test, {}).get("pkg/lib.py", set())


@pytest.mark.parametrize("tests, line", [
    (["tests/test_mod.py::test_first", "tests/test_mod.py::test_second"], 2),           # module fixture setup
    (["tests/test_mod.py::test_first", "tests/test_mod.py::test_second"], 6),           # ... and its teardown
    (["tests/test_mod.py::test_param[1]", "tests/test_mod.py::test_param[2]"], 2),      # parametrized users
    (["tests/test_mod.py::test_outer_1", "tests/test_mod.py::test_outer_2"], 10),       # through another fixture
    (["tests/test_mod.py::TestClassFixture::test_1", "tests/test_mod.py::TestClassFixture::test_2"], 14),
    (["tests/test_mod.py::TestSetupClass::test_1", "tests/test_mod.py::TestSetupClass::test_2"], 18),
    (["tests/test_mod.py::TestUnit::test_1", "tests/test_mod.py::TestUnit::test_2"], 34),  # unittest setUpClass
    (["tests/test_auto.py::test_1", "tests/test_auto.py::test_2"], 22),                 # autouse module fixture
    (["tests/sub/test_pkg.py::test_1", "tests/sub/test_pkg.py::test_2"], 26),           # conftest, package scope
    (["tests/test_mod.py::test_broken_1", "tests/test_mod.py::test_broken_2"], 38),     # its setup failing
    (["tests/test_mod.py::test_dyn_1", "tests/test_mod.py::test_dyn_2"], 42),           # asked for at run time
    (["tests/test_mod.py::test_late_1", "tests/test_mod.py::test_late_2"], 58),         # ... set up before
    (["tests/test_mod.py::test_skipping_1", "tests/test_mod.py::test_skipping_2"], 62), # its setup skipping
    (["tests/sub/test_over.py::test_1", "tests/sub/test_over.py::test_2"], 46),         # an overriding fixture
    (["tests/sub/test_over.py::test_1", "tests/sub/test_over.py::test_2"], 26),         # ... and the overridden
    (["tests/test_sess.py::test_1", "tests/test_sess.py::test_2"], 50),                 # session scope
    (["tests/test_mod.py::TestIndirect::test_1[1]", "tests/test_mod.py::TestIndirect::test_2[1]"], 54),
], ids=["module", "module-teardown", "parametrized", "transitive", "class", "setup_class", "setUpClass",
        "autouse", "package-conftest", "failing-setup", "getfixturevalue", "getfixturevalue-cached", "skipping-setup", "override", "overridden", "session",
        "indirect-module-scope"])
def test_pytest_a_shared_fixture_is_every_users_not_only_the_first(shared_fixture_run, tests, line):
    for test in tests:
        assert line in _lib_lines(shared_fixture_run, test), test


def test_pytest_a_shared_fixture_is_not_credited_to_tests_not_using_it(shared_fixture_run):
    out = shared_fixture_run
    assert _lib_lines(out, "tests/test_mod.py::test_plain") == {30}
    assert _lib_lines(out, "tests/test_mod.py::test_skipped") == set()   # skipped: needs none of it
    assert {2, 6, 10} & _lib_lines(out, "tests/test_mod.py::TestClassFixture::test_1") == set()
    assert 22 not in _lib_lines(out, "tests/test_mod.py::test_first")
    assert 26 not in _lib_lines(out, "tests/test_auto.py::test_1")
    assert 50 not in _lib_lines(out, "tests/test_sess_override.py::test_1")
    assert 2 not in out.everywhere.get("pkg/lib.py", set())


def test_pytest_tests_that_ran_only_a_fixture_every_test_uses_are_still_recorded(tmp_path):
    """The tests' own files out of the coverage: all the repository code they ran is a fixture every
    test used, kept once for all -- each test still ran, with nothing of its own."""
    pytest.importorskip("pytest_cov")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n", ".coveragerc": "[run]\nomit = tests/*\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def boot():\n    return 1\n",
        "tests/conftest.py": "import pytest\nfrom pkg import lib\n\n\n"
                             "@pytest.fixture(scope='session', autouse=True)\ndef boot():\n    lib.boot()\n",
        "tests/test_a.py": "def test_0():\n    pass\n\n\ndef test_1():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert 2 in out.everywhere["pkg/lib.py"]
    assert {"tests/test_a.py::test_0", "tests/test_a.py::test_1"} <= set(out.coverage)


def test_pytest_a_fixture_line_only_some_instances_ran_stays_with_their_tests(tmp_path):
    """A parametrized session fixture every test uses: what both instances run is every test's, a
    branch only one ran is the tests of that one -- and part of the suite says nothing of the rest."""
    pytest.importorskip("pytest_cov")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "",
        "pkg/lib.py": "def boot(x):\n    if x == 'a':\n        return 1\n    return 2\n",
        "conftest.py": "import pytest\nfrom pkg import lib\n\n\n"
                       "@pytest.fixture(scope='session', params=['a', 'b'])\ndef boot(request):\n"
                       "    return lib.boot(request.param)\n",
        "tests/test_a.py": "def test_0(boot):\n    pass\n\n\ndef test_1(boot):\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert 2 in out.everywhere["pkg/lib.py"]                    # the `if`: both instances ran it
    assert {3, 4} & out.everywhere["pkg/lib.py"] == set()
    for t in ("test_0", "test_1"):
        assert out.coverage[f"tests/test_a.py::{t}[a]"]["pkg/lib.py"] == {3}
        assert out.coverage[f"tests/test_a.py::{t}[b]"]["pkg/lib.py"] == {4}
    # a part of the suite: its tests all using the fixture doesn't make it every test's
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1,
                                 want=test_collect._wanted({"tests/test_a.py::test_0"}), subset=True)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert 2 not in out.everywhere.get("pkg/lib.py", set())
    assert {2, 3} <= out.coverage["tests/test_a.py::test_0[a]"]["pkg/lib.py"]


@pytest.mark.parametrize("jobs", [1, 2])
def test_pytest_a_fixture_every_test_uses_is_kept_once_for_all(tmp_path, jobs):
    """An autouse session fixture (one instance per xdist process) is code every test runs: kept
    once, as import-time code is, rather than as COVERS of each test -- nor of the first alone."""
    pytest.importorskip("pytest_cov")
    if jobs > 1:
        pytest.importorskip("xdist")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def boot():\n    return 1\n\n\ndef one():\n    return 2\n",
        "conftest.py": "import pytest\nfrom pkg import lib\n\n\n"
                       "@pytest.fixture(scope='session', autouse=True)\ndef boot():\n    lib.boot()\n",
        "tests/test_a.py": "".join(f"from pkg import lib\n\n\ndef test_{i}():\n    lib.one()\n\n\n"
                                   for i in range(4)),
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=jobs)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert 2 in out.everywhere["pkg/lib.py"]
    for i in range(4):
        assert out.coverage[f"tests/test_a.py::test_{i}"]["pkg/lib.py"] == {6}


def test_pytest_xdist_refusing_changing_test_ids_falls_back_to_one_process(tmp_path, monkeypatch):
    """marshmallow: parameter ids that differ between processes make xdist's workers refuse to run
    ("Different tests were collected"); every test then runs in one process."""
    pytest.importorskip("pytest_cov")
    pytest.importorskip("xdist")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "pkg/__init__.py": "", "pkg/lib.py": "def one():\n    return 1\n",
        "tests/test_lib.py": """\
            import os

            import pytest

            from pkg.lib import one


            @pytest.mark.parametrize("x", [1, 2], ids=lambda x: f"{x}-{os.getpid()}")
            def test_one(x):
                assert one() == 1
        """,
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=2)
    out, lines = test_collect.Collected(), []
    test_collect._pytest(str(tmp_path), runner, out, False, lines.append)
    assert any("running them in one process" in ln for ln in lines)
    assert out.coverage and all(2 in c["pkg/lib.py"] for c in out.coverage.values())


def test_pytest_a_run_that_breaks_down_is_an_error_not_empty_coverage(tmp_path, monkeypatch):
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "conftest.py": """\
            def pytest_runtestloop(session):
                if not session.config.option.collectonly:
                    raise RuntimeError("broken")
        """,
        "tests/test_lib.py": "def test_one():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    with pytest.raises(ValueError, match="pytest exited with code 3"):
        test_collect._pytest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)


def test_a_temp_folder_that_cannot_be_removed_hides_no_result(tmp_path, monkeypatch):
    """A process the run started can still be writing into Auryn's temp folder as it is removed
    (seen after pytest broke down): that cleanup error must not replace the run's own outcome."""
    import shutil as _shutil
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    real = _shutil.rmtree

    def busy(path, *a, onexc=None, **kw):
        if "auryn-cov-" in str(path) and onexc is not None:
            onexc(os.rmdir, path, OSError(39, "Directory not empty", path))
            return real(path, ignore_errors=True)
        return real(path, *a, onexc=onexc, **kw)

    monkeypatch.setattr(_shutil, "rmtree", busy)
    _write(tmp_path, {"pytest.ini": "[pytest]\n", "tests/test_lib.py": "def test_one():\n    pass\n"})
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert sorted(out.coverage) == ["tests/test_lib.py::test_one"]


def test_pytest_fail_fast_in_addopts_still_runs_every_test(tmp_path, monkeypatch):
    # `-x` in addopts would stop at the first failure and leave the rest of the suite unrecorded
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\naddopts = -x\n",
        "tests/test_a.py": "def test_1():\n    assert False\n\n\ndef test_2():\n    pass\n\n\ndef test_3():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert sorted(out.coverage) == ["tests/test_a.py::test_1", "tests/test_a.py::test_2", "tests/test_a.py::test_3"]
    assert out.failed == ["tests/test_a.py::test_1"]


@pytest.mark.parametrize("addopts", ["", "--cov=."])
def test_pytest_coverages_own_warning_does_not_stop_a_recording(tmp_path, monkeypatch, addopts):
    # httpx: warnings are errors, and its coverage `include` beside our --cov makes coverage.py warn at start-up
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pyproject.toml": f"""\
            [tool.pytest.ini_options]
            addopts = "{addopts}"
            filterwarnings = ["error"]
            [tool.coverage.run]
            include = ["lib/*", "tests/*"]
        """,
        "tests/test_a.py": "import warnings\n\n\ndef test_1():\n    pass\n\n\ndef test_2():\n    warnings.warn('mine')\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out, said = test_collect.Collected(), []
    test_collect._pytest(str(tmp_path), runner, out, False, said.append)
    assert sorted(out.coverage) == ["tests/test_a.py::test_1", "tests/test_a.py::test_2"]
    assert out.failed == ["tests/test_a.py::test_2"]   # the project's own warnings stay errors
    assert not any("couldn't tell" in m for m in said)   # nor does it stop the import pass


def test_pytest_a_run_that_stops_early_is_an_error(tmp_path, monkeypatch):
    # however it stopped (a --stepwise, a plugin): tests it listed but never ran have no coverage
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "conftest.py": """\
            def pytest_collection_modifyitems(config, items):
                if not config.option.collectonly:
                    items[:] = items[:1]
        """,
        "tests/test_a.py": "def test_1():\n    pass\n\n\ndef test_2():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    with pytest.raises(ValueError, match="1 of the 2 tests"):
        test_collect._pytest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell script stands in for go")
def test_go_a_failed_test_listing_is_an_error(tmp_path):
    # a package that doesn't compile is missing from `go test -list`, which exits non-zero: the
    # rest of the list is not the suite
    _write(tmp_path, {
        "go.mod": "module example.com/m\n",
        "fakego.sh": "#!/bin/sh\necho TestA\necho 'ok  \texample.com/m\t0.1s'\n"
                     "echo 'FAIL\texample.com/m/broken [build failed]'\nexit 1\n",
    })
    runner = test_collect.Runner(name="go", kind="go", root="", command=f"sh {tmp_path / 'fakego.sh'}")
    out = test_collect.Collected()
    test_collect._go(str(tmp_path), runner, out, False, lambda m: None)
    assert any("go test -list exited with code 1" in e for e in out.errors), out.errors


def test_a_python_file_asked_for_runs_its_tests():
    """`tests-for` names a Python test file whose test ids it can't tell (its module is unclear):
    a subset recording runs every test of that file -- not none."""
    want = test_collect._wanted({"a-b/x/test_x.py"})
    assert want("a-b/x/test_x.py::test_one") and want("a-b/x/test_x.py::TestC::test_m[1]")
    assert not want("a-b/x/test_y.py::test_one") and not want("a-b/x/test_x.py.bak::t")
    assert not test_collect._wanted({"a/util"})("a/util::TestA")  # only a Python file widens so


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_subset(tmp_path):
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib.go": "package m\n\nfunc One() int {\n\treturn 1\n}\n",
        "lib_test.go": 'package m\n\nimport "testing"\n\nfunc TestOne(t *testing.T) { One() }\n\nfunc TestTwo(t *testing.T) {}\n',
        "sub/go.mod": "module example.com/m/sub\n\ngo 1.21\n",
        "sub/s_test.go": 'package sub\n\nimport "testing"\n\nfunc TestSub(t *testing.T) {}\n',
    })
    res = test_collect.collect(str(tmp_path), tests={".::TestOne"})
    assert res.errors == []                                       # sub lists none of them: fine
    assert sorted(res.listed) == [".::TestOne", ".::TestTwo", "sub::TestSub"]
    assert sorted(res.coverage) == [".::TestOne"]


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_test_passing_without_a_profile_is_an_error(tmp_path):
    # os.Exit(0) ends the binary before it writes -test.coverprofile: no coverage is not "ran nothing"
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib_test.go": 'package m\n\nimport (\n\t"os"\n\t"testing"\n)\n\nfunc TestExit(t *testing.T) { os.Exit(0) }\n',
    })
    res = test_collect.collect(str(tmp_path))
    assert any("wrote no coverage profile" in e for e in res.errors), res.errors


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_builds_every_package_and_reports_a_broken_one(tmp_path):
    # Binaries are named after their package: two `util` packages are built in separate rounds.
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "a/util/u.go": "package util\n\nfunc A() int {\n\treturn 1\n}\n",
        "a/util/u_test.go": 'package util\n\nimport "testing"\n\nfunc TestA(t *testing.T) { A() }\n',
        "b/util/u.go": "package util\n\nfunc B() int {\n\treturn 2\n}\n",
        "b/util/u_test.go": 'package util\n\nimport "testing"\n\nfunc TestB(t *testing.T) { B() }\n',
        "cmd/tool/main.go": "package main\n\nfunc T() int {\n\treturn 4\n}\n\nfunc main() {}\n",
        "cmd/tool/main_test.go": 'package main\n\nimport "testing"\n\nfunc TestT(t *testing.T) { T() }\n',
        "w/v2/w.go": "package wire\n\nfunc W() int {\n\treturn 5\n}\n",
        "w/v2/w_test.go": 'package wire\n\nimport "testing"\n\nfunc TestW(t *testing.T) { W() }\n',
        "api/v1/a.go": "package v1\n\nfunc V() int {\n\treturn 6\n}\n",
        "api/v1/a_test.go": 'package v1\n\nimport "testing"\n\nfunc TestV(t *testing.T) { V() }\n',
        "c/c.go": "package c\n\nfunc C() int {\n\treturn 3\n}\n",
        "c/c_test.go": 'package c\n\nimport "testing"\n\nfunc TestC(t *testing.T) { C() }\n',
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == []
    # binaries named by import path, not package name: a main package, and a /v2 one named "wire"
    assert sorted(res.coverage) == ["a/util::TestA", "api/v1::TestV", "b/util::TestB", "c::TestC",
                                    "cmd/tool::TestT", "w/v2::TestW"]  # v1 is no major version
    assert res.coverage["a/util::TestA"]["a/util/u.go"] and res.coverage["b/util::TestB"]["b/util/u.go"]

    (tmp_path / "c" / "c.go").write_text("package c\n\nfunc C() int {\n\treturn undefined\n}\n")
    res = test_collect.collect(str(tmp_path), tests={"a/util::TestA", "c::TestC"})
    assert sorted(res.coverage) == ["a/util::TestA"]   # the broken package doesn't stop the others
    assert any("go test -list exited" in e for e in res.errors)  # ...but nothing is ingested


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
def test_command_runner_subset(tmp_path):
    _write(tmp_path, {
        "lib.py": "a = 1\nb = 2\n",
        "run_one.sh": """\
            #!/bin/sh
            n=$(echo "$1" | tr -dc 0-9)
            printf 'SF:lib.py\\nDA:%s,1\\nend_of_record\\n' "$n" > "$2"
        """,
        ".auryn/tests.toml": """\
            [[runner]]
            name = "custom"
            list = "printf 't1\\\\nt2\\\\n'"
            run = "sh run_one.sh {id} {coverage_out}"
        """,
    })
    res = test_collect.collect(str(tmp_path), tests={"t2"})
    assert (res.listed, res.errors) == (["t1", "t2"], [])
    assert res.coverage == {"t2": {"lib.py": {2}}}


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_each_test_alone_from_one_binary(tmp_path):
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib.go": "package m\n\nfunc One() int {\n\treturn 1\n}\n\nfunc Two() int {\n\treturn 2\n}\n",
        "lib_test.go": 'package m\n\nimport "testing"\n\nfunc TestOne(t *testing.T) {\n\tif One() != 1 {\n\t\tt.Fatal()\n\t}\n}\n\n'
                       'func TestTwo(t *testing.T) {\n\tif Two() != 3 {\n\t\tt.Fatal()\n\t}\n}\n',
        "sub/go.mod": "module example.com/m/sub\n\ngo 1.21\n",
        "sub/s_test.go": 'package sub\n\nimport "testing"\n\nfunc TestSub(t *testing.T) {}\n',
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == []
    assert sorted(res.listed) == [".::TestOne", ".::TestTwo", "sub::TestSub"]
    # Go 1.27 starts a function's coverage block at its first statement; older Go starts it at
    # the `{` on the declaration line (3, 7)
    assert res.coverage[".::TestOne"] in ({"lib.go": {3, 4, 5}}, {"lib.go": {4, 5}})
    assert res.coverage[".::TestTwo"] in ({"lib.go": {7, 8, 9}}, {"lib.go": {8, 9}})
    assert res.failed == [".::TestTwo"]
    assert sorted(res.durations) == [".::TestOne", "sub::TestSub"]  # passing tests' own runs, timed


def _llvm_tools():
    if not shutil.which("cargo"):
        return False
    sysroot = subprocess.run(["rustc", "--print", "sysroot"], capture_output=True, text=True).stdout.strip()
    return any(os.path.exists(os.path.join(d, "llvm-cov"))
               for d in (os.path.join(sysroot, "lib", "rustlib", h, "bin") for h in os.listdir(os.path.join(sysroot, "lib", "rustlib"))))


@pytest.mark.skipif(not _llvm_tools(), reason="needs cargo and llvm-tools")
def test_cargo_each_test_alone_as_lcov(tmp_path):
    _write(tmp_path, {
        "Cargo.toml": '[package]\nname = "tiny"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "mod store;\n\npub fn one() -> i32 {\n    1\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n"
                      "    fn calls_one() {\n        assert_eq!(super::one(), 1);\n    }\n}\n",
        "src/store.rs": "pub fn two() -> i32 {\n    2\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n"
                        "    fn calls_two() {\n        assert_eq!(super::two(), 3);\n    }\n}\n",
    })
    res = test_collect.collect(str(tmp_path))
    assert res.errors == []
    assert sorted(res.listed) == ["src/lib.rs::tests::calls_one", "src/store.rs::tests::calls_two"]
    # the project's own rustflags survive the coverage build
    (tmp_path / ".cargo").mkdir()
    (tmp_path / ".cargo" / "config.toml").write_text("[target.'cfg(all())']\nrustflags = ['--cfg', 'proj']\n")
    (tmp_path / "src" / "lib.rs").write_text(
        (tmp_path / "src" / "lib.rs").read_text() + '\n#[cfg(not(proj))]\ncompile_error!("project rustflags lost");\n')
    again = test_collect.collect(str(tmp_path))
    assert again.errors == [] and sorted(again.listed) == sorted(res.listed)
    assert 4 in res.coverage["src/lib.rs::tests::calls_one"]["src/lib.rs"]
    assert "src/store.rs" not in res.coverage["src/lib.rs::tests::calls_one"]
    assert 2 in res.coverage["src/store.rs::tests::calls_two"]["src/store.rs"]
    assert res.failed == ["src/store.rs::tests::calls_two"]


def test_coverage_flag_keeps_the_projects_own_rustflags(tmp_path):
    """RUSTFLAGS would REPLACE a project's config rustflags (FalkorDB links only with its
    --allow-multiple-definition): the coverage flag goes where cargo joins it with them."""
    from auryn.core import test_collect as tc

    (tmp_path / ".cargo").mkdir()
    cfg = tmp_path / ".cargo" / "config.toml"
    home = {"CARGO_HOME": str(tmp_path / "nohome")}
    cfg.write_text("[target.'cfg(target_os = \"linux\")']\nrustflags = ['-C', 'link-arg=-Wl,--allow-multiple-definition']\n")
    assert tc._coverage_rustflags(str(tmp_path), home) == (
        {}, ["--config", "target.'cfg(all())'.rustflags=['-C', 'instrument-coverage']"])
    cfg.write_text("[build]\nrustflags = ['--cfg', 'x']\n")
    assert tc._coverage_rustflags(str(tmp_path), home) == ({}, ["--config", "build.rustflags=['-C', 'instrument-coverage']"])
    assert tc._coverage_rustflags(str(tmp_path), {**home, "RUSTFLAGS": "-D warnings"}) == (
        {"RUSTFLAGS": "-D warnings -C instrument-coverage"}, [])


@pytest.mark.skipif(os.name == "nt", reason="fakes the test binary with a shell script")
def test_cargo_binary_that_cannot_start_is_an_error(monkeypatch, tmp_path):
    """A test binary that fails to start lists nothing: that is an error, not zero tests."""
    import json as _json
    import subprocess

    from auryn.core import test_collect as tc

    exe = tmp_path / "lib-0123abcd"
    exe.write_text("#!/bin/sh\necho 'error while loading shared libraries: libomp.so.5' >&2\nexit 127\n")
    exe.chmod(0o755)
    msg = {"reason": "compiler-artifact", "executable": str(exe), "profile": {"test": True},
           "target": {"src_path": str(tmp_path / "src" / "lib.rs")}, "manifest_path": str(tmp_path / "Cargo.toml")}
    real = tc._sh

    def fake(cmd, cwd, env, timeout=None):
        if cmd[:2] == ["cargo", "test"]:
            return subprocess.CompletedProcess(cmd, 0, _json.dumps(msg) + "\n", "")
        return real(cmd, cwd, env, timeout)

    monkeypatch.setattr(tc, "_sh", fake)
    monkeypatch.setattr(tc, "_llvm_tool", lambda *a: "true")
    out = tc.Collected()
    tc._cargo(str(tmp_path), tc.Runner(name="cargo", kind="cargo", root=""), out, False, lambda *_: None)
    assert out.listed == []
    assert len(out.errors) == 1 and "--list failed (exit 127)" in out.errors[0] and "libomp" in out.errors[0]


def test_cargo_failed_build_is_an_error_even_when_some_binaries_built(monkeypatch, tmp_path):
    """Coverage from the part of a suite that built would be wrong: a failed build is an error."""
    import json as _json
    import subprocess

    import pytest
    from auryn.core import test_collect as tc

    built = _json.dumps({"reason": "compiler-artifact", "executable": str(tmp_path / "fuzz-0123abcd"),
                         "profile": {"test": True}, "target": {"src_path": str(tmp_path / "fuzz" / "lib.rs")},
                         "manifest_path": str(tmp_path / "fuzz" / "Cargo.toml")})
    diag = _json.dumps({"reason": "compiler-message", "message": {
        "level": "error", "rendered": "error[E0425]: cannot find value `x` in this scope\n --> src/lib.rs:3:5\n"}})
    monkeypatch.setattr(tc, "_sh", lambda cmd, cwd, env, timeout=None: subprocess.CompletedProcess(
        cmd, 101, built + "\n" + diag + "\n", "error: could not compile `x` due to 1 previous error\n"))
    with pytest.raises(ValueError, match="(?s)building the test binaries failed:.*E0425.*src/lib.rs:3:5"):
        tc._cargo(str(tmp_path), tc.Runner(name="cargo", kind="cargo", root=""), tc.Collected(), False, lambda *_: None)


def test_progress_line_names_what_it_counts():
    from auryn.core.test_collect import progress_line

    assert progress_line(3, 10, 30.0).startswith("  coverage: 3 of 10 tests (30%)")
    assert progress_line(3, 10, 30.0, "test binaries").startswith("  building: 3 of 10 test binaries (30%)")


@pytest.mark.parametrize(("jobs", "addopts"), [
    (1, ""),
    (2, ""),                                # through pytest-xdist, when installed
    (2, "addopts = -n auto --dist loadgroup\n"),  # the project's own xdist options (Auryn's)
    (1, "addopts = -p no:xdist\n"),        # installed but switched off: `-n` is unknown there
], ids=["one-process", "xdist", "xdist-in-addopts", "xdist-switched-off"])
def test_pytest_import_time_code_belongs_to_the_modules_tests(tmp_path, jobs, addopts):
    """What runs while a test module is imported (attrs' tests build classes at module level) is
    part of its tests' run; the repository's modules imported for the first time then run their
    import-time code once, for every test. Also when the project's addopts turn pytest-xdist on:
    the import pass must still run in one process with pytest-cov recording there."""
    pytest.importorskip("pytest_cov")
    if addopts:
        pytest.importorskip("xdist")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n" + addopts,
        "pkg/__init__.py": "",
        "pkg/lib.py": "def build():\n    return 1\n\n\ndef plain():\n    return 2\n",
        "pkg/reg.py": "def register():\n    return 3\n\n\nREG = register()\n",
        "conftest.py": "import pkg.lib\n",  # imported before collection, as most projects do
        "tests/test_a.py": """\
            from pkg.lib import build
            import pkg.reg

            BUILT = build()


            def test_a():
                assert BUILT == 1
        """,
        "tests/test_b.py": """\
            from pkg.lib import plain


            def test_b():
                assert plain() == 2
        """,
    })
    out = test_collect.collect(str(tmp_path), jobs=jobs)
    assert out.errors == []
    a, b = out.coverage["tests/test_a.py::test_a"], out.coverage["tests/test_b.py::test_b"]
    assert 2 in a["pkg/lib.py"]                       # build() ran while test_a.py was imported
    assert 2 not in b.get("pkg/lib.py", set())        # ... which isn't test_b's business
    # pkg.reg's import-time code is every test's, kept once rather than in each test (first
    # imported under test_a.py, so all it ran then counts for every test: more, never less)
    assert 2 in out.everywhere["pkg/reg.py"] and 2 not in b.get("pkg/reg.py", set())


@pytest.mark.skipif(os.name == "nt", reason="fakes the runner with a POSIX shell script")
def test_pytest_collection_errors_are_an_error_not_a_shorter_list(tmp_path):
    """A test module that fails to import drops its tests from `--collect-only`: the rest of the
    list is not the suite. (Without --continue-on-collection-errors the run itself breaks too; with
    it, the run exits 1 like a run with failed tests.)"""
    _write(tmp_path, {
        "pytest.ini": "[pytest]\naddopts = --continue-on-collection-errors\n",
        "tests/test_ok.py": "def test_one():\n    pass\n",
        "tests/test_broken.py": "import no_such_module\n\n\ndef test_two():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    with pytest.raises(ValueError, match="collect-only exited with code 1"):
        test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.listed == []


def test_nested_pytest_import_time_code_is_every_tests(tmp_path):
    """A pytest root below the repository's: what every test depends on still reaches `everywhere`,
    under repository-relative paths."""
    pytest.importorskip("pytest_cov")
    _write(tmp_path, {
        "sub/pytest.ini": "[pytest]\n",
        "sub/pkg/__init__.py": "",
        "sub/pkg/reg.py": "def register():\n    return 3\n\n\nREG = register()\n",
        "sub/tests/test_a.py": "import pkg.reg\n\n\ndef test_a():\n    pass\n",
    })
    out = test_collect.collect(str(tmp_path), jobs=1)
    assert out.errors == []
    assert 2 in out.everywhere["sub/pkg/reg.py"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
def test_command_runner_list_failure_is_an_error(tmp_path):
    _write(tmp_path, {
        "run_one.sh": "#!/bin/sh\nprintf 'SF:lib.py\\nDA:1,1\\nend_of_record\\n' > \"$2\"\n",
        "lib.py": "a = 1\n",
        ".auryn/tests.toml": """\
            [[runner]]
            name = "custom"
            list = "printf 't1\\\\n'; exit 3"
            run = "sh run_one.sh {id} {coverage_out}"
        """,
    })
    res = test_collect.collect(str(tmp_path))
    assert len(res.errors) == 1 and "list command exited with code 3" in res.errors[0]
    assert res.coverage == {}


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
def test_command_runner_passing_without_coverage_is_an_error(tmp_path):
    """A test that passes but writes no {coverage_out} is a broken `run`, not a test that ran
    nothing: empty coverage would replace what it covered. A failed one is still recorded failed."""
    _write(tmp_path, {
        "lib.py": "a = 1\n",
        ".auryn/tests.toml": """\
            [[runner]]
            name = "custom"
            list = "printf 't1\\\\nt2\\\\n'"
            run = "[ {id} = t1 ]"
        """,
    })
    res = test_collect.collect(str(tmp_path))
    assert len(res.errors) == 1 and "1 tests passed but wrote no {coverage_out} (e.g. t1)" in res.errors[0]
    assert res.coverage == {"t2": {}} and res.failed == ["t2"]


@pytest.mark.skipif(os.name == "nt", reason="fakes the test binary with a shell script")
@pytest.mark.parametrize("profdata, llvm_cov, wrote, error", [
    ("false", "true", True, "llvm-profdata merge failed"),
    ("true", "false", True, "llvm-cov export failed"),
    ("true", "true", False, "passed but wrote no coverage profile"),
])
def test_cargo_coverage_that_cannot_be_read_is_an_error(monkeypatch, tmp_path, profdata, llvm_cov, wrote, error):
    """llvm-profdata or llvm-cov failing, or a passing test with no profile, leaves no coverage:
    an error, not a test that ran nothing."""
    import json as _json
    import subprocess

    from auryn.core import test_collect as tc

    exe = tmp_path / "lib-0123abcd"
    touch = 'touch "$(dirname "$LLVM_PROFILE_FILE")/x.profraw"\n' if wrote else ""
    exe.write_text('#!/bin/sh\nif [ "$1" = --list ]; then echo "t: test"; exit 0; fi\n' + touch)
    exe.chmod(0o755)
    msg = {"reason": "compiler-artifact", "executable": str(exe), "profile": {"test": True},
           "target": {"src_path": str(tmp_path / "src" / "lib.rs")}, "manifest_path": str(tmp_path / "Cargo.toml")}
    real = tc._sh

    def fake(cmd, cwd, env, timeout=None):
        if cmd[:2] == ["cargo", "test"]:
            return subprocess.CompletedProcess(cmd, 0, _json.dumps(msg) + "\n", "")
        return real(cmd, cwd, env, timeout)

    monkeypatch.setattr(tc, "_sh", fake)
    monkeypatch.setattr(tc, "_llvm_tool", lambda name, *a: profdata if name == "llvm-profdata" else llvm_cov)
    with pytest.raises(ValueError, match=error):
        tc._cargo(str(tmp_path), tc.Runner(name="cargo", kind="cargo", root="", jobs=1), tc.Collected(), False,
                  lambda *_: None)


# -- PR #1025 review, round 3 ---------------------------------------------------------------------

def test_pytest_outcomes_are_checked_by_test_id_not_by_count(tmp_path, monkeypatch):
    # the run swaps test_2 for test_3: two outcomes for two listed tests, but test_2 never ran
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "conftest.py": """\
            def pytest_collection_modifyitems(config, items):
                drop = "test_3" if config.option.collectonly else "test_2"
                items[:] = [i for i in items if i.name != drop]
        """,
        "tests/test_a.py": "def test_1():\n    pass\n\n\ndef test_2():\n    pass\n\n\ndef test_3():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    with pytest.raises(ValueError, match="tests/test_a.py::test_2"):
        test_collect._pytest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)


def test_pytest_a_failed_test_with_no_coverage_is_still_recorded_as_failed(tmp_path, monkeypatch):
    # an error at setup (a missing fixture) runs no line of the repository: its empty coverage
    # carries the failure to ingest, which keeps its old edges and selects it again
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "tests/test_a.py": "def test_1():\n    pass\n\n\ndef test_2(no_such_fixture):\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["tests/test_a.py::test_2"] and out.coverage["tests/test_a.py::test_2"] == {}


def test_pytest_a_test_whose_every_case_was_skipped_is_recorded_unmeasured(tmp_path, monkeypatch):
    # skipped in every case: what it tests never ran. One case run, or an expected failure (its code
    # ran), is a measured test
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "tests/test_a.py": "import pytest\n\n\n"
                           "@pytest.mark.skip(reason='no gpu')\ndef test_gpu():\n    pass\n\n\n"
                           "@pytest.mark.parametrize('x', [1, 2])\ndef test_cases(x):\n    if x == 2:\n"
                           "        pytest.skip('only one')\n\n\n"
                           "@pytest.mark.parametrize('x', [1, 2])\ndef test_all_cases_skipped(x):\n"
                           "    pytest.skip('no pandas')\n\n\n"
                           "@pytest.mark.xfail(reason='known')\ndef test_xfail():\n    assert False\n\n\n"
                           "@pytest.mark.xfail(run=False, reason='hangs')\ndef test_not_run():\n    pass\n\n\n"
                           "@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError('teardown')\n\n\n"
                           "def test_skip_then_teardown_error(broken):\n    pytest.skip('later')\n\n\n"
                           "class TestC:\n    @pytest.mark.skip(reason='no rich')\n    def test_m(self):\n        pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert sorted(out.unmeasured) == ["tests/test_a.py::TestC::test_m", "tests/test_a.py::test_all_cases_skipped",
                                      "tests/test_a.py::test_gpu", "tests/test_a.py::test_not_run"]
    assert all(any(k.split("[")[0] == u for k in out.coverage) for u in out.unmeasured)
    assert {"tests/test_a.py::test_cases", "tests/test_a.py::test_xfail",
            "tests/test_a.py::test_skip_then_teardown_error"} <= set(out.measured)


def test_two_runners_coverage_of_one_test_is_merged():
    # one environment ran the test through, another skipped it part way: both runs' lines stay
    into = {"t.py::test_x": {"a.py": {1, 2, 3}}}
    test_collect._merge_coverage(into, {"t.py::test_x": {"a.py": {1}, "b.py": {9}}, "t.py::test_y": {}})
    assert into == {"t.py::test_x": {"a.py": {1, 2, 3}, "b.py": {9}}, "t.py::test_y": {}}


def test_pytest_a_run_whose_every_test_was_skipped_is_recorded(tmp_path, monkeypatch):
    # nothing ran, so there may be no coverage at all: still a result, not "pytest recorded none"
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\n",
        "tests/test_a.py": "import pytest\n\n\n@pytest.mark.skip(reason='no gpu')\ndef test_gpu():\n    pass\n",
    })
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.unmeasured == ["tests/test_a.py::test_gpu"] and out.coverage["tests/test_a.py::test_gpu"] == {}


@pytest.mark.skipif(not shutil.which("go"), reason="needs go")
def test_go_a_failed_test_with_no_profile_is_still_recorded_as_failed(tmp_path):
    _write(tmp_path, {
        "go.mod": "module example.com/m\n\ngo 1.21\n",
        "lib_test.go": 'package m\n\nimport (\n\t"os"\n\t"testing"\n)\n\nfunc TestExit(t *testing.T) { os.Exit(1) }\n',
    })
    res = test_collect.collect(str(tmp_path))
    assert res.failed == [".::TestExit"] and res.coverage == {".::TestExit": {}}


def test_the_tests_run_without_auryns_own_settings(monkeypatch):
    # the job's pinned graph and home are the job's: the project's tests never see them, unless
    # its .auryn/tests.toml sets them
    monkeypatch.setenv("AURYN_GRAPH", "pinned-by-the-job")
    monkeypatch.setenv("AURYN_HOME", "/job/home")
    monkeypatch.setenv("SOME_PROJECT_SETTING", "kept")
    env = test_collect._env(test_collect.Runner(name="t", kind="pytest", root="", env={"AURYN_HOME": "/asked/for"}))
    assert "AURYN_GRAPH" not in env
    assert env["AURYN_HOME"] == "/asked/for"
    assert env["SOME_PROJECT_SETTING"] == "kept"


def test_a_recording_inside_a_recording_leaves_the_outer_ones_hooks_out(monkeypatch, tmp_path):
    # a test of Auryn's recorded by Auryn: the outer run's folder (its sitecustomize, its hooks) is
    # on $PYTHONPATH; left there, it would hook the inner run's processes with the inner settings
    outer, mine = tmp_path / "auryn-cov-outer", tmp_path / "project-lib"
    monkeypatch.setenv("AURYN_COMPILED_OUT", str(outer / "compiled"))
    monkeypatch.setenv("AURYN_COV_CHILD_OUT", str(outer / "children"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(outer), str(mine)]))
    env = test_collect._env(test_collect.Runner(name="t", kind="pytest", root=""))
    assert env["PYTHONPATH"] == str(mine)
    monkeypatch.delenv("AURYN_COMPILED_OUT")
    monkeypatch.delenv("AURYN_COV_CHILD_OUT")  # not inside a recording: $PYTHONPATH as it is
    env = test_collect._env(test_collect.Runner(name="t", kind="pytest", root=""))
    assert env["PYTHONPATH"] == os.pathsep.join([str(outer), str(mine)])



def _alive(pid: int) -> bool:
    """Running -- not gone, and not a zombie (killed, but in a container whose init doesn't reap)."""
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def _gone_soon(pid: int) -> bool:
    import time
    for _ in range(50):
        if not _alive(pid):
            return True
        time.sleep(0.1)
    os.kill(pid, 9)
    return False


_LEAVES_A_SLEEPER = """
import subprocess, sys, time
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
open({pidfile!r}, "w").write(str(p.pid))
print("done", flush=True)
time.sleep({linger})
"""


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
def test_a_process_the_command_leaves_running_holds_up_nothing_and_is_stopped(tmp_path):
    # a test that starts a server and never stops it: the server inherits the command's output;
    # the run still ends when the command does, with its output, and the server is gone
    import threading
    pidfile = tmp_path / "pid"
    script = _LEAVES_A_SLEEPER.format(pidfile=str(pidfile), linger=0)
    res: list = []
    t = threading.Thread(target=lambda: res.append(test_collect._sh([sys.executable, "-c", script], str(tmp_path), dict(os.environ))),
                         daemon=True)
    t.start()
    t.join(timeout=30)
    assert res, "the run waited on the process the command left running"
    assert res[0].returncode == 0 and res[0].stdout.strip() == "done"
    assert _gone_soon(int(pidfile.read_text())), "the process the command left running is still running"


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
def test_a_command_out_of_time_is_stopped_with_its_children(tmp_path):
    pidfile = tmp_path / "pid"
    script = _LEAVES_A_SLEEPER.format(pidfile=str(pidfile), linger=600)
    with pytest.raises(subprocess.TimeoutExpired):
        test_collect._sh([sys.executable, "-c", script], str(tmp_path), dict(os.environ), timeout=3)
    assert _gone_soon(int(pidfile.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
def test_ctrl_c_stops_the_commands_running_in_worker_threads(tmp_path):
    # go / cargo / command runners run their commands in worker threads, in process groups of
    # their own that a terminal's Ctrl-C does not reach: the collector stops them itself
    import signal
    import threading
    import time
    pidfile = tmp_path / "pid"
    script = _LEAVES_A_SLEEPER.format(pidfile=str(pidfile), linger=600)
    ended: list = []

    def worker():
        try:
            test_collect._sh([sys.executable, "-c", script], str(tmp_path), dict(os.environ), timeout=600)
        except BaseException as e:
            ended.append(type(e))

    with pytest.raises(KeyboardInterrupt):
        with test_collect._interruptible():
            t = threading.Thread(target=worker, daemon=True)
            t.start()
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text():
                    break
                time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(5)  # the handler raises here
    try:
        t.join(timeout=10)
        assert ended == [KeyboardInterrupt]
        assert _gone_soon(int(pidfile.read_text()))
        with pytest.raises(KeyboardInterrupt):  # and work still queued is refused
            test_collect._sh([sys.executable, "-c", "pass"], str(tmp_path), dict(os.environ))
    finally:
        test_collect._stopping.clear()


def test_detection_of_jest_and_vitest(tmp_path):
    _write(tmp_path, {
        "web/package.json": '{"devDependencies": {"jest": "^30"}}',
        "web/packages/a/package.json": '{"devDependencies": {"jest": "^30"}}',   # inside web's: web's runner
        "ui/package.json": '{"devDependencies": {"vitest": "^3", "jest": "^29"}}',  # vitest wins
        "cfg/package.json": '{"name": "cfg"}', "cfg/vitest.config.mts": "export default {}\n",
        "sec/package.json": '{"jest": {"testEnvironment": "node"}}',
        "lib/package.json": '{"name": "lib"}',                                  # no test runner
        "node_modules/x/package.json": '{"devDependencies": {"jest": "*"}}',
    })
    got = sorted((r.name, r.kind, r.why) for r in test_collect.detect(str(tmp_path)))
    assert got == [("jest:sec", "jest", "package.json has a jest section"),
                   ("jest:web", "jest", "package.json depends on jest"),
                   ("vitest:cfg", "vitest", "vitest.config.mts"),
                   ("vitest:ui", "vitest", "package.json depends on vitest")]


def test_istanbul_coverage_counts_statements_not_functions_that_never_ran(tmp_path):
    """V8's coverage (Vitest's default) marks the line declaring a function that never ran: it is
    not the function's code running."""
    from auryn.core import test_impact
    (tmp_path / "m.js").write_text("x\n" * 8)
    def at(line, col, end_line, end_col):
        return {"start": {"line": line, "column": col}, "end": {"line": end_line, "column": end_col}}
    # V8's shape (Vitest): one whole-line statement per line; `mul` (lines 5-7) never ran, but V8
    # marks the line declaring it
    data = {str(tmp_path / "m.js"): {
        "path": str(tmp_path / "m.js"),
        "statementMap": {str(i): at(i, 0, i, 30) for i in range(1, 9)},
        "s": {"1": 1, "2": 1, "3": 1, "4": 1, "5": 1, "6": 0, "7": 0, "8": 1},
        "fnMap": {"0": {"name": "add", "decl": at(2, 9, 2, 12), "loc": at(2, 0, 4, 1)},
                  "1": {"name": "mul", "decl": at(5, 9, 5, 12), "loc": at(5, 0, 7, 1)}},
        "f": {"0": 1, "1": 0}},
        "/elsewhere/dep.js": {"path": "/elsewhere/dep.js", "statementMap": {"0": at(1, 0, 1, 5)}, "s": {"0": 1}}}
    assert test_impact.istanbul_lines(data, test_impact._RepoPaths(str(tmp_path))) == {"m.js": {1, 2, 3, 4, 8}}
    # babel's shape: statements by position. `function add(a,b) { const unused = () => 0; return a+b; }`
    # on one line, `unused` never called: the statements around it ran, its body didn't
    one = {str(tmp_path / "m.js"): {
        "path": str(tmp_path / "m.js"),
        "statementMap": {"0": at(1, 20, 1, 43), "1": at(1, 41, 1, 42), "2": at(1, 44, 1, 55), "3": at(2, 0, 2, 9)},
        "s": {"0": 1, "1": 0, "2": 1, "3": 1},
        "fnMap": {"0": {"name": "add", "decl": at(1, 9, 1, 12), "loc": at(1, 0, 1, 57)},
                  "1": {"name": "unused", "decl": at(1, 35, 1, 40), "loc": at(1, 35, 1, 42)}},
        "f": {"0": 1, "1": 0}}}
    assert test_impact.istanbul_lines(one, test_impact._RepoPaths(str(tmp_path))) == {"m.js": {1, 2}}
    f = tmp_path / "cov.json"
    f.write_text(__import__("json").dumps(data))
    assert test_impact.read_coverage_file(str(f), test_impact._RepoPaths(str(tmp_path))) == {"m.js": {1, 2, 3, 4, 8}}


# The fake runners are POSIX command lines run through a shell; test-impact collection supports
# Linux and macOS only (the GitHub Action runs on Linux).
_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="test-impact collection is POSIX-only")

_FAKE_JEST = '''\
import json, os, sys
root = os.path.dirname(os.path.abspath(__file__))
tests = [os.path.join(root, "src", n) for n in ("a.test.js", "b.test.js", "c.test.js")]
if "--listTests" in sys.argv:
    print("\\n".join(tests)); sys.exit(0)
assert "--coverageProvider=babel" in sys.argv and any(a.startswith("--reporters=") and a.endswith(".js") for a in sys.argv)
run = [os.path.join(os.getcwd(), a) for a in sys.argv[sys.argv.index("--runTestsByPath") + 1:]] \\
    if "--runTestsByPath" in sys.argv else tests
run = [t for t in run if os.environ.get("SKIP", "") not in os.path.basename(t) or not os.environ.get("SKIP")]
src = os.path.join(root, "src", "lib.js")
for n, t in enumerate(run):
    with open(os.path.join(os.environ["AURYN_JEST_DIR"], f"{n}.json"), "w") as fh:
        json.dump({"test": t, "failed": t.endswith("b.test.js"), "coverage": {src: {
            "path": src, "statementMap": {"0": {"start": {"line": n + 1}}}, "s": {"0": 1}}}}, fh)
sys.exit(1 if any(t.endswith("b.test.js") for t in run) else 0)
'''


@_POSIX_ONLY
def test_jest_each_passing_files_time_as_jest_reports_it(tmp_path):
    # c.test.js: every test of it skipped (it ran none); and the run never bails early
    fake = _FAKE_JEST.replace('"failed": t.endswith("b.test.js"),',
                              '"failed": t.endswith("b.test.js"), "secs": 0.25, "skipped": t.endswith("c.test.js"), '
                              '"passing": 0 if t.endswith("c.test.js") else 1,')
    fake = fake.replace('assert "--coverageProvider=babel" in sys.argv', 'assert "--bail=0" in sys.argv and "--coverageProvider=babel" in sys.argv')
    _write(tmp_path, {"package.json": '{"devDependencies": {"jest": "*"}}', "src/lib.js": "a\nb\nc\n",
                      "fakejest.py": fake})
    runner = test_collect.Runner(name="jest", kind="jest", root="", command=f"{sys.executable} {tmp_path / 'fakejest.py'}")
    out = test_collect.Collected()
    test_collect._jest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.durations == {"src/a.test.js": 0.25}


@_POSIX_ONLY
def test_jest_one_run_each_files_coverage_apart(tmp_path):
    _write(tmp_path, {"package.json": '{"devDependencies": {"jest": "*"}}', "src/lib.js": "a\nb\nc\n",
                      "fakejest.py": _FAKE_JEST})
    cmd = f"{sys.executable} {tmp_path / 'fakejest.py'}"
    runner = test_collect.Runner(name="jest", kind="jest", root="", command=cmd)
    out = test_collect.Collected()
    test_collect._jest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.errors == [] and out.listed == ["src/a.test.js", "src/b.test.js", "src/c.test.js"]
    assert out.coverage == {"src/a.test.js": {"src/lib.js": {1}}, "src/b.test.js": {"src/lib.js": {2}},
                            "src/c.test.js": {"src/lib.js": {3}}}
    assert out.failed == ["src/b.test.js"]
    # a subset: only those files, by path
    sub = test_collect.Collected()
    runner.want, runner.subset = (lambda rid: rid == "src/c.test.js"), True
    test_collect._jest(str(tmp_path), runner, sub, False, lambda m: None)
    assert list(sub.coverage) == ["src/c.test.js"] and sub.listed == out.listed
    # a listed file without an outcome: the run stopped early, an error rather than missing coverage
    gap = test_collect.Collected()
    runner.want, runner.subset = (lambda rid: True), False
    runner.env = {"SKIP": "c.test"}
    with pytest.raises(ValueError, match="no outcome for 1 of the 3"):
        test_collect._jest(str(tmp_path), runner, gap, False, lambda m: None)


_NODE_MODULES = os.environ.get("AURYN_TEST_NODE_MODULES")  # a node_modules with jest, vitest, @vitest/coverage-v8


@pytest.mark.skipif(not (_NODE_MODULES and shutil.which("node")), reason="needs node and AURYN_TEST_NODE_MODULES")
@pytest.mark.parametrize("kind", ["jest", "vitest"])
def test_jest_and_vitest_for_real(tmp_path, kind):
    esm = kind == "vitest"
    imp = ("import { add } from './math';\nimport { test, expect } from 'vitest';\n" if esm
           else "const { add } = require('./math');\n")
    _write(tmp_path, {
        "package.json": '{"type": "module"}' if esm else "{}",
        "src/math.js": ("export const TABLE = [1, 2];\nexport function add(a, b) {\n  return a + b;\n}\n"
                        "export function mul(a, b) {\n  return a * b;\n}\n") if esm else
                       ("const TABLE = [1, 2];\nfunction add(a, b) {\n  return a + b;\n}\n"
                        "function mul(a, b) {\n  return a * b;\n}\nmodule.exports = { add, mul, TABLE };\n"),
        "src/math.test.js": imp + "test('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n",
    })
    os.symlink(_NODE_MODULES, tmp_path / "node_modules")
    (tmp_path / "package.json").write_text(
        '{"type": "module", "devDependencies": {"vitest": "*"}}' if esm else '{"devDependencies": {"jest": "*"}}')
    res = test_collect.collect(str(tmp_path))
    assert res.errors == [] and res.listed == ["src/math.test.js"] and res.failed == []
    lines = res.coverage["src/math.test.js"]["src/math.js"]
    assert 3 in lines and 6 not in lines and 5 not in lines  # add ran; mul (lines 5-7) never did


@_POSIX_ONLY
def test_vitest_a_failed_listing_is_an_error(tmp_path):
    _write(tmp_path, {"package.json": '{"devDependencies": {"vitest": "*"}}',
                      "fakevitest.sh": "#!/bin/sh\necho '[{\"file\": \"/x/a.test.ts\"}]'\nexit 1\n"})
    runner = test_collect.Runner(name="vitest", kind="vitest", root="", command=f"sh {tmp_path / 'fakevitest.sh'}")
    with pytest.raises(ValueError, match="vitest list exited with code 1"):
        test_collect._vitest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)


_FAKE_VITEST = '''\
import json, os, sys
root = os.path.dirname(os.path.abspath(__file__))
if sys.argv[1] == "list":
    print(json.dumps([{"file": os.path.join(root, "a.test.ts")}])); sys.exit(0)
arg = lambda k: next(a.split("=", 1)[1] for a in sys.argv if a.startswith(k + "="))
dest = arg("--coverage.reportsDirectory")
os.makedirs(dest, exist_ok=True)
json.dump({}, open(os.path.join(dest, "coverage-final.json"), "w"))
json.dump({"testResults": [{"name": os.path.join(root, "a.test.ts"), "status": "passed"}]},
          open(arg("--outputFile.json"), "w"))
sys.exit(1)  # an unhandled error after the tests: the run fails, the file's tests passed
'''


@_POSIX_ONLY
def test_vitest_a_run_level_error_fails_the_file(tmp_path):
    _write(tmp_path, {"package.json": '{"devDependencies": {"vitest": "*"}}', "fakevitest.py": _FAKE_VITEST,
                      "a.test.ts": ""})
    runner = test_collect.Runner(name="vitest", kind="vitest", root="",
                                 command=f"{sys.executable} {tmp_path / 'fakevitest.py'}")
    out = test_collect.Collected()
    test_collect._vitest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["a.test.ts"]



@_POSIX_ONLY
@pytest.mark.parametrize("pending, untested", [(0, {"src/cold.js"}), (1, set())])
def test_jest_a_failed_file_keeps_the_untested_files_unless_a_test_of_it_was_pending(tmp_path, pending, untested):
    """b.test.js failed: it runs on every change (#1398). One of its tests pending: what that one
    runs is unknown, and nothing runs it on every change."""
    fake = _FAKE_JEST.replace(
        '"failed": t.endswith("b.test.js"), "coverage": {src: {',
        f'"failed": t.endswith("b.test.js"), "passing": 1, "pending": {pending} if t.endswith("b.test.js") else 0, '
        '"coverage": {cold: {"path": cold, "statementMap": {"0": {"start": {"line": 1}}}, "s": {"0": 0}}, src: {').replace(
        'src = os.path.join(root, "src", "lib.js")', 'src = os.path.join(root, "src", "lib.js")\ncold = os.path.join(root, "src", "cold.js")')
    assert fake.count("cold") == 4
    _write(tmp_path, {"package.json": '{"devDependencies": {"jest": "*"}}', "src/lib.js": "a\nb\nc\n",
                      "src/cold.js": "a\n", "fakejest.py": fake})
    runner = test_collect.Runner(name="jest", kind="jest", root="", command=f"{sys.executable} {tmp_path / 'fakejest.py'}")
    out = test_collect.Collected()
    test_collect._jest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["src/b.test.js"] and out.untested_files == {"jest": untested}


@_POSIX_ONLY
@pytest.mark.parametrize("statuses, untested", [
    (["passed", "failed"], {"src/cold.ts"}),  # failed, every test ran: selected on every change (#1398)
    (["failed", "skipped"], set()),           # a test skipped: what it runs is unknown
    (["failed", "pending"], set()),
])
def test_vitest_a_failed_file_keeps_the_untested_files_unless_a_test_of_it_skipped(tmp_path, statuses, untested):
    stmt = '{"0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 5}}}'
    fake = _FAKE_VITEST.replace(
        'json.dump({}, open(os.path.join(dest, "coverage-final.json"), "w"))',
        'cold = os.path.join(root, "src", "cold.ts")\n'
        f'json.dump({{cold: {{"path": cold, "statementMap": {stmt}, "s": {{"0": 0}}, "fnMap": {{}}, "f": {{}}}}}}, '
        'open(os.path.join(dest, "coverage-final.json"), "w"))').replace(
        '"status": "passed"}]}',
        f'"status": "failed", "assertionResults": {[{"status": x} for x in statuses]!r}}}]}}')
    assert fake.count("cold.ts") == 1 and '"status": "failed"' in fake
    _write(tmp_path, {"package.json": '{"devDependencies": {"vitest": "*"}}', "fakevitest.py": fake,
                      "a.test.ts": "", "src/cold.ts": "let a = 1\n"})
    runner = test_collect.Runner(name="vitest", kind="vitest", root="",
                                 command=f"{sys.executable} {tmp_path / 'fakevitest.py'}")
    out = test_collect.Collected()
    test_collect._vitest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["a.test.ts"] and out.untested_files == {"vitest": untested}


@_POSIX_ONLY
def test_jest_that_records_no_coverage_at_all_is_an_error(tmp_path):
    """Every file passed and none recorded a line (jest-light-runner: Jest's coverage never reaches
    the tests): not ingested, with the way out named. A failed file's empty coverage doesn't count."""
    blank = _FAKE_JEST.replace('"coverage": {src: {\n            "path": src, "statementMap": {"0": {"start": {"line": n + 1}}}, "s": {"0": 1}}}}',
                               '"coverage": {src: {"path": src, "statementMap": {"0": {"start": {"line": 1}}}, "s": {"0": 0}}}}')
    assert blank != _FAKE_JEST
    _write(tmp_path, {"package.json": '{"devDependencies": {"jest": "*"}}', "src/lib.js": "a\nb\nc\n",
                      "fakejest.py": blank})
    runner = test_collect.Runner(name="jest", kind="jest", root="", command=f"{sys.executable} {tmp_path / 'fakejest.py'}")
    with pytest.raises(ValueError, match="recorded no coverage for any of them.*Jest without its coverage"):
        test_collect._jest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)
    # every file that didn't fail had all its tests skipped: they ran nothing, no sign either
    skipped = blank.replace('"failed": t.endswith("b.test.js"),', '"failed": t.endswith("b.test.js"), "skipped": True, "passing": 0,')
    (tmp_path / "fakejest.py").write_text(skipped)
    out = test_collect.Collected()
    test_collect._jest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["src/b.test.js"]
    (tmp_path / "fakejest.py").write_text(blank)
    # only the failing file ran: its empty coverage is no sign of a setup that records nothing
    runner.want, runner.subset = (lambda rid: rid == "src/b.test.js"), True
    out = test_collect.Collected()
    test_collect._jest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["src/b.test.js"]


@_POSIX_ONLY
def test_jest_an_exit_the_files_dont_explain_is_an_error(tmp_path):
    """Every file passed but jest exited non-zero (a globalTeardown that threw): not ingested."""
    exit_line = 'sys.exit(1 if any(t.endswith("b.test.js") for t in run) else 0)'
    assert exit_line in _FAKE_JEST
    _write(tmp_path, {"package.json": '{"devDependencies": {"jest": "*"}}', "src/lib.js": "a\nb\nc\n",
                      "fakejest.py": _FAKE_JEST.replace(exit_line, "sys.exit(1)")})
    runner = test_collect.Runner(name="jest", kind="jest", root="", command=f"{sys.executable} {tmp_path / 'fakejest.py'}")
    runner.want, runner.subset = (lambda rid: rid == "src/c.test.js"), True
    with pytest.raises(ValueError, match="though every test file passed"):
        test_collect._jest(str(tmp_path), runner, test_collect.Collected(), False, lambda m: None)


@_POSIX_ONLY
def test_vitest_a_file_gone_before_its_run_is_left_alone(tmp_path):
    """Listed, then removed (or Vitest ran only a prefix sibling): neither outcome nor coverage."""
    fake = _FAKE_VITEST.replace('"status": "passed"', '"status": "passed"').replace(
        'os.path.join(root, "a.test.ts")}]))', 'os.path.join(root, "a.test.ts")}, {"file": os.path.join(root, "gone.test.ts")}]))')
    _write(tmp_path, {"package.json": '{"devDependencies": {"vitest": "*"}}', "fakevitest.py": fake, "a.test.ts": ""})
    runner = test_collect.Runner(name="vitest", kind="vitest", root="", command=f"{sys.executable} {tmp_path / 'fakevitest.py'}")
    out = test_collect.Collected()
    test_collect._vitest(str(tmp_path), runner, out, False, lambda m: None)
    assert "gone.test.ts" not in out.coverage and "gone.test.ts" not in out.failed


@_POSIX_ONLY
def test_jest_a_file_run_twice_and_a_file_outside_the_repository(tmp_path):
    """`projects` can run one file in two projects: both runs' lines count, failed if either failed.
    A `roots` entry outside the repository: its results are not recorded, nor do they stop the run.
    The suite's coverage thresholds are switched off: a subset never meets them."""
    exit_line = 'sys.exit(1 if any(t.endswith("b.test.js") for t in run) else 0)'
    extra = '''assert "--coverageThreshold={}" in sys.argv
d = os.environ["AURYN_JEST_DIR"]
json.dump({"test": tests[2], "failed": False, "coverage": {src: {
    "path": src, "statementMap": {"0": {"start": {"line": 1}}}, "s": {"0": 1}}}}, open(os.path.join(d, "dup.json"), "w"))
json.dump({"test": "/elsewhere/x.test.js", "failed": False, "coverage": {}}, open(os.path.join(d, "out.json"), "w"))
''' + exit_line
    _write(tmp_path, {"package.json": '{"devDependencies": {"jest": "*"}}', "src/lib.js": "a\nb\nc\n",
                      "fakejest.py": _FAKE_JEST.replace(exit_line, extra)})
    runner = test_collect.Runner(name="jest", kind="jest", root="", command=f"{sys.executable} {tmp_path / 'fakejest.py'}")
    out = test_collect.Collected()
    test_collect._jest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.coverage["src/c.test.js"] == {"src/lib.js": {1, 3}} and out.failed == ["src/b.test.js"]


@_POSIX_ONLY
def test_vitest_a_failed_run_with_no_report_is_a_failure(tmp_path):
    """Global setup failed: the report names no file, the file is there: it failed."""
    fake = _FAKE_VITEST.replace('json.dump({"testResults": [{"name": os.path.join(root, "a.test.ts"), "status": "passed"}]},',
                                'json.dump({"testResults": []},')
    assert fake != _FAKE_VITEST
    _write(tmp_path, {"package.json": '{"devDependencies": {"vitest": "*"}}', "fakevitest.py": fake, "a.test.ts": ""})
    runner = test_collect.Runner(name="vitest", kind="vitest", root="", command=f"{sys.executable} {tmp_path / 'fakevitest.py'}")
    out = test_collect.Collected()
    test_collect._vitest(str(tmp_path), runner, out, False, lambda m: None)
    assert out.failed == ["a.test.ts"] and out.skipped == []


# -- JUnit Platform through Maven or Gradle ----------------------------------------------------
def test_detection_of_maven_and_gradle_builds(tmp_path):
    _write(tmp_path, {
        "pom.xml": "<project/>\n", "core/pom.xml": "<project/>\n",       # a module: the root build runs it
        "app/settings.gradle.kts": "\n", "app/lib/build.gradle.kts": "\n",
        "both/pom.xml": "<project/>\n", "both/build.gradle": "\n", "both/gradlew": "",  # the wrapper wins
    })
    got = sorted((r.kind, r.root) for r in test_collect.detect(str(tmp_path)))
    assert got == [("maven", "")]  # everything below the root pom is its build's
    os.remove(tmp_path / "pom.xml")
    got = sorted((r.kind, r.root) for r in test_collect.detect(str(tmp_path)))
    assert got == [("gradle", "app"), ("gradle", "both"), ("maven", "core")]


def test_junit_ids_map_to_source_files_and_back(tmp_path):
    _write(tmp_path, {
        "src/test/java/org/ex/LibTest.java": "package org.ex;\nclass LibTest {}\n",
        "src/test/kotlin/org/ex/Specs.kt": "package org.ex\nclass KSpec\n",       # a class in a file of another name
        "src/main/java/org/ex/Lib.java": "package org.ex;\npublic class Lib {}\n",
        "target/classes/org/ex/Lib.java": "package org.ex;\n",                  # build output: not a source
    })
    index = test_collect._jvm_source_index(str(tmp_path))
    rid = test_collect._jvm_runner_id("org.ex.LibTest$Inner#deep", index)
    assert rid == "src/test/java/org/ex/LibTest.java::LibTest::Inner::deep"
    assert test_collect._jvm_test_id(str(tmp_path), rid) == "org.ex.LibTest$Inner#deep"
    assert test_collect._jvm_runner_id("org.ex.LibTest#doubles", index) == "src/test/java/org/ex/LibTest.java::LibTest::doubles"
    assert test_collect._jvm_runner_id("org.ex.Missing#x", index) is None
    assert test_collect._jvm_source("org/ex/Lib.java", index) == "src/main/java/org/ex/Lib.java"
    assert test_collect._jvm_includes(str(tmp_path), str(tmp_path)) == "org.ex.*"


def test_junit_events_list_each_test_once(tmp_path):
    (tmp_path / "a.events").write_text("L x.ATest#one\nL x.ATest#two\nF x.ATest#two\n")
    (tmp_path / "b.events").write_text("L x.ATest#one\nS x.BTest#skip\nL x.BTest#skip\n")  # a second fork
    listed, failed, skipped, _ = test_collect._jvm_events(str(tmp_path))
    assert listed == ["x.ATest#one", "x.ATest#two", "x.BTest#skip"]
    assert failed == {"x.ATest#two"} and skipped == {"x.BTest#skip"}
    # a parameterized test: one invocation aborted, another ran -- it ran
    (tmp_path / "c.events").write_text("L x.CTest#param\nS x.CTest#param\nR x.CTest#param\nR x.ATest#one\n")
    _, _, skipped, ran = test_collect._jvm_events(str(tmp_path))
    assert skipped == {"x.BTest#skip"} and ran == {"x.CTest#param", "x.ATest#one"}


def test_junit_sources_of_same_named_classes_in_two_modules_stay_apart(tmp_path):
    _write(tmp_path, {
        "a/src/main/java/org/ex/Util.java": "package org.ex;\nclass Util {}\n",
        "b/src/main/java/org/ex/Util.java": "package org.ex;\nclass Util {}\n",
        "b/src/test/java/org/ex/Specs.java": "package org.ex;\nclass UtilTest {}\n",
        "src/main/java/Plain.java": "class Plain {}\n",
    })
    index = test_collect._jvm_source_index(str(tmp_path))
    root = str(tmp_path)
    src = test_collect._jvm_source
    assert src(f"{root}/b/target/classes!org/ex/Util.java", index, root) == "b/src/main/java/org/ex/Util.java"
    assert src(f"{root}/a/build/classes/java/main!org/ex/Util.java", index, root) == "a/src/main/java/org/ex/Util.java"
    with pytest.raises(ValueError, match="could be any of"):
        src(f"{root}/target/classes!org/ex/Util.java", index, root)  # neither module's: can't tell
    # a test class in a file of another name, as its class file names it
    rid = test_collect._jvm_runner_id("org.ex.UtilTest#t", index, {"org.ex.UtilTest": [f"{root}/b/target/test-classes!org/ex/Specs.java"]}, root)
    assert rid == "b/src/test/java/org/ex/Specs.java::UtilTest::t"
    assert test_collect._jvm_test_id(root, rid) == "org.ex.UtilTest#t"
    # the default package is instrumented next to the packages
    (tmp_path / "src/main/java/Plain.java").write_text("class Plain {}\nclass Guard {}\n")  # and a class of another name
    assert test_collect._jvm_includes(root, root) == "Guard:Guard$*:Plain:Plain$*:PlainKt:PlainKt$*:org.ex.*"


def test_junit_class_dirs_of_maven_and_gradle_modules(tmp_path):
    for d in ("target/classes", "target/test-classes", "mod/target/classes", "app/build/classes/java/main",
              "app/build/classes/kotlin/test", "app/build/tmp/x", "target/generated-sources"):
        (tmp_path / d).mkdir(parents=True)
    got = sorted(os.path.relpath(d, tmp_path).replace(os.sep, "/") for d in test_collect._jvm_class_dirs(str(tmp_path)))
    assert got == ["app/build/classes/java/main", "app/build/classes/kotlin/test", "mod/target/classes",
                   "target/classes", "target/test-classes"]


_POM = """\
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>org.ex</groupId><artifactId>ex</artifactId><version>1</version>
  <properties>
    <maven.compiler.release>11</maven.compiler.release>
    <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
  </properties>
  <dependencies>
    <dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId>
      <version>5.10.2</version><scope>test</scope></dependency>
  </dependencies>
  <build><plugins><plugin><groupId>org.apache.maven.plugins</groupId>
    <artifactId>maven-surefire-plugin</artifactId><version>3.2.5</version></plugin>
    <plugin><groupId>org.apache.maven.plugins</groupId>
    <artifactId>maven-compiler-plugin</artifactId><version>3.13.0</version></plugin></plugins></build>
</project>
"""
_JAVA = {
    "pom.xml": _POM,
    "src/main/java/org/ex/Lib.java": """\
        package org.ex;

        public class Lib {
            static final int[] TABLE = {1, 2};

            public static int one() {
                return 1;
            }

            public static int two() {
                return 2;
            }

            public static int checked(int x) {
                return Guard.positive(x);
            }
        }
        """,
    "src/main/java/org/ex/Guard.java": """\
        package org.ex;

        class Guard {
            static int positive(int x) {
                if (x < 0) {
                    throw new IllegalArgumentException("negative");
                }
                return x;
            }
        }
        """,
    "src/main/java/org/ex/Fixture.java": """\
        package org.ex;

        class Fixture {
            static int up() {
                return 1;
            }

            static int down() {
                return 2;
            }
        }
        """,
    "src/main/java/Plain.java": """\
        public class Plain {
            public static int p() {
                return 3;
            }
        }
        """,
    "src/test/java/PlainTest.java": """\
        import org.junit.jupiter.api.Test;

        class PlainTest {
            @Test
            void plain() {
                Plain.p();
            }
        }
        """,
    "src/test/java/org/ex/SetupTest.java": """\
        package org.ex;

        import org.junit.jupiter.api.AfterAll;
        import org.junit.jupiter.api.BeforeAll;
        import org.junit.jupiter.api.Test;

        class SetupTest {
            @BeforeAll
            static void up() {
                Fixture.up();
            }

            @AfterAll
            static void down() {
                Fixture.down();
            }

            @Test
            void a() {
            }

            @Test
            void b() {
            }
        }
        """,
    "src/test/java/org/ex/BrokenSetupTest.java": """\
        package org.ex;

        import org.junit.jupiter.api.BeforeAll;
        import org.junit.jupiter.api.Test;

        class BrokenSetupTest {
            @BeforeAll
            static void boom() {
                throw new IllegalStateException("setup");
            }

            @Test
            void never() {
            }
        }
        """,
    "src/test/java/org/ex/Specs.java": """\
        package org.ex;

        import org.junit.jupiter.api.Assumptions;
        import org.junit.jupiter.params.ParameterizedTest;
        import org.junit.jupiter.params.provider.ValueSource;

        class ParamTest {
            @ParameterizedTest
            @ValueSource(ints = {1, 2})
            void param(int x) {
                Assumptions.assumeTrue(x == 2);
                Lib.one();
            }
        }
        """,
    "src/test/java/org/ex/AbortTest.java": """\
        package org.ex;

        import org.junit.jupiter.api.Assumptions;
        import org.junit.jupiter.api.RepeatedTest;

        class AbortTest {
            @RepeatedTest(2)
            void never() {
                Assumptions.assumeTrue(false);
            }
        }
        """,
    "src/test/java/org/ex/BaseTest.java": """\
        package org.ex;

        import org.junit.jupiter.api.Test;

        abstract class BaseTest {
            @Test
            void inherited() {
                Lib.two();
            }
        }
        """,
    "src/test/java/org/ex/LibTest.java": """\
        package org.ex;

        import static org.junit.jupiter.api.Assertions.assertEquals;
        import static org.junit.jupiter.api.Assertions.assertThrows;

        import org.junit.jupiter.api.Nested;
        import org.junit.jupiter.api.Test;

        class LibTest extends BaseTest {
            @Test
            void one() {
                assertEquals(1, Lib.one());
            }

            @Test
            void broken() {
                assertEquals(3, Lib.two());
            }

            @Test
            void rejects() {
                assertThrows(IllegalArgumentException.class, () -> Lib.checked(-1));
            }

            @Nested
            class Inner {
                @Test
                void deep() {
                    Lib.one();
                }
            }
        }
        """,
}


@pytest.mark.skipif(not (shutil.which("mvn") and shutil.which("javac")), reason="needs Maven and a JDK")
def test_maven_junit_collect_and_subset(tmp_path, monkeypatch):
    """One `mvn test` run, each test's own coverage: a nested class's test, a test inherited from an
    abstract base (named under the subclass), a failure; then a subset run of just one test."""
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "home"))   # the downloaded jars
    proj = tmp_path / "proj"
    _write(proj, _JAVA)
    lib, t = "src/main/java/org/ex/Lib.java", "src/test/java/org/ex/LibTest.java::LibTest::"
    res = test_collect.collect(str(proj))
    assert res.errors == []
    ex = "src/test/java/org/ex/"
    setup, never = ex + "SetupTest.java::SetupTest::", ex + "BrokenSetupTest.java::BrokenSetupTest::never"
    param, plain = ex + "Specs.java::ParamTest::param", "src/test/java/PlainTest.java::PlainTest::plain"
    assert sorted(res.listed) == sorted([t + "Inner::deep", t + "broken", t + "inherited", t + "one", t + "rejects",
                                         setup + "a", setup + "b", never, param, plain,
                                         ex + "AbortTest.java::AbortTest::never"])
    # every repetition aborted: it didn't run -- recorded with no coverage, to run until it does
    assert res.coverage[ex + "AbortTest.java::AbortTest::never"] == {}
    assert res.unmeasured == [ex + "AbortTest.java::AbortTest::never"]
    assert param in res.measured  # one invocation skipped by an assumption, the other ran
    assert sorted(res.failed) == sorted([t + "broken", never])  # a failed @BeforeAll fails its tests
    fixture = "src/main/java/org/ex/Fixture.java"
    for name in ("a", "b"):  # @BeforeAll and @AfterAll run for every test of the class
        assert {5, 9} <= res.coverage[setup + name][fixture]
    assert 7 in res.coverage[param][lib]  # one invocation skipped by an assumption, the other ran
    assert 3 in res.coverage[plain]["src/main/java/Plain.java"]  # the default package is instrumented
    assert res.coverage[t + "one"][lib] >= {7} and 11 not in res.coverage[t + "one"][lib]
    assert 11 in res.coverage[t + "inherited"][lib] and 7 not in res.coverage[t + "inherited"][lib]
    assert 7 in res.coverage[t + "Inner::deep"][lib]
    assert 4 in res.coverage[t + "one"][lib] and 4 in res.coverage[t + "broken"][lib]  # the class's static init
    # `checked` only passes Guard's exception on: JaCoCo alone shows none of it run
    assert 15 in res.coverage[t + "rejects"][lib]
    # sessions past JaCoCo's session-name limit are named in the events file instead: same coverage
    monkeypatch.setenv("JAVA_TOOL_OPTIONS", "-Dauryn.sessionMax=10")
    keyed = test_collect.collect(str(proj))
    monkeypatch.delenv("JAVA_TOOL_OPTIONS")
    assert keyed.errors == [] and keyed.coverage == res.coverage
    sub = test_collect.collect(str(proj), tests={t + "Inner::deep"})
    assert sub.errors == []
    assert sorted(sub.listed) == sorted(res.listed)              # every test is still listed
    assert sorted(sub.coverage) == [t + "Inner::deep"] and sub.failed == []
    sub = test_collect.collect(str(proj), tests={param})  # a parameterized test, asked for: it runs
    assert sub.errors == [] and sorted(sub.coverage) == [param] and 7 in sub.coverage[param][lib]


def test_a_jvm_module_built_elsewhere_is_reported(tmp_path):
    for mod, out in (("a", "target/classes"), ("b", "out/classes"), ("examples", None)):
        (tmp_path / mod / "src/test/java").mkdir(parents=True)
        (tmp_path / mod / "src/test/java/XTest.java").write_text("class XTest {}\n")
        (tmp_path / mod / "pom.xml").write_text("<project/>\n")
        if out:
            (tmp_path / mod / out).mkdir(parents=True)
    (tmp_path / "pom.xml").write_text("<project/>\n")
    dirs = test_collect._jvm_class_dirs(str(tmp_path))
    ran = {str(tmp_path / m / "src/test/java/XTest.java") for m in ("a", "b")}  # examples: not in this run
    assert test_collect._jvm_modules_without_classes(str(tmp_path), dirs, ran) == ["b"]


def test_jvm_tool_prefers_the_platform_wrapper_then_the_runner_path(tmp_path):
    proj, bin_dir = tmp_path / "p", tmp_path / "bin"
    proj.mkdir()
    bin_dir.mkdir()
    mvn = bin_dir / ("mvn.cmd" if os.name == "nt" else "mvn")  # which() needs a PATHEXT suffix on Windows
    mvn.write_text("#!/bin/sh\n")
    mvn.chmod(0o755)
    # no wrapper: `mvn` from the runner's PATH, not the collector's; a relative entry from the build's folder
    assert os.path.samefile(test_collect._jvm_tool(str(proj), False, str(bin_dir), windows=False)[0], mvn)
    assert os.path.samefile(test_collect._jvm_tool(str(proj), False, os.path.join("..", "bin"), windows=False)[0], mvn)
    assert test_collect._jvm_tool(str(proj), False, str(tmp_path / "none"), windows=False) == ["mvn"]
    # Windows' wrapper wins there; the POSIX one elsewhere
    (proj / "gradlew").write_text("")
    (proj / "gradlew.bat").write_text("")
    assert test_collect._jvm_tool(str(proj), True, None, windows=True) == [str(proj / "gradlew.bat")]
    assert test_collect._jvm_tool(str(proj), True, None, windows=False) == [str(proj / "gradlew")]


def test_a_gradle_wrapper_for_windows_only_still_means_gradle():
    assert test_collect._jvm_build({"pom.xml", "build.gradle", "gradlew.bat"})[0] == "gradle"
    assert test_collect._jvm_build({"pom.xml", "build.gradle"})[0] == "maven"


def test_classes_made_at_run_time_are_not_unread_project_classes():
    sources = {"org/ex/App.java": ["src/main/java/org/ex/App.java"]}
    ran = ["org/ex/App$$SpringCGLIB$$0", "org/ex/App$$Lambda/0x01", "org/ex/App$HibernateProxy$x",
           "org/ex/App$MockitoMock$1", "org/ex/App$ByteBuddy$1", "org/ex/App$$EnhancerBySpringCGLIB$$1",
           "org/ex/App$$_javassist_3", "org/ex/App$Inner", "java/lang/String",
           # compiled, with class files: never let off
           "org/ex/App$$anon$1", "org/ex/App$run$$inlined$map$1"]
    assert test_collect._jvm_unread_project_classes(ran, sources) == [
        "org/ex/App$$anon$1", "org/ex/App$Inner", "org/ex/App$run$$inlined$map$1"]


def test_a_runners_always_patterns_are_read_from_tests_toml(tmp_path):
    (tmp_path / ".auryn").mkdir()
    (tmp_path / ".auryn" / "tests.toml").write_text(
        '[[runner]]\nkind = "command"\nlist = "ls"\nrun = "true {id} {coverage_out}"\nalways = ["tests/unit/fuzz*"]\n'
        '[[runner]]\nkind = "command"\nlist = "ls"\nrun = "true"\nalways = "one.tcl"\n')
    from auryn.core import test_collect
    text = (tmp_path / ".auryn" / "tests.toml").read_text()
    assert test_collect.always_patterns(text) == ["tests/unit/fuzz*", "one.tcl"]
    bad = '[[runner]]\nkind = "command"\nlist = "ls"\nrun = "true {id} {coverage_out}"\nalways = [1]\n'
    import pytest
    with pytest.raises(ValueError, match="always"):
        test_collect.always_patterns(bad)
    assert test_collect.runner_patterns('[[runner]]\nkind = "pytest"\ndocs = "tests/test_doc*.py"\n',
                                        "docs") == ["tests/test_doc*.py"]
    with pytest.raises(ValueError, match="`docs`"):
        test_collect.runner_patterns('[[runner]]\nkind = "pytest"\ndocs = [""]\n', "docs")
    # a selection-only rule never blocks recording coverage
    (tmp_path / ".auryn" / "tests.toml").write_text(bad)
    assert len(test_collect.runners(str(tmp_path))) == 1


def test_the_recording_warns_of_tests_no_runner_lists_by_test_project(tmp_path):
    """#1334: the test classes no runner listed, counted by test project (the folder of the nearest
    build file, else the top folder), with examples; `unrecorded` patterns in tests.toml silence the
    ones another job runs, and nothing else."""
    (tmp_path / "test/Unit.Tests/Sub").mkdir(parents=True)
    (tmp_path / "test/Unit.Tests/Unit.Tests.csproj").write_text("<Project />\n")
    (tmp_path / "test/Java/src/test").mkdir(parents=True)
    (tmp_path / "test/Java/pom.xml").write_text("<project />\n")
    ids = ["test/Unit.Tests/Sub/ATest.cs::ATest", "test/Unit.Tests/BTest.cs::BTest",
           "test/Java/src/test/CTest.java::CTest::works", "loose/DTest.cs::DTest"]
    assert test_collect.project_folder(str(tmp_path), "test/Unit.Tests/Sub/ATest.cs") == "test/Unit.Tests"
    assert test_collect.project_folder(str(tmp_path), "loose/DTest.cs") == "loose"
    assert test_collect.project_folder(str(tmp_path), "Top.cs") == "."
    text = test_collect.unrecorded_warning(str(tmp_path), ids)
    assert text.splitlines()[0].startswith("4 tests in 3 test project(s) no runner lists")
    assert text.splitlines()[1:] == ["  test/Unit.Tests: 2 (e.g. test/Unit.Tests/Sub/ATest.cs::ATest)",
                                     "  loose: 1 (e.g. loose/DTest.cs::DTest)",
                                     "  test/Java: 1 (e.g. test/Java/src/test/CTest.java::CTest::works)"]
    assert test_collect.unrecorded_warning(str(tmp_path), ids, examples=1).splitlines()[1:] == [
        "  test/Unit.Tests: 2 (e.g. test/Unit.Tests/Sub/ATest.cs::ATest)", "  ... and 2 more test projects"]
    # acknowledged by id or by file
    (tmp_path / ".auryn").mkdir()
    (tmp_path / ".auryn/tests.toml").write_text('unrecorded = ["test/Unit.Tests/*", "*::DTest"]\n')
    acked = test_collect.acknowledged_unrecorded(str(tmp_path))
    assert acked == ["test/Unit.Tests/*", "*::DTest"]
    text = test_collect.unrecorded_warning(str(tmp_path), ids, acked)
    assert text.splitlines()[0].startswith("1 tests in 1 test project(s)") and "test/Java: 1" in text
    assert test_collect.unrecorded_warning(str(tmp_path), ids, ["*"]) is None
    assert test_collect.unrecorded_warning(str(tmp_path), []) is None
    (tmp_path / ".auryn/tests.toml").write_text("unrecorded = [1]\n")
    with pytest.raises(ValueError, match="unrecorded"):
        test_collect.acknowledged_unrecorded(str(tmp_path))


def test_gradle_agents_survive_a_build_that_assigns_its_jvm_args():
    """A build that sets `jvmArgs = [...]` on its test tasks (Kafka's does) replaces whatever
    jvmArgs(...) added before it: the agents ride on a provider, which that doesn't touch, and
    failures are ignored again when the task runs."""
    init = test_collect._GRADLE_INIT % "'-javaagent:a.jar'"
    assert "jvmArgumentProviders.add(" in init
    assert "jvmArgs(" not in init
    first = init[init.index("doFirst {"):]
    first = first[:first.index("\n        }")]  # the doFirst block
    assert "ignoreFailures = true" in first


def test_a_module_without_a_build_file_of_its_own_is_the_folder_holding_src(tmp_path):
    """Kafka's root build.gradle configures every module; `raft/` has no build file. Its tests'
    classes are under raft/build, which is the module's, not the root's."""
    (tmp_path / "build.gradle").write_text("")
    test = tmp_path / "raft/src/test/java/org/x/FooTest.java"
    test.parent.mkdir(parents=True)
    test.write_text("")
    classes = tmp_path / "raft/build/classes/java/test"
    classes.mkdir(parents=True)
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(classes)], {str(test)}) == []
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [], {str(test)}) == ["raft"]


def test_a_package_named_src_is_not_a_module(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    test = tmp_path / "src/test/java/org/src/FooTest.java"
    test.parent.mkdir(parents=True)
    test.write_text("")
    classes = tmp_path / "target/test-classes"
    classes.mkdir(parents=True)
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(classes)], {str(test)}) == []


def test_test_sources_another_project_compiles_are_not_a_module(tmp_path):
    """A root project that compiles `shared/src/test/java` (srcDirs) into its own build/, and a
    package path shaped like a source root (`org/src/util/java`): the root's classes count."""
    (tmp_path / "build.gradle").write_text("")
    classes = tmp_path / "build/classes/java/test"
    classes.mkdir(parents=True)
    tests = [tmp_path / "shared/src/test/java/org/x/FooTest.java",
             tmp_path / "src/test/java/org/src/util/java/BarTest.java"]
    for t in tests:
        t.parent.mkdir(parents=True)
        t.write_text("")
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(classes)], set(map(str, tests))) == []


def test_a_test_is_found_by_its_own_class_file_whatever_the_layout(tmp_path):
    """A settings-only root whose app/ compiles ../shared/src/test/java: no folder above the test
    builds anything, but its class file is in app's classes."""
    test = tmp_path / "shared/src/test/java/org/x/FooTest.java"
    test.parent.mkdir(parents=True)
    test.write_text("package org.x;\nclass FooTest {}\n")
    classes = tmp_path / "app/build/classes/java/test"
    (classes / "org/x").mkdir(parents=True)
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(classes)], {str(test)}) == ["shared"]
    (classes / "org/x/FooTest.class").write_text("")
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(classes)], {str(test)}) == []


def test_a_test_file_is_found_by_the_types_it_declares_and_outside_tests_are_skipped(tmp_path):
    test = tmp_path / "shared/src/test/java/org/x/Specs.java"
    test.parent.mkdir(parents=True)
    test.write_text('package org.x;\n\n@Tag("unit-test") final class ParamTest {}\n')
    classes = tmp_path / "app/build/classes/java/test"
    (classes / "org/x").mkdir(parents=True)
    (classes / "org/x/ParamTest.class").write_text("")
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(classes)], {str(test)}) == []
    outside = tmp_path.parent / (tmp_path.name + "-other") / "src/test/java/YTest.java"
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [], {str(outside)}) == []
    deep = tmp_path / "raft/src/test/java/org/src/util/java/FooTest.java"
    deep.parent.mkdir(parents=True)
    deep.write_text("package org.src.util.java;\nclass FooTest {}\n")
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [], {str(deep)}) == ["raft"]


def test_unrelated_root_output_does_not_hide_a_module_built_elsewhere(tmp_path):
    (tmp_path / "build.gradle").write_text("")
    (tmp_path / "b").mkdir()
    (tmp_path / "b/build.gradle").write_text("")
    test = tmp_path / "b/src/test/java/org/x/FooTest.java"
    test.parent.mkdir(parents=True)
    test.write_text("package org.x;\nclass FooTest {}\n")
    root_out = tmp_path / "build/classes/java/main"
    root_out.mkdir(parents=True)
    assert test_collect._jvm_modules_without_classes(str(tmp_path), [str(root_out)], {str(test)}) == ["b"]


def test_the_type_scan_is_linear_on_many_imports():
    import time
    text = "".join(f"import a.b.C{i}\n" for i in range(5000)) + '@Suppress("UNUSED", "NAME")\nclass K\n'
    t0 = time.perf_counter()
    assert test_collect._JVM_TYPE.findall(text) == ["K"]
    assert time.perf_counter() - t0 < 0.5


def test_a_declaration_split_across_lines_or_with_a_dollar_is_found():
    assert test_collect._JVM_TYPE.findall("final class\n    ParamTest {}") == ["ParamTest"]
    assert test_collect._JVM_TYPE.findall("class Param$Test {}") == ["Param$Test"]



@pytest.mark.skipif(not (shutil.which("javac") and shutil.which("java")), reason="needs a JDK")
def test_jvm_classes_rewritten_after_compiling_are_read_from_the_bytes_they_ran_as(tmp_path):
    """A shadow jar's relocation rewrites a class (its references to `dep.Box` become `shaded.dep.Box`):
    its id no longer matches the compiled file. JaCoCo's dump of the bytes it ran as gives its lines,
    credited to the compiled source -- for the run's probes and for a method an exception left."""
    from auryn.core import junit_tools
    t = junit_tools.tools(dict(os.environ))
    # the JDK that runs them compiles them: a newer javac on PATH would write classes it can't load
    javac = Path(t.java).resolve().with_name("javac.exe" if os.name == "nt" else "javac")  # past a `java` link
    javac = str(javac) if javac.exists() else shutil.which("javac")
    foo = textwrap.dedent("""\
        package p;
        import {pkg}.Box;
        public class Foo {{
            public static int f(Box b) {{
                return b.v + 1;
            }}
            public static void main(String[] a) {{ System.exit(f(new Box()) == 2 ? 0 : 1); }}
        }}
        """)
    for name, pkg in (("build", "dep"), ("run", "shaded.dep")):
        src = tmp_path / f"{name}-src"
        _write(src, {"p/Foo.java": foo.format(pkg=pkg),
                     f"{pkg.replace('.', '/')}/Box.java": f"package {pkg};\npublic class Box {{ public int v = 1; }}\n"})
        subprocess.run([javac, "-d", str(tmp_path / name), *map(str, src.rglob("*.java"))], check=True)
    exec_, dump = tmp_path / "run.exec", tmp_path / "dump"
    subprocess.run([t.java, f"-javaagent:{t.jacoco_agent}=destfile={exec_},sessionid=T1,includes=p.*,"
                            f"classdumpdir={dump}", "-cp", str(tmp_path / "run"), "p.Foo"], check=True)
    (tmp_path / "run.events").write_text("P p/Foo.f(Lshaded/dep/Box;)I\tT2\n")
    build = tmp_path / "build"

    def analyze(with_dump):
        spec, out = tmp_path / "spec", tmp_path / "out.json"
        spec.write_text(f"classes {build}\nexec {exec_}\nevents {tmp_path / 'run.events'}\n"
                        + (f"dump {dump}\n" if with_dump else ""))
        subprocess.run([t.java, "-cp", os.pathsep.join(t.analyze_classpath), "auryn.junit.Analyze", str(spec),
                        str(out)], check=True)
        return json.loads(out.read_text())

    src = f"{build}!p/Foo.java"
    got = analyze(True)
    assert 5 in got["tests"]["T1"][src] and 7 in got["tests"]["T1"][src]
    assert got["tests"]["T2"] == {src: [5]}  # f's first line, found in the bytes it ran as
    assert got["unmatched"] == []
    without = analyze(False)  # no dump: nothing to read it from, and it says so
    assert without["unmatched"] == ["p/Foo"] and src not in without["tests"]["T1"]


def test_classes_compiled_from_test_resources_while_tests_run_are_data():
    """A test that compiles plugins from sources kept as resources (Kafka's TestPlugins) runs classes
    no build directory holds: they are test data, not project code whose coverage would be lost.
    The same class name with a source in the code too still counts."""
    sources = {"test/plugins/Aliased.java": ["connect/src/testFixtures/resources/test-plugins/a/test/plugins/Aliased.java"],
               "org/x/Foo.java": ["core/src/main/java/org/x/Foo.java"],
               "org/x/Both.java": ["m/src/test/resources/org/x/Both.java", "m/src/main/java/org/x/Both.java"]}
    assert test_collect._jvm_unread_project_classes(
        ["test/plugins/Aliased", "test/plugins/Aliased$1", "org/x/Foo", "org/x/Both"], sources) == ["org/x/Both", "org/x/Foo"]


def test_wanted_keeps_a_python_class_or_file_whole():
    """As the selection plugin keeps them: a Python class or file id, every test in it."""
    want = test_collect._wanted({"tests/test_a.py::TestX", "tests/test_b.py"})
    assert want("tests/test_a.py::TestX::test_m") and want("tests/test_a.py::TestX::test_n[1]")
    assert want("tests/test_b.py::TestY::test_m")
    assert not want("tests/test_a.py::TestXY::test_m") and not want("tests/test_a.py::test_x")
    assert test_collect._wanted({"tests/[unit]"})("tests/[unit]/test_a.py::test_x[1]")   # a folder
    assert test_collect._wanted({"tests\\core\\test_a.py::test_x"})("tests/core/test_a.py::test_x")
    assert not test_collect._wanted({"a/util"})("a/util::TestA")                      # a Go package: as before


# -- .NET (xUnit v3 on Microsoft.Testing.Platform): a test is its class ------------------------------
def test_csharp_types_name_nested_and_generic_classes_the_way_dotnet_does():
    from auryn.core import dotnet_tools
    src = textwrap.dedent('''\
        using X;
        namespace A.B;
        // class Commented {
        public class Outer<T> where T : class
        {
            string s = $"{(x ? "a" : "b")} {{ }}";
            string r = """ class Nope { """;
            char c = '{';
            public partial class Inner : Base, IFoo { void M() { if (a) { } } }
            record Point(int X, int Y);
        }
        public sealed class Second : Outer<int>.Inner { }
        ''')
    assert dotnet_tools.cs_types(src) == [("A.B.Outer`1", ["Outer`1"]), ("A.B.Outer`1+Inner", ["Outer`1", "Inner"]),
                                          ("A.B.Outer`1+Point", ["Outer`1", "Point"]), ("A.B.Second", ["Second"])]
    assert dotnet_tools.cs_types("namespace @event.Été;\npublic class ÉTests { int x = 1_000; }") == [
        ("event.Été.ÉTests", ["ÉTests"])]
    blocks = "namespace N1 { namespace N2 { class C { class D {} } } class E {} }"
    assert [n for n, _ in dotnet_tools.cs_types(blocks)] == ["N1.N2.C", "N1.N2.C+D", "N1.E"]


def test_a_dotnet_test_class_is_named_by_its_file_the_partial_part_named_after_it_first(tmp_path):
    from auryn.core import dotnet_tools
    _write(tmp_path, {"t/CtxTest.Services.cs": "namespace N;\npartial class CtxTest { }\n",
                      "t/CtxTest.cs": "namespace N;\npublic partial class CtxTest { public class Nested { } }\n",
                      "t/obj/Gen.cs": "namespace N;\nclass Gen { }\n"})
    index = dotnet_tools.source_index(str(tmp_path))
    assert dotnet_tools.test_id(index, "N.CtxTest") == "t/CtxTest.cs::CtxTest"
    assert dotnet_tools.test_id(index, "N.CtxTest+Nested") == "t/CtxTest.cs::CtxTest::Nested"
    assert dotnet_tools.test_id(index, "N.Gen") is None  # build output isn't source
    # two projects with a class of the same name: each its own project's
    _write(tmp_path, {"a/UnitTest1.cs": "namespace Tests;\nclass UnitTest1 { }\n",
                      "b/UnitTest1.cs": "namespace Tests;\nclass UnitTest1 { }\n"})
    index = dotnet_tools.source_index(str(tmp_path))
    assert dotnet_tools.test_id(index, "Tests.UnitTest1", "b") == "b/UnitTest1.cs::UnitTest1"
    assert dotnet_tools.test_id(index, "Tests.UnitTest1", "a") == "a/UnitTest1.cs::UnitTest1"
    assert dotnet_tools.test_id(index, "N.CtxTest", "b") == "t/CtxTest.cs::CtxTest"  # a linked file


def test_dotnet_listing_and_junit_report_by_class_and_method(tmp_path):
    from auryn.core import dotnet_tools
    listing = ("\n  N.ATest.One\n  N.ATest.Two(x: 1)\n  N.ATest.Two(x: 2)\n  N.Outer+Inner.Deep\n\n"
               "Test discovery summary: found 4 test(s)\n  duration: 1s\n")
    assert dotnet_tools.parse_listing(listing) == {"N.ATest": {"One", "Two"}, "N.Outer+Inner": {"Deep"}}
    # the summary's lines, wherever they come, colored or not
    assert dotnet_tools.parse_listing("  N.ATest.One\n  duration: 373ms\n\x1b[32mTest discovery summary\x1b[m\n"
                                      "  N.Late.Two\n") == {"N.ATest": {"One"}}
    assert dotnet_tools.parse_listing('  N.ATest.Check(v: "Test run summary")\n  N.BTest.Two\n') == {
        "N.ATest": {"Check"}, "N.BTest": {"Two"}}
    report = tmp_path / "junit.xml"
    report.write_text('<testsuites><testsuite name="t">'
                      '<testcase name="N.ATest.One" classname="N.ATest" time="0.5" />'
                      '<testcase name="N.ATest.Two(x: 1)" classname="N.ATest" time="0.25"><failure message="no" /></testcase>'
                      '<testcase name="N.ATest.Two(x: 2)" classname="N.ATest" time="0.25" />'
                      '<testcase name="N.ATest.Off" classname="N.ATest" time="0"><skipped /></testcase>'
                      '</testsuite></testsuites>')
    got = dotnet_tools.read_junit(str(report))
    assert (got.ran, got.failed, got.skipped, got.secs) == ({"One", "Two"}, {"Two"}, {"Off"}, 1.0)
    report.write_text('<testsuites><testsuite name="t"><testcase name="N.ATest.One"')  # cut short
    assert dotnet_tools.read_junit(str(report)) is None
    # rows per class: a query may take some rows of a theory, which the method sets can't show
    assert dotnet_tools.listing_rows("  N.ATest.One(x: 1)\n  N.ATest.One(x: 2)\n  N.BTest.Two\n  adds\n") == {
        "N.ATest": 2, "N.BTest": 1}
    # a test named otherwise (a DisplayName) has no class: set aside, the rest still parse
    unnamed: list[str] = []
    assert dotnet_tools.parse_listing("  N.ATest.One\n  adds two numbers\nTest discovery summary: found 2\n",
                                      unnamed) == {"N.ATest": {"One"}}
    assert unnamed == ["adds two numbers"]
    # ...and in a class's report, its outcome still counts (a skip leaves the class unmeasured)
    report.write_text('<testsuites><testsuite name="t"><testcase classname="N.ATest" name="N.ATest.One" time="0"/>'
                      '<testcase classname="N.ATest" name="adds two numbers" time="0"><skipped message="R"/>'
                      '</testcase></testsuite></testsuites>')
    got = dotnet_tools.read_junit(str(report))
    assert (got.ran, got.skipped) == ({"One"}, {dotnet_tools.UNNAMED + "adds two numbers"})


def test_dotnet_project_assemblies_are_the_applications_project_references(tmp_path):
    from auryn.core import dotnet_tools
    (tmp_path / "App.deps.json").write_text(json.dumps({
        "targets": {".NETCoreApp,Version=v8.0": {
            "App/1.0.0": {"runtime": {"App.dll": {}}},
            "Lib/1.0.0": {"runtime": {"lib/Lib.dll": {}}},
            "xunit.v3.core/4.0.1": {"runtime": {"lib/net8.0/xunit.v3.core.dll": {}}}}},
        "libraries": {"App/1.0.0": {"type": "project"}, "Lib/1.0.0": {"type": "project"},
                      "xunit.v3.core/4.0.1": {"type": "package"}}}))
    assert dotnet_tools.project_assemblies(str(tmp_path / "App.dll")) == {"App.dll", "Lib.dll"}
    assert dotnet_tools.project_assemblies(str(tmp_path / "Missing.dll")) == set()


def test_dotnet_runner_needs_its_projects(tmp_path):
    _write(tmp_path, {".auryn/tests.toml": '[[runner]]\nkind = "dotnet"\n'})
    with pytest.raises(ValueError, match="needs `projects`"):
        test_collect.runners(str(tmp_path))
    _write(tmp_path, {".auryn/tests.toml": '[[runner]]\nkind = "dotnet"\nprojects = ["test/*"]\nexclude = ["test/Slow"]\n',
                      "test/A/A.csproj": "<Project />", "test/Slow/Slow.csproj": "<Project />",
                      "test/B/B.fsproj": "<Project />"})
    r = test_collect.runners(str(tmp_path))[0]
    assert test_collect._dotnet_projects(str(tmp_path), r) == ["test/A/A.csproj", "test/B/B.fsproj"]


_DOTNET = {
    "Lib/Calc.cs": """\
namespace Demo;

public static class Calc
{
    public static int Add(int a, int b)
    {
        return a + b;
    }

    public static int Sub(int a, int b)
    {
        return a - b;
    }

    [System.Diagnostics.CodeAnalysis.ExcludeFromCodeCoverage]
    public static int Twice(int a)
    {
        return a * 2;
    }
}
""",
    "Tests/Tests.csproj": """\
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <RollForward>Major</RollForward>
    <OutputType>Exe</OutputType>
    <ImplicitUsings>enable</ImplicitUsings>
    <UseMicrosoftTestingPlatformRunner>true</UseMicrosoftTestingPlatformRunner>
    <TestingPlatformCommandLineArguments>--filter-not-trait category=failing --ignore-exit-code 8</TestingPlatformCommandLineArguments>
  </PropertyGroup>
  <ItemGroup>
    <Compile Include="../Lib/Calc.cs" Link="Calc.cs" />
    <PackageReference Include="xunit.v3.mtp-v2" Version="4.0.1" />
  </ItemGroup>
</Project>
""",
    "Tests/CalcTest.cs": """\
using Xunit;

namespace Demo.Tests;

public class AddTest
{
    [Fact]
    public void Adds() => Assert.Equal(3, Calc.Add(1, 2));

    [Fact]
    public void Doubles() => Assert.Equal(4, Calc.Twice(2));

    [Theory]
    [InlineData(1)]
    [InlineData(2)]
    public void AddsZero(int x) => Assert.Equal(x, Calc.Add(x, 0));
}

public class SubTest
{
    [Fact]
    public void Subtracts() => Assert.Equal(1, Calc.Sub(3, 2));

    [Fact]
    [Trait("category", "failing")]
    public void OnlyElsewhere() => Assert.Equal(0, Calc.Add(0, 0));
}

public class Outer
{
    public class Inner
    {
        [Fact]
        public void Breaks() => Assert.Equal(0, Calc.Sub(1, 2));
    }
}

public class Skipped
{
    [Fact(Skip = "not here")]
    public void Never() => Calc.Add(1, 1);
}

public class PartlyTest
{
    [Theory]
    [InlineData(1)]
    [InlineData(2, Skip = "not here")]
    public void Some(int x) => Assert.Equal(x, Calc.Add(x, 0));

    [Fact(Skip = "Issue#123")]
    public void Later() => Calc.Sub(1, 1);
}

public class DynamicTest
{
    [Fact]
    public void Runs() => Assert.Equal(2, Calc.Add(1, 1));

    [Fact]
    public void SometimesSkips()
    {
        Assert.Skip("Issue#123");
    }
}
""",
    ".auryn/tests.toml": '[[runner]]\nkind = "dotnet"\nprojects = ["Tests"]\njobs = 2\n',
}


@pytest.mark.skipif(not shutil.which("dotnet"), reason="needs the .NET SDK")
def test_dotnet_collect_records_each_test_class_alone(tmp_path):
    """Each class runs alone against instrumented assemblies: its coverage is what it ran, a class
    with a test filtered out or skipped at run time runs on every change, a failing one is marked; the
    build is left as it was."""
    proj = tmp_path / "proj"
    _write(proj, _DOTNET)
    restore = subprocess.run(["dotnet", "build", "Tests", "-nologo", "-v:q"], cwd=proj, capture_output=True, text=True)
    if restore.returncode != 0 and "NU1301" in restore.stdout + restore.stderr:
        pytest.skip("NuGet is unreachable")
    assert restore.returncode == 0, restore.stdout + restore.stderr
    dll = next((proj / "Tests" / "bin").rglob("Tests.dll"))
    before = dll.read_bytes()
    res = test_collect.collect(str(proj))
    assert res.errors == []
    t = "Tests/CalcTest.cs::"
    assert sorted(res.listed) == [t + "AddTest", t + "DynamicTest", t + "Outer::Inner", t + "PartlyTest", t + "Skipped",
                                  t + "SubTest"]
    assert {6, 7, 8} <= res.coverage[t + "AddTest"]["Lib/Calc.cs"]
    assert not {11, 12, 13} & res.coverage[t + "AddTest"]["Lib/Calc.cs"]
    assert 19 in res.coverage[t + "AddTest"]["Lib/Calc.cs"]  # [ExcludeFromCodeCoverage] is covered too
    assert {11, 12, 13} <= res.coverage[t + "Outer::Inner"]["Lib/Calc.cs"]
    assert res.failed == [t + "Outer::Inner"]
    # one filtered out here, one skipped at run time (with a reason a static Skip elsewhere gives too);
    # a class whose tests or cases a `Skip = "..."` skips everywhere is whole
    assert sorted(res.unmeasured) == [t + "DynamicTest", t + "SubTest"]
    assert {t + "PartlyTest", t + "Skipped", t + "AddTest"} <= set(res.measured)
    assert dll.read_bytes() == before  # the instrumented assembly was put back
    assert not list(dll.parent.glob("*.orig"))
    assert res.durations[t + "AddTest"] > 0.1 and res.durations[t + "AddTest"] != 1  # seconds, not a flag
    # a subset: only the classes asked for run, every class still listed
    res = test_collect.collect(str(proj), tests={t + "AddTest"})
    assert res.errors == [] and sorted(res.coverage) == [t + "AddTest"] and len(res.listed) == 6


@pytest.mark.skipif(not shutil.which("dotnet"), reason="needs the .NET SDK")
def test_dotnet_a_process_a_test_starts_from_another_application_is_measured(tmp_path):
    """A test that starts another application the repository builds (a server) as a process of its
    own: that application's assemblies are instrumented too, so what the process runs is the class's."""
    proj = tmp_path / "proj"
    files = {k: v for k, v in _DOTNET.items() if k in ("Lib/Calc.cs", ".auryn/tests.toml")}
    files["Tests/Tests.csproj"] = _DOTNET["Tests/Tests.csproj"]
    files["Server/Server.csproj"] = """\
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <RollForward>Major</RollForward>
    <OutputType>Exe</OutputType>
  </PropertyGroup>
  <ItemGroup>
    <Compile Include="../Lib/Calc.cs" Link="Calc.cs" />
  </ItemGroup>
</Project>
"""
    files["Server/Program.cs"] = "System.Console.WriteLine(Demo.Calc.Sub(3, 1));\n"
    files["Tests/StartsTest.cs"] = """\
using System.Diagnostics;
using Xunit;

namespace Demo.Tests;

public class StartsTest
{
    [Fact]
    public void ServerSubtracts()
    {
        var dir = System.AppContext.BaseDirectory;
        var server = System.IO.Path.GetFullPath(System.IO.Path.Combine(dir, "../../../../Server/bin/Debug/net8.0/Server.dll"));
        var p = Process.Start(new ProcessStartInfo("dotnet", $"\\"{server}\\"") { RedirectStandardOutput = true })!;
        var output = p.StandardOutput.ReadToEnd().Trim();
        p.WaitForExit();
        Assert.Equal("2", output);
    }
}
"""
    _write(proj, files)
    for target in ("Server", "Tests"):
        build = subprocess.run(["dotnet", "build", target, "-nologo", "-v:q"], cwd=proj, capture_output=True, text=True)
        if build.returncode != 0 and "NU1301" in build.stdout + build.stderr:
            pytest.skip("NuGet is unreachable")
        assert build.returncode == 0, build.stdout + build.stderr
    server = next((proj / "Server" / "bin").rglob("Server.dll"))
    before = server.read_bytes()
    res = test_collect.collect(str(proj))
    assert res.errors == []
    t = "Tests/StartsTest.cs::StartsTest"
    assert {11, 12, 13} <= res.coverage[t]["Lib/Calc.cs"]  # Sub, run by the server process only
    assert server.read_bytes() == before  # put back, as the test application's are
    # a server without its symbols would run unmeasured: the recording says so, as for a test project
    server.with_suffix(".pdb").unlink()
    res = test_collect.collect(str(proj))
    assert any("no debug symbols (.pdb) beside Server.dll" in e for e in res.errors), res.errors


def test_dotnet_instrumenting_keeps_the_originals_and_rewrites_identical_copies_once(tmp_path, monkeypatch):
    from auryn.core import dotnet_tools
    a, b, c = tmp_path / "x" / "Lib.dll", tmp_path / "y" / "Lib.dll", tmp_path / "y" / "Other.dll"
    for f, data in ((a, b"lib"), (b, b"lib"), (c, b"other")):
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(data)
        f.with_suffix(".pdb").write_bytes(data + b".pdb")
    calls = []

    def fake(cmd, **kw):  # dotnet-coverage instrument <file>: rewrites it and its symbols in place
        calls.append(cmd)
        for f in (cmd[-1], cmd[-1][:-4] + ".pdb"):
            shutil.copyfile(f, f + ".orig")  # as the real tool leaves them
            with open(f, "ab") as fh:
                fh.write(b"+probes")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(dotnet_tools.subprocess, "run", fake)
    backups = tmp_path / "bk"
    backups.mkdir()
    dotnet_tools.instrument("dotnet-coverage", [str(a), str(b), str(c)], str(backups), {})
    assert [cmd[-1] for cmd in calls] == [str(a), str(c)]  # b is a's copy: copied, not rewritten
    assert a.read_bytes() == b.read_bytes() == b"lib+probes" and c.read_bytes() == b"other+probes"
    assert b.with_suffix(".pdb").read_bytes() == b"lib.pdb+probes"  # the symbols match the copy
    dotnet_tools.restore(str(backups))
    assert (a.read_bytes(), b.read_bytes(), c.read_bytes()) == (b"lib", b"lib", b"other")
    assert [f.with_suffix(".pdb").read_bytes() for f in (a, b, c)] == [b"lib.pdb", b"lib.pdb", b"other.pdb"]
    assert not list(tmp_path.rglob("*.orig"))


def test_dotnet_instrumenting_refuses_assemblies_an_interrupted_recording_left(tmp_path):
    from auryn.core import dotnet_tools
    dll = tmp_path / "Lib.dll"
    dll.write_bytes(b"instrumented")
    (tmp_path / "Lib.dll.orig").write_bytes(b"lib")
    with pytest.raises(ValueError, match="interrupted recording"):
        dotnet_tools.instrument("dotnet-coverage", [str(dll)], str(tmp_path), {})
    assert (tmp_path / "Lib.dll.orig").read_bytes() == b"lib"


def test_dotnet_coverage_tool_on_path_wins(tmp_path, monkeypatch):
    from auryn.core import dotnet_tools
    exe = tmp_path / ("dotnet-coverage" + (".exe" if os.name == "nt" else ""))
    exe.write_text("")
    exe.chmod(0o755)
    same = lambda a, b: os.path.normcase(a) == os.path.normcase(b)  # noqa: E731  (Windows: `.EXE`)
    assert same(dotnet_tools.coverage_tool("dotnet", {"PATH": str(tmp_path)}), str(exe))
    monkeypatch.chdir(tmp_path.parent)
    rel = tmp_path.name  # a relative PATH entry: still absolute, for other working folders
    assert same(dotnet_tools.coverage_tool("dotnet", {"PATH": rel}), os.path.abspath(os.path.join(rel, exe.name)))


def test_a_resource_copy_of_a_class_does_not_compete_with_its_source(tmp_path):
    """Kafka's test plugins keep copies of real classes as resources: the class the build compiled
    is the real source's."""
    index = {"org/x/Conv.java": ["connect/runtime/src/main/java/org/x/Conv.java",
                                 "connect/runtime/src/testFixtures/resources/test-plugins/a/org/x/Conv.java"]}
    src = f"{tmp_path}/connect/runtime/build/classes/java/main!org/x/Conv.java"
    assert test_collect._jvm_source(src, index, str(tmp_path)) == "connect/runtime/src/main/java/org/x/Conv.java"
    assert test_collect._jvm_source("org/x/Conv.java", index) == "connect/runtime/src/main/java/org/x/Conv.java"
    index["org/x/Conv.java"].append("connect/runtime/src/test/java/org/x/Conv.java")  # the source set tells
    assert test_collect._jvm_source(src, index, str(tmp_path)) == "connect/runtime/src/main/java/org/x/Conv.java"


def test_the_source_set_a_class_was_compiled_for_picks_its_source(tmp_path):
    """Kafka keeps `SmokeTestUtil.java` in streams/src/testFixtures and in 23 upgrade-system-tests
    modules under streams/: compiled into streams/build/classes/java/testFixtures, it's the first."""
    rel = "org/x/Smoke.java"
    index = {rel: ["streams/src/testFixtures/java/org/x/Smoke.java",
                   *(f"streams/upgrade-system-tests-{n}/src/test/java/org/x/Smoke.java" for n in (22, 23, 40))]}
    src = f"{tmp_path}/streams/build/classes/java/testFixtures!{rel}"
    assert test_collect._jvm_source(src, index, str(tmp_path)) == "streams/src/testFixtures/java/org/x/Smoke.java"
    with pytest.raises(ValueError, match="could be any of"):  # two test source sets: still can't tell
        test_collect._jvm_source(f"{tmp_path}/streams/build/classes/java/test!{rel}", index, str(tmp_path))


def test_package_folders_name_neither_a_resource_folder_nor_a_source_set(tmp_path):
    """Only the folder a package path starts in says where a source is: a package `org.src.test.resources`
    or `org.src.main` is just a package."""
    rel = "org/src/test/resources/Foo.java"
    index = {rel: [f"a/src/main/java/{rel}", f"b/src/main/java/{rel}"]}
    src = f"{tmp_path}/a/build/classes/java/main!{rel}"
    assert test_collect._jvm_source(src, index, str(tmp_path)) == f"a/src/main/java/{rel}"
    rel = "org/src/main/Foo.java"
    index = {rel: [f"m/src/main/java/{rel}", f"m/src/test/java/{rel}"]}
    assert test_collect._jvm_source(f"{tmp_path}/m/build/classes/java/main!{rel}", index, str(tmp_path)) \
        == f"m/src/main/java/{rel}"
    assert test_collect._jvm_unread_project_classes(
        ["org/src/test/resources/Foo"], {"org/src/test/resources/Foo.java": ["a/src/main/java/org/src/test/resources/Foo.java"]}) \
        == ["org/src/test/resources/Foo"]
    # a Kotlin file in folders other than its package's, found by name alone
    index = {"*/Foo.kt": ["a/src/main/kotlin/src/test/resources/Foo.kt", "b/src/main/kotlin/Foo.kt"]}
    assert test_collect._jvm_source(f"{tmp_path}/a/build/classes/kotlin/main!*/Foo.kt", index, str(tmp_path)) \
        == "a/src/main/kotlin/src/test/resources/Foo.kt"
    # a file right where its package folder would be (`package resources;` in src/test/resources/):
    # the layout doesn't tell, so it counts as the project's
    assert test_collect._jvm_unread_project_classes(
        ["resources/Foo"], {"resources/Foo.java": ["m/src/test/resources/Foo.java"]}) == ["resources/Foo"]
    assert test_collect._jvm_unread_project_classes(
        ["org/x/Foo"], {"org/x/Foo.java": ["m/src/test/resources/plugins/org/x/Foo.java"]}) == []
    # a flat fixture: a resource file outside its package's folders
    assert test_collect._jvm_unread_project_classes(
        ["org/x/Foo"], {"org/x/Foo.java": ["m/src/test/resources/Foo.java"]}) == []
    # a `resources` folder below a Kotlin root is the package's, not a resource folder
    rel = "org/x/Foo.kt"
    index = {rel: [f"a/src/main/kotlin/src/test/resources/{rel}", f"b/src/main/kotlin/{rel}"]}
    assert test_collect._jvm_source(f"{tmp_path}/a/build/classes/kotlin/main!{rel}", index, str(tmp_path)) \
        == f"a/src/main/kotlin/src/test/resources/{rel}"


def test_a_custom_source_root_is_never_dropped_by_a_tie_break(tmp_path):
    """A source in a root of its own (`srcDirs = ['java']`) isn't known to be a resource copy or
    another source set's: it stays a candidate, and an ambiguity stays an error."""
    rel = "org/src/test/resources/Foo.java"
    index = {rel: [f"a/java/{rel}", f"b/src/main/java/{rel}"]}
    assert test_collect._jvm_source(f"{tmp_path}/a/build/classes/java/main!{rel}", index, str(tmp_path)) \
        == f"a/java/{rel}"
    rel = "org/x/Foo.java"
    index = {rel: [f"m/custom/{rel}", f"m/other/src/main/java/{rel}"]}
    with pytest.raises(ValueError, match="could be any of"):
        test_collect._jvm_source(f"{tmp_path}/m/build/classes/java/main!{rel}", index, str(tmp_path))


@pytest.mark.parametrize(("classdir", "source_set"), [
    ("m/build/classes/java/testFixtures", "testFixtures"), ("m/build/classes/kotlin/main/", "main"),
    ("m/target/classes", "main"), ("m/target/test-classes", "test"), ("target/classes", "main"),
    ("m/out/classes", None), ("m/build/custom", None)])
def test_the_source_set_comes_from_known_class_folders_only(classdir, source_set):
    """Maven's `target/classes` holds `src/main`, not a `src/classes`; an unknown layout names none."""
    assert test_collect._jvm_source_set(classdir) == source_set


def test_dotnet_static_skips_are_read_from_test_attributes(tmp_path):
    """`Skip = "..."` and [Ignore] skip a test everywhere, by class and what it inherits; a skip
    decided at run time doesn't count, nor does a reported reason other than the attribute's, a
    commented-out attribute, another class's method of the same name, or more skipped cases than
    the attribute skips."""
    _write(tmp_path, {"T/A.cs": r"""
namespace N;

public abstract class Base(int x)
{
    [Theory(Skip = "Issue#1"), MemberData(nameof(IsAsyncData))]
    public virtual Task Inherited(bool async) => Task.CompletedTask;

    [Fact(Skip = "Issue#1")]
    public virtual void Redeclared() { }
}

public class A(int x) : Base(x)
{
    [Fact(Skip = "Issue#1")]
    public void Off() { }

    [ConditionalTheory(Skip = @"Issue ""2"" [x]"), MemberData(nameof(IsAsyncData))]
    public async Task Verbatim(bool async) { }

    [Fact(Skip = "Issue#3\t")]
    public void Escaped() { }

    [Test, Ignore("flaky")]
    public void NUnitOff() { }

    [Fact(Skip = "Issue#1", SkipUnless = nameof(Supported))]
    public void Conditional() { }

    // [Fact(Skip = "Issue#1")]
    [Fact]
    public void Commented() { Assert.Skip("Issue#1"); }

    [Fact /* Skip = "Issue#1" */]
    public void InlineComment() { Assert.Skip("Issue#1"); }

    [Theory]
    [InlineData(1, Skip = "Issue#1")]
    [InlineData(2)]
    public void OneCase(int x) { if (x == 2) Assert.Skip("Issue#1"); }

    public override Task Inherited(bool async) => base.Inherited(async);

    [ConditionalFact]
    public override void Redeclared() { Assert.Skip("Issue#1"); }

    public class Inner
    {
        [Fact]
        public void Off() { Assert.Skip("Issue#1"); }
    }
}

public class B
{
    [Fact]
    public void Off() { Assert.Skip("Issue#1"); }
}

public partial class P : External.Base
{
    [Theory, MemberData(nameof(Rows), Skip = "Issue#1"), MemberData(nameof(More))]
    public void FromSources(int x) { if (x == 2) Assert.Skip("Issue#1"); }
}
""", "T/P.More.cs": """
namespace N;

public partial class P
{
    [Fact(Skip = "Issue#4")]
    public void InAnotherFile() { }
}
""", "T/Other.cs": """
namespace Other
{
    public class Base
    {
        [Fact(Skip = "same")]
        public virtual void Check() { }
    }
}
"""})
    static = dotnet_tools.StaticSkips(str(tmp_path))

    def excused(rid, **reasons):
        out = dotnet_tools.Outcomes(ran=set(), failed=set(), skipped=set(reasons), secs=0, reasons=reasons)
        return static.excused(rid, out)

    a = "T/A.cs::A"
    assert excused(a, Off={"Issue#1": 1}, Verbatim={'Issue "2" [x]': 2}, Escaped={"Issue#3": 1},
                   NUnitOff={"flaky": 1}, Inherited={"Issue#1": 2}) == {
        "Off", "Verbatim", "Escaped", "NUnitOff", "Inherited"}
    assert excused(a, Off={"another reason": 1}) == set()
    assert excused(a, Conditional={"Issue#1": 1}, Commented={"Issue#1": 1}, InlineComment={"Issue#1": 1}) == set()
    assert excused(a, OneCase={"Issue#1": 1}) == {"OneCase"}
    assert excused(a, OneCase={"Issue#1": 2}) == set()  # case 2 skipped at run time
    assert excused(a, Redeclared={"Issue#1": 1}) == set()  # its own attributes, without the Skip
    assert excused("T/A.cs::A::Inner", Off={"Issue#1": 1}) == set()
    assert excused("T/A.cs::B", Off={"Issue#1": 1}) == set()
    # a partial class's other file counts; a base of another namespace (another assembly's) doesn't
    assert excused("T/A.cs::P", InAnotherFile={"Issue#4": 1}, Check={"same": 1}) == {"InAnotherFile"}
    assert excused("T/A.cs::P", FromSources={"Issue#1": 3}) == set()  # a data source's skip: rows unknown


def test_dotnet_class_level_ignore_is_read_as_static_skip(tmp_path):
    """Class-level [Ignore] applies to every test method in the class and its partial parts; not to
    derived or nested classes (NUnit's and MSTest's [Ignore] aren't inherited), #if-guarded or
    unrelated classes."""
    _write(tmp_path, {"T/Ignored.cs": r"""
namespace N;

[Ignore("class reason")]
public class IgnoredSuite
{
    [Test]
    public void M1() { }

    [Test]
    public void M2() { }

    public class Inner
    {
        [Test]
        public void NotInherited() { }
    }
}

[TestFixture, Ignore]
public class IgnoredNoReason
{
    [Test]
    public void M() { }
}

[Ignore("base reason")]
public abstract class IgnoredBase
{
    [Test]
    public void FromBase() { }
}

public class DerivedFromIgnored : IgnoredBase
{
    [Test]
    public void Own() { }
}

public partial class PartialIgnored
{
    [Test]
    public void M() { }
}

#if SOME_FLAG
[Ignore("conditional")]
public class GuardedIgnored
{
    [Test]
    public void M() { }
}
#endif

public class NormalSuite
{
    [Test]
    public void M() { }
}
""", "T/PartialIgnored.Attr.cs": r"""
namespace N;

[Ignore("partial reason")]
public partial class PartialIgnored { }
"""})
    static = dotnet_tools.StaticSkips(str(tmp_path))

    def excused(rid, **reasons):
        out = dotnet_tools.Outcomes(ran=set(), failed=set(), skipped=set(reasons), secs=0, reasons=reasons)
        return static.excused(rid, out)

    assert excused("T/Ignored.cs::IgnoredSuite", M1={"class reason": 1}, M2={"class reason": 2}) == {"M1", "M2"}
    assert excused("T/Ignored.cs::IgnoredSuite", M1={"other reason": 1}) == set()
    assert excused("T/Ignored.cs::IgnoredSuite::Inner", NotInherited={"class reason": 1}) == set()
    assert excused("T/Ignored.cs::IgnoredNoReason", M={"": 1}) == {"M"}
    assert excused("T/Ignored.cs::IgnoredBase", FromBase={"base reason": 1}) == {"FromBase"}
    assert excused("T/Ignored.cs::DerivedFromIgnored", FromBase={"base reason": 1}, Own={"base reason": 1}) == set()
    assert excused("T/Ignored.cs::PartialIgnored", M={"partial reason": 1}) == {"M"}
    assert excused("T/Ignored.cs::GuardedIgnored", M={"conditional": 1}) == set()
    assert excused("T/Ignored.cs::NormalSuite", M={"class reason": 1}) == set()


def test_dotnet_class_level_skip_counts_only_a_sure_unconditional_ignore(tmp_path):
    """Only an [Ignore] skips a class: another attribute's `Skip` is metadata, and an `Until` date
    ends the skip. `record class` keeps its attributes."""
    _write(tmp_path, {"T/T.csproj": "", "T/A.cs": r"""
namespace N;

[Metadata(Skip = "offline")]
public class Tagged
{
    [Test]
    public void M() { }
}

[Ignore("later", Until = "2099-01-01")]
public class UntilSuite
{
    [Test]
    public void M() { }
}

[Ignore("record reason")]
public record class RecordSuite
{
    [Test]
    public void M() { }
}
"""})
    static = dotnet_tools.StaticSkips(str(tmp_path))

    def excused(rid, **reasons):
        out = dotnet_tools.Outcomes(ran=set(), failed=set(), skipped=set(reasons), secs=0, reasons=reasons)
        return static.excused(rid, out)

    assert excused("T/A.cs::Tagged", M={"offline": 1}) == set()
    assert excused("T/A.cs::UntilSuite", M={"later": 1}) == set()
    assert excused("T/A.cs::RecordSuite", M={"record reason": 1}) == {"M"}


def test_dotnet_static_skip_bases_bind_as_the_compiler_binds_them(tmp_path):
    """Another project's type of the same name, a sibling namespace's `using`, or a global base a
    namespace's own `using` hides lends no static skip; a theory's Skip covers its data sources."""
    _write(tmp_path, {"P1/P1.csproj": "<Project/>", "P1/A.cs": r"""
namespace N;

public class A
{
    [Fact(Skip = "same")]
    public void Check() { }
}
""", "P2/P2.csproj": "<Project/>", "P2/A.cs": r"""
namespace First
{
    using AStatic;
}

namespace N
{
    using ZRuntime;

    public class A : Base
    {
        [Theory(Skip = "Issue#1"), MemberData(nameof(Rows), Skip = "Issue#1")]
        public void Both(int x) { }
    }
}
""", "P2/Bases.cs": r"""
public class Base
{
    [Fact(Skip = "same")]
    public virtual void Check() { }
}

namespace AStatic
{
    public class Base
    {
        [Fact(Skip = "same")]
        public virtual void Check() { }
    }
}

namespace ZRuntime
{
    public class Base
    {
        [Fact]
        public virtual void Check() { Assert.Skip("same"); }
    }
}
"""})
    static = dotnet_tools.StaticSkips(str(tmp_path))
    out = dotnet_tools.Outcomes(ran=set(), failed=set(), skipped={"Check", "Both"}, secs=0,
                                reasons={"Check": {"same": 1}, "Both": {"Issue#1": 2}})
    assert static.excused("P2/A.cs::A", out) == {"Both"}
    assert static.excused("P1/A.cs::A", out) == {"Check"}


def test_dotnet_static_skips_left_unknown_when_the_sources_alone_cant_tell(tmp_path):
    """A base named through an alias, a `using` of a namespace nested in the class's, or a skip
    behind a preprocessor directive: not resolved, so nothing excused."""
    _write(tmp_path, {"P/P.csproj": "<Project/>", "P/Bases.cs": r"""
public class Base
{
    [Fact(Skip = "same")]
    public virtual void Check() { }
}

namespace Static
{
    public class Inner
    {
        [Fact(Skip = "same")]
        public virtual void Check() { }
    }
}
""", "P/A.cs": r"""
using Base = Runtime.Base;

public class Aliased : Base { }

namespace N
{
    namespace Sibling
    {
        using Static;
    }

    public class Nested : Inner { }

    public class Directive
    {
#if NET
        [Fact]
#else
        [Fact(Skip = "same")]
#endif
        public void Check() { }
    }
}
"""})
    static = dotnet_tools.StaticSkips(str(tmp_path))
    out = dotnet_tools.Outcomes(ran=set(), failed=set(), skipped={"Check"}, secs=0, reasons={"Check": {"same": 1}})
    assert static.excused("P/A.cs::Aliased", out) == set()
    assert static.excused("P/A.cs::Nested", out) == set()
    assert static.excused("P/A.cs::Directive", out) == set()


def test_dotnet_static_skip_usings_on_one_line_and_relative_to_their_namespace(tmp_path):
    """`namespace N { using Runtime; class A : Base {} }` imports Runtime; `using Support;` inside
    namespace N may name N.Support: either way the static global `Base` isn't the only candidate."""
    _write(tmp_path, {"P/P.csproj": "<Project/>", "P/Bases.cs": r"""
public class Base
{
    [Fact(Skip = "R")]
    public virtual void Check() { }
}
namespace Runtime { public class Base { [Fact] public virtual void Check() { Assert.Skip("R"); } } }
namespace N.Support { public class Base { [Fact] public virtual void Check() { Assert.Skip("R"); } } }
#if false
namespace Q { public class Base { [Fact(Skip = "R")] public virtual void Check() { } } }
#endif
""", "P/A.cs": "namespace M { using Runtime; public class A : Base { } }\n"
                 "namespace N { using Support; public class B : Base { } }\n"
                 "namespace Q { public class C : Base { } }\n"})
    static = dotnet_tools.StaticSkips(str(tmp_path))
    out = dotnet_tools.Outcomes(ran=set(), failed=set(), skipped={"Check"}, secs=0, reasons={"Check": {"R": 1}})
    assert static.excused("P/A.cs::A", out) == set()
    assert static.excused("P/A.cs::B", out) == set()
    assert static.excused("P/A.cs::C", out) == set()  # its base is in an `#if` region: maybe not compiled


@pytest.mark.skipif(not shutil.which("dotnet"), reason="needs the .NET SDK")
def test_dotnet_runner_query_lists_and_runs_only_the_tests_its_traits_match(tmp_path):
    """A runner with `query` (an xUnit query filter's traits) lists and runs what a CI job filtering
    by those traits would: a test it filters out isn't this runner's, so its class is whole here. With
    `framework`, a project that builds for several frameworks is built and run for that one."""
    proj = tmp_path / "proj"
    files = dict(_DOTNET)
    files[".auryn/tests.toml"] = ('[[runner]]\nkind = "dotnet"\nprojects = ["Tests"]\njobs = 2\n'
                                  'query = "[(category!=failing)]"\nframework = "net8.0"\n')
    # ...and a project that builds for two frameworks runs the one the runner names
    files["Tests/Tests.csproj"] = files["Tests/Tests.csproj"].replace(
        "<TargetFramework>net8.0</TargetFramework>", "<TargetFrameworks>net8.0;net9.0</TargetFrameworks>")
    # the query replaces the project's own trait filter (xUnit takes one or the other)
    files["Tests/Tests.csproj"] = files["Tests/Tests.csproj"].replace("--filter-not-trait category=failing ", "")
    # a class the query cuts in two, one test of which skips at run time
    files["Tests/SlicedTest.cs"] = """\
using Xunit;

namespace Demo.Tests;

public class SlicedTest
{
    [Fact]
    public void Runs() => Assert.Equal(1, Demo.Calc.Sub(3, 2));

    [Fact]
    public void Skips() { Assert.Skip("not here"); }

    [Fact]
    [Trait("category", "failing")]
    public void Elsewhere() => Assert.Equal(0, Demo.Calc.Add(0, 0));
}
"""
    _write(proj, files)
    build = subprocess.run(["dotnet", "build", "Tests", "-nologo", "-v:q"], cwd=proj, capture_output=True, text=True)
    if build.returncode != 0 and "NU1301" in build.stdout + build.stderr:
        pytest.skip("NuGet is unreachable")
    if build.returncode != 0 and "NETSDK1045" in build.stdout + build.stderr:
        pytest.skip("needs a .NET 9 SDK or later")
    assert build.returncode == 0, build.stdout + build.stderr
    t = "Tests/CalcTest.cs::"
    sliced = "Tests/SlicedTest.cs::SlicedTest"
    res = test_collect.collect(str(proj), tests={t + "SubTest", t + "Outer::Inner", t + "DynamicTest", sliced})
    assert res.errors == []
    assert t + "SubTest" in res.measured  # OnlyElsewhere (category=failing) isn't this runner's
    assert t + "SubTest" not in res.unrecorded
    # a skip in a class another runner runs the rest of: another's whole run can't clear it (a merge)
    assert sliced in res.unmeasured and sliced in res.unrecorded
    assert t + "DynamicTest" in res.unmeasured and t + "DynamicTest" not in res.unrecorded  # not cut in two
    assert {11, 12, 13} <= res.coverage[t + "SubTest"]["Lib/Calc.cs"]
    assert {11, 12, 13} <= res.coverage[t + "Outer::Inner"]["Lib/Calc.cs"]  # a nested class, by its query
    # a query that matches none of a project's tests: the platform exits 8 and the project has nothing to
    # run (one of a runner's many may be all filtered out); a runner that lists nothing at all still errs
    _write(proj, {".auryn/tests.toml": '[[runner]]\nkind = "dotnet"\nprojects = ["Tests"]\nframework = "net8.0"\n'
                                       'query = "[(category=nowhere)]"\n'})
    res = test_collect.collect(str(proj))
    assert res.errors == ["dotnet0: the runner lists no tests"]
    # a filter in the runner's own arguments would widen the class's query (xUnit ORs two queries)
    _write(proj, {".auryn/tests.toml": '[[runner]]\nkind = "dotnet"\nprojects = ["Tests"]\nframework = "net8.0"\n'
                                       'query = "[(category!=failing)]"\nargs = "--filter-query /[(x=y)]"\n'})
    res = test_collect.collect(str(proj))
    assert len(res.errors) == 1 and "can't go with the runner's `query`" in res.errors[0]
    with pytest.raises(ValueError, match="query"):
        _write(proj, {".auryn/tests.toml": '[[runner]]\nkind = "dotnet"\nprojects = ["Tests"]\nquery = "Suite=BVT"\n'})
        test_collect.runners(str(proj))


def test_dotnet_app_folders_any_project_any_depth_of_the_framework(tmp_path):
    """Every application's output folder below a project's bin/, of the framework its runtimeconfig names."""
    cfg = lambda tfm: '{"runtimeOptions": {"tfm": "%s"}}' % tfm
    for f, text in (("packages/Server/Server.csproj", ""), ("packages/Server/bin/Debug/net8.0/Server.runtimeconfig.json", cfg("net8.0")),
                    ("src/Svc/Svc.csproj", ""), ("src/Svc/bin/Release/net8.0/linux-x64/publish/Svc.runtimeconfig.json", cfg("net8.0")),
                    ("src/Svc/bin/Release/net9.0/Svc.runtimeconfig.json", cfg("net9.0")),
                    ("src/Flat/Flat.csproj", ""), ("src/Flat/bin/Debug/Flat.runtimeconfig.json", cfg("net8.0")),  # no framework folder
                    ("src/Lib/Lib.csproj", ""), ("src/Lib/bin/Debug/net8.0/Lib.dll", ""),
                    ("node_modules/X/X.csproj", ""), ("node_modules/X/bin/Debug/net8.0/X.runtimeconfig.json", cfg("net8.0"))):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text(text)
    rel = lambda fw: sorted(os.path.relpath(p, tmp_path).replace(os.sep, "/") for p in dotnet_tools.app_folders(str(tmp_path), fw))
    assert rel("net8.0") == ["packages/Server/bin/Debug/net8.0", "src/Flat/bin/Debug", "src/Svc/bin/Release/net8.0/linux-x64/publish"]
    assert len(rel(None)) == 4  # every framework; a library's folder (no runtimeconfig) is none
    assert rel("net9.0-windows") == ["src/Svc/bin/Release/net9.0"]  # its runtimeconfig names net9.0


def test_a_bug_failing_most_of_a_subset_is_a_result_not_the_wrong_environment():
    """A recording of the tests a push reaches: a bug the push brings fails most of them (19 of 34
    on Valkey), which isn't the wrong environment; all of them failing still is."""
    from types import SimpleNamespace

    def errors(subset, listed, failed):
        out = test_collect.Collected()
        test_collect._check_runs(SimpleNamespace(name="tcl", subset=subset, why=None), listed, failed, out)
        return out.errors

    assert errors(True, 34, 19) == []
    assert errors(True, 34, 34) and "34 of 34 tests failed" in errors(True, 34, 34)[0]
    assert errors(False, 34, 19)  # a whole recording mostly failing: still the environment
    assert errors(True, 8, 6) == [] and errors(False, 8, 6)  # few tests: more than 5 must fail



def test_junit_keys_and_module_ids_match_pytest_pre_and_post_92_in_bracketed_folders(tmp_path):
    nodeid = "tests/[one]/test_x.py::TestC::test_one[a::1]"
    assert test_collect._junit_key(nodeid) == ("tests.[one].test_x.TestC", "test_one[a::1]")
    assert test_collect._junit_keys(nodeid) == (
        ("tests.[one].test_x.TestC", "test_one[a::1]"),
        ("", "tests.[one]/test_x.py::TestC::test_one[a::1]"),
    )
    assert test_collect._junit_keys("tests/plain/test_x.py::test_one[1]") == (("tests.plain.test_x", "test_one[1]"),)

    _write(tmp_path, {"tests/[one]/test_x.py": "def test_one(): pass\n", "tests/[two]/test_x.py": "def test_two(): pass\n"})
    report = tmp_path / "junit.xml"
    report.write_text(
        '<testsuite tests="4">'
        '<testcase classname="tests.[one].test_x" name="test_one[1]" time="0.25"/>'
        '<testcase classname="tests.[one].test_x" name="test_skip[2]"><skipped message="s"/></testcase>'
        '<testcase classname="" name="tests.[two]/test_x.py::test_two[1]"><failure message="boom"/></testcase>'
        '<testcase classname="" name="tests.[two]/test_x.py::test_all_skip"><skipped message="s"/></testcase>'
        '</testsuite>'
    )
    assert test_collect._junit_failures(str(report), str(tmp_path)) == ["tests/[two]/test_x.py::test_two[1]"]
    assert test_collect._junit_skipped_cases(str(report), str(tmp_path)) == ["tests/[one]/test_x.py::test_skip[2]"]
    skipped, ran = test_collect._junit_skipped(str(report), str(tmp_path))
    assert skipped == ["tests/[one]/test_x.py::test_skip", "tests/[two]/test_x.py::test_all_skip"]
    assert ran == ["tests/[one]/test_x.py::test_one", "tests/[two]/test_x.py::test_two"]
    assert test_collect._family_times(
        ["tests/[one]/test_x.py::test_one[1]", "tests/[one]/test_x.py::test_one[2]"],
        {"tests/[one]/test_x.py::test_one[1]": 0.25, "tests/[one]/test_x.py::test_one[2]": 0.75},
    ) == {"tests/[one]/test_x.py::test_one": 1.0}


def test_pytest_collects_bracketed_folder_under_both_legacy_and_pytest_92_junit_names(tmp_path, monkeypatch):
    """Issue #1195: collecting tests in `tests/[one]/` succeeds whether pytest emits pre-9.2 mangled
    JUnit names or pytest >= 9.2 `(tests.[one].test_x, test_one[1])` names."""
    pytest.importorskip("pytest_cov")
    monkeypatch.setenv("AURYN_PROGRESS_EVERY", "0")
    _write(tmp_path, {
        "pytest.ini": "[pytest]\naddopts = --import-mode=importlib\n",
        "pkg/__init__.py": "",
        "pkg/lib.py": "def double(v):\n    return v * 2\n",
        "conftest.py": """\
            import os
            import re
            import _pytest.junitxml as jx

            def _mangle(address):
                if os.environ.get("SIMULATE_PYTEST_92_JUNIT") == "0":
                    path, bracket, params = address.partition("[")
                else:
                    i = address.find("::")
                    j = address.find("[", i + 2) if i >= 0 else -1
                    path, bracket, params = (address[:j], "[", address[j + 1:]) if j >= 0 else (address, "", "")
                names = path.split("::")
                names[0] = re.sub(r"\\.py$", "", names[0].replace("/", "."))
                names[-1] += bracket + params
                return names
            jx.mangle_test_address = _mangle
        """,
        "tests/[one]/test_x.py": """\
            import pytest
            from pkg.lib import double


            @pytest.mark.parametrize("x", [1, 2])
            def test_one(x):
                assert double(x) == x * 2


            def test_plain():
                assert double(3) == 6
        """,
    })
    for sim_92 in ("0", "1"):
        monkeypatch.setenv("SIMULATE_PYTEST_92_JUNIT", sim_92)
        runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
        out = test_collect.Collected()
        test_collect._pytest(str(tmp_path), runner, out, False, lambda m: None)
        assert out.errors == [], f"sim_92={sim_92}: {out.errors}"
        assert "tests/[one]/test_x.py::test_one[1]" in out.coverage
        assert "tests/[one]/test_x.py::test_one[2]" in out.coverage
        assert "tests/[one]/test_x.py::test_plain" in out.coverage
        assert "tests/[one]/test_x.py::test_one" in out.durations
        assert "tests/[one]/test_x.py::test_plain" in out.durations


def test_a_case_after_a_bracketed_folder_comes_off_as_its_test_s():
    """A test id's case is the `[...]` after its path: `tests/[one]/test_x.py::t[1]` is test
    `tests/[one]/test_x.py::t`, not `tests/` (a selection of `tests/` ran none of them), while a
    bare name's case may hold `::` and brackets."""
    from auryn.core import test_impact

    strip = lambda rid: test_impact._PARAMS.sub("", rid)  # noqa: E731
    assert strip("tests/[one]/test_x.py::test_one[1]") == "tests/[one]/test_x.py::test_one"
    assert strip("tests/x[1]y/test_x.py::C::m[t::u[v]]") == "tests/x[1]y/test_x.py::C::m"
    assert strip("tests/[one]/test_x.py::test_plain") == "tests/[one]/test_x.py::test_plain"
    assert strip("a/test_x.py::test_ip[ff::aa:1::2]") == "a/test_x.py::test_ip"
    assert strip("test_x[t::u[v]]") == "test_x" and strip("test_x[1]") == "test_x"
    assert strip("test_x[a]::b]") == "test_x" and strip("adds[a::b[c]]") == "adds"
    assert strip("tests/[one/test_x.py::t[1]") == "tests/[one/test_x.py::t"
    # a command runner's path-less id is timed under the key the graph keeps it by
    assert test_collect._family_times(["adds[a::b[c]]"], {"adds[a::b[c]]": 0.5}) == {"adds": 0.5}
    assert test_impact._case_of("tests/[one]/test_x.py::test_one[a::b]") == "a::b"


def test_a_failure_in_a_dotted_bracketed_folder_is_read_from_pytest_92s_report(tmp_path):
    """pytest 9.2 names `tests/[one.two]/test_x.py::test_a` `tests.[one.two].test_x`: the `.` in the
    folder's brackets is no module separator, so the failure is still found (not dropped)."""
    _write(tmp_path, {"tests/[one.two]/test_x.py": "def test_a(): assert 0\n"})
    report = tmp_path / "junit.xml"
    report.write_text('<testsuite tests="1"><testcase classname="tests.[one.two].test_x" name="test_a">'
                      '<failure message="boom"/></testcase></testsuite>')
    assert test_collect._junit_failures(str(report), str(tmp_path)) == ["tests/[one.two]/test_x.py::test_a"]
    assert test_collect._split_classname("tests.one].test_x") == ["tests", "one]", "test_x"]
    assert test_collect._split_classname("tests.[a.[b.c]].x.C") == ["tests", "[a.[b.c]]", "x", "C"]
