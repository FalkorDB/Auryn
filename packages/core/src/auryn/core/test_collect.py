"""Collect per-test coverage: run every test a repository's runners list, each test on its own (or,
for pytest, one run that records every test apart), and return what each test executed and which
tests failed -- the input of `test_impact.ingest_coverage`.

Meant for the job that runs the full suite on the main branch, in the environment the tests
normally run in. Runners come from `.auryn/tests.toml` when the repository has one, else they are
detected from build files:

  * pytest -- a pytest configuration (`pytest.toml`, `pytest.ini`, `[tool.pytest]` or
    `[tool.pytest.ini_options]` in pyproject.toml, `[tool:pytest]`, tox's `[pytest]`) or a top-level
    `conftest.py`: one run with `--cov-context=test`;
  * go -- every `go.mod` (a module): each package's test binary is built once with coverage, then
    each test runs alone (`-test.run '^Name$'`), in parallel. A process the test starts from its own
    test binary (a TestMain that runs main()) writes its coverage to $GOCOVERDIR as it exits, and
    that counts as the test's; one it kills first leaves the test unrecorded, and so does a `go`
    command it starts that builds or runs code (`go test`, `go run`, ...). A skipped test is
    unmeasured;
  * cargo -- a `Cargo.toml` that is not part of an enclosing workspace: test binaries are built
    once with `-C instrument-coverage` (in their own target folder), each test runs alone
    (`--exact`), and its profile is exported as LCOV;
  * jest / vitest -- a `package.json` that depends on Jest or Vitest (or a `jest.config.*` /
    `vitest.config.*` beside one), not inside another one's folder. A test is a test file, by its
    path: Jest runs the suite once and a reporter takes each file's coverage; Vitest runs each file
    alone. The project's own binary runs (`node_modules/.bin`), so install the dependencies first;
  * maven / gradle -- a `pom.xml`, or a `settings.gradle(.kts)` / `build.gradle(.kts)`, not inside
    another one's folder: the build's `test` task runs once, its JUnit Platform tests (JUnit 5,
    Kotlin, Spock, ...) recording each test method's coverage apart. JaCoCo's agent and a listener
    of Auryn's join the test JVM as Java agents (junit_tools), so the build needs no change. A test
    is `path::Class::method` (`path::Outer::Inner::method` for a nested class); every invocation
    of a parameterized test counts as its method.

`.auryn/tests.toml`, when present, lists the runners instead (detection is off):

    [[runner]]
    name = "flow"            # any name
    kind = "command"         # pytest | go | cargo | jest | vitest | maven | gradle | command
    root = "tests/flow"      # folder it runs in, from the repository root
    list = "python -m RLTest --list"           # prints one test id per line (command only)
    run = "./run_one.sh {id} {coverage_out}"   # runs one test, writes its coverage file
    format = "lcov"          # what run writes: lcov | cobertura | go
    jobs = 4                 # tests at a time (default: CPU count)
    timeout = 600            # seconds per test
    env = { FOO = "1" }

`kind = "pytest" | "go" | "cargo" | "jest" | "vitest" | "maven" | "gradle"` entries take `root`,
`jobs`, `timeout`, `env`, and `command` to replace the tool (`"uv run python"`, `"cargo +1.85"`,
`"npx jest"`, `"./mvnw -Pci"`, `"./gradlew -p app"`).
"""

from __future__ import annotations

import contextlib
import fnmatch
import glob
import functools
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from auryn.core import (auryn_select, child_coverage, coverage_reader, dotnet_tools, junit_tools, object_cache, source_compile,
                        test_impact)

CONFIG = os.path.join(".auryn", "tests.toml")
_SKIP_DIRS = {".git", "node_modules", "target", "vendor", ".venv", "venv", "__pycache__", "build", "dist", ".tox"}


@dataclass
class Runner:
    name: str
    kind: str                       # pytest | go | cargo | jest | vitest | maven | gradle | command
    root: str                       # repository-relative folder ("" for the root)
    command: str | None = None      # replaces the tool: python / go / cargo
    list: str | None = None         # command runners: prints the test ids
    run: str | None = None          # command runners: runs {id}, writes {coverage_out}
    format: str = "lcov"
    jobs: int = 0
    timeout: int = 600
    env: dict[str, str] = field(default_factory=dict)
    why: str = ""                   # what detected it
    want: object = field(default=lambda rid: True, repr=False)  # which listed tests to run
    subset: bool = False            # only some tests run (`want`): listing none of them is fine
    tests: set[str] | None = field(default=None, repr=False)  # the ids `want` keeps, for a subset run
    # (`lambda: []`, not `list`: the field `list` above shadows the builtin in this class body)
    projects: list[str] = field(default_factory=lambda: [])  # dotnet runners: the test projects (globs)
    exclude: list[str] = field(default_factory=lambda: [])   # ... and those left out (globs)
    args: str | None = None         # dotnet runners: more arguments for each test application
    build: bool = True              # dotnet runners: build the projects first
    # dotnet runners: the trait part of an xUnit v3 query filter (`[(Suite=BVT)&(Provider=None)]`): the
    # runner lists and runs only the tests it matches, as a CI job filtering by trait does
    query: str | None = None
    # dotnet runners: the target framework to build and run, for test projects that build for several
    # (`<TargetFrameworks>net10.0;net11.0</TargetFrameworks>`): `dotnet build -f` / `dotnet test -f`
    framework: str | None = None

    def describe(self) -> str:
        where = self.root or "."
        return f"{self.name} ({self.kind}) in {where}" + (f" -- {self.why}" if self.why else "")


@dataclass
class Collected:
    coverage: dict[str, dict[str, set[int]]] = field(default_factory=dict)  # runner id -> {path: lines}
    failed: list[str] = field(default_factory=list)
    listed: list[str] = field(default_factory=list)   # every test the runners list
    errors: list[str] = field(default_factory=list)   # what went wrong, per runner
    commands: list[str] = field(default_factory=list)  # what ran (or, dry, would run)
    everywhere: dict[str, set[int]] = field(default_factory=dict)  # {path: lines} every test depends on
    skipped: list[str] = field(default_factory=list)  # listed but not run (removed meanwhile): coverage partial
    # runner ids (without a parameter case) of tests every case of which was skipped: what they test
    # never ran, so no change can be told to need them -- each runs on every pull request until a
    # recording sees it run (a test skipped here, for a platform or a missing dependency, may run
    # in a test job that has them)
    unmeasured: list[str] = field(default_factory=list)
    # runner ids (without a parameter case) of tests a case of which ran (passed, failed, or an
    # expected failure that ran): a mark `unmeasured` left by an earlier recording goes, coverage
    # context or not
    measured: list[str] = field(default_factory=list)
    # runner id (without a parameter case: `t.py::test_x`) -> the seconds its passing run took, every
    # listed case of it added up, where the runner measures it (pytest's junit report, Jest's and
    # Vitest's per-file results, one process per test: go, cargo, command). Absent: unknown (JVM
    # runners; a case failed, skipped or unmeasured): never a share of a total. See `_family_times`.
    durations: dict[str, float] = field(default_factory=dict)
    # runner ids (a parameter case's own) of tests that started a process whose coverage wasn't
    # recorded (child_coverage): what they run there is unknown, so each runs on every change until
    # a recording measures it whole
    unrecorded: list[str] = field(default_factory=list)
    # runner ids (a parameter case's own) of cases skipped at run time, a test some cases of which
    # ran: a case that ran code before it skipped has coverage, yet what it tests never ran
    skipped_cases: list[str] = field(default_factory=list)
    # ... and of the cases that passed: one another runner passed is not skipped (`skipped_cases`)
    passed_cases: set[str] = field(default_factory=set)
    # what `durations` is computed from (`_record_times`), by runner: the ids it ran, by its listing
    # (one per run: an id run in two binaries twice), and each passing run's time, by the id the run
    # recorded. Kept so that shards' recordings merge into the times one run would give (#1232)
    timing: dict[str, tuple[list[str], list[tuple[str, float]]]] = field(default_factory=dict)
    # the part of `everywhere` that is fixture code every listed test used (an autouse session
    # fixture), not import-time code: in a shard, every test of the shard -- the suite's, only if
    # every shard's tests used it too (#1232)
    fixture_everywhere: dict[str, set[int]] = field(default_factory=dict)
    # by runner run, the repository files its coverage measured and no line of which ran: coverage.py
    # reports a file of its `source` (`--cov=.`) no test executed, with no line (#1240); a per-test
    # report (LCOV, Cobertura, Go, istanbul, Microsoft XML) has it with every count 0 in every test's
    # report (`_Untested`). A runner whose coverage tells no such file (JUnit Platform), or one a test
    # of which skipped part of itself or wrote no report, has an empty set (a failed test with a
    # report counts: it runs on every change until it passes, #1398).
    untested_files: dict[str, set[str]] = field(default_factory=dict)
    # the repository files a line of which ran (raw: a child's function header too), any runner's
    ran_files: set[str] = field(default_factory=set)
    # the functions seen to keep their result on the object they are read from (object_cache.read);
    # None: a runner's run couldn't tell
    per_object: dict[tuple[str, int], set[tuple[str, int]] | None] | None = field(default_factory=dict)


class _Untested:
    """The files a runner's per-test reports tell no test ran: every test's report measured the file
    (an instrumented line of it, hit or not), and none ran a line of it. Only when the run is whole:
    a test that skipped part of itself or wrote no report leaves the set empty -- what it would have
    run is unknown, and nothing runs it on every change. A test that failed (it stopped part way)
    and wrote a report doesn't (`failed`): `tests-for` selects it on every change until a recording
    sees it pass ("failed last run"), so a change it would have run can't slip past it (#1398). A
    file some report lacks may run there unmeasured (another binary, a module that test never
    loaded): not in the set. `add` each test's `files` (as `test_impact.read_coverage_file` fills
    them), or None for a test with no report."""

    def __init__(self) -> None:
        self.common: set[str] | None = None
        self.ran: set[str] = set()
        self.whole = True

    def add(self, files: dict[str, bool] | None, ok: bool = True, failed: bool = False) -> None:
        """`ok`: the test ran whole (passed, nothing of it skipped). `failed`: it is recorded failed
        (`Collected.failed`) with nothing of it skipped -- with a report, the set stays whole."""
        if files is None or not (ok or failed):
            self.whole = False
        for f, ran in (files or {}).items():
            if ran:
                self.ran.add(f)
        if files is not None:
            self.common = set(files) if self.common is None else self.common & set(files)

    def files(self) -> set[str]:
        return (self.common or set()) - self.ran if self.whole else set()

    def into(self, out: Collected, r: Runner, root: str = "") -> None:
        out.ran_files.update(_prefix(root, p) for p in self.ran)
        out.untested_files.setdefault(r.name, set()).update(_prefix(root, p) for p in self.files())


def untested_everywhere(c: Collected) -> set[str]:
    """The files every runner run measured and ran no line of (`Collected.untested_files`): a file
    one of them didn't measure may run there unseen (a runner rooted elsewhere importing it, another
    language's test starting it as a script)."""
    sets = list(c.untested_files.values())
    return set.intersection(*map(set, sets)) if sets else set()


def _family_times(listed: list[str], measured) -> dict[str, float]:
    """Each test's time, as `Collected.durations` holds it: by its id without a parameter case, the
    sum of its cases' times -- only when as many of its cases were measured as were listed. (By
    count: a case id built from an object's repr can differ from the listing to the run.) A family
    with a case that failed, was skipped or ran unmeasured gets none: its time would be too short.
    `measured`: {id: seconds}, or (id, seconds) pairs when one id runs more than once (a Rust test
    module built into a library and a binary): each run is counted.)"""
    want: dict[str, int] = defaultdict(int)
    for rid in listed:
        want[test_impact._PARAMS.sub("", rid)] += 1  # (as the graph keys durations: a command's id has no path)
    got: dict[str, list[float]] = defaultdict(list)
    for rid, secs in (measured.items() if isinstance(measured, dict) else measured):
        got[test_impact._PARAMS.sub("", rid)].append(secs)
    return {bare: sum(ts) for bare, ts in got.items() if len(ts) == want.get(bare)}


def _record_times(out: Collected, runner: str, ran: list[str], measured) -> None:
    """A runner's times into `out`: `durations` by `_family_times`, and what it was computed from."""
    pairs = list(measured.items() if isinstance(measured, dict) else measured)
    out.durations.update(_family_times(ran, pairs))
    runs, times = out.timing.setdefault(runner, ([], []))
    runs += ran
    times += pairs


def _tail(text: str, lines: int = 25) -> str:
    """A failed command's error output, short enough to log: its first error lines (the cause,
    which a long build prints early) and its last lines."""
    ls = [ln.rstrip() for ln in (text or "").strip().splitlines() if ln.strip()]
    tail = ls[-lines:]
    errs = [ln for ln in ls[:-lines] if re.search(r"\berror\b|panicked|fatal|not found", ln, re.I)][:10]
    return "\n    " + "\n    ".join(errs + (["..."] if errs else []) + tail)


# -- detection ---------------------------------------------------------------------------------

def _globs(value, i: int, key: str = "always") -> list[str]:
    """A runner's `always`, `docs` or `tests`: patterns (fnmatch) as a list, or one as a string."""
    value = [value] if isinstance(value, str) else value
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        what = {"tests": "test-file patterns", "projects": "project-file patterns",
                "exclude": "project-file patterns"}.get(key, "test-id patterns")
        raise ValueError(f"{CONFIG}: runner {i}: `{key}` is a list of {what}")
    return value


def runner_patterns(text: str, key: str) -> list[str]:
    """Every runner's patterns under `key`, from the text of a `.auryn/tests.toml`: `always`
    (tests every selection adds), `docs` (tests that check the documentation written in the
    code: added when a change touches a docstring or a comment) or `tests` (the files that are a
    runner's tests, for one whose test ids are files: a new or changed one runs itself). A malformed file or pattern raises
    ValueError: a safety rule is never dropped silently."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{CONFIG}: {e}") from e
    return [p for i, r in enumerate(data.get("runner", [])) for p in _globs(r.get(key, []), i, key)]


def always_patterns(text: str) -> list[str]:
    """Every runner's `always` patterns (see runner_patterns)."""
    return runner_patterns(text, "always")


def acknowledged_unrecorded(repo_root: str) -> list[str]:
    """`.auryn/tests.toml`'s top-level `unrecorded`: patterns (fnmatch, on a test's runner id or its
    file) of the tests no runner lists on purpose -- a project only another CI job runs. They only
    silence `unrecorded_warning`: `tests-for` still selects them on every change."""
    cfg = os.path.join(repo_root, CONFIG)
    if not os.path.exists(cfg):
        return []
    with open(cfg, "rb") as f:
        try:
            value = tomllib.load(f).get("unrecorded", [])
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"{CONFIG}: {e}") from e
    value = [value] if isinstance(value, str) else value
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{CONFIG}: `unrecorded` is a list of test-id or file patterns")
    return value


# the files that make a folder a project of tests (its build), nearest first
_PROJECT_FILES = ("pom.xml", "build.gradle", "build.gradle.kts", "build.sbt", "build.xml", "package.json",
                  "pyproject.toml", "setup.py", "Cargo.toml", "go.mod")
_PROJECT_SUFFIXES = (".csproj", ".fsproj", ".vbproj")


def project_folder(repo_root: str, path: str) -> str:
    """The test project a repository file is in: the nearest folder above it holding a build file
    (a `.csproj`, a `pom.xml`, ...) below the repository root, else its top folder ("." for a file
    at the root)."""
    parts = path.split("/")[:-1]
    for n in range(len(parts), 0, -1):
        folder = "/".join(parts[:n])
        try:
            names = os.listdir(os.path.join(repo_root, folder))
        except OSError:
            continue
        if any(x in _PROJECT_FILES or x.endswith(_PROJECT_SUFFIXES) for x in names):
            return folder
    return parts[0] if parts else "."


def unrecorded_warning(repo_root: str, ids: list[str], acknowledged: list[str] = (), examples: int = 5) -> str | None:
    """The recording's warning about the test classes no runner listed (`ids`,
    test_impact.update_never_listed_tests), less those `acknowledged` matches by id or file: how many,
    by test project (`project_folder`), with examples. None: nothing to say."""
    def acked(rid: str) -> bool:
        where = rid.split("::", 1)[0]
        return any(fnmatch.fnmatch(rid, p) or fnmatch.fnmatch(where, p) for p in acknowledged)
    shown = [r for r in ids if not acked(r)]
    if not shown:
        return None
    by_project: dict[str, list[str]] = defaultdict(list)
    folders: dict[str, str] = {}  # a file's folder -> its project: each folder looked at once
    for rid in shown:
        where = rid.split("::", 1)[0]
        here = posixpath.dirname(where)
        if here not in folders:
            folders[here] = project_folder(repo_root, where)
        by_project[folders[here]].append(rid)
    order = sorted(by_project, key=lambda f: (-len(by_project[f]), f))
    lines = [f"{len(shown)} tests in {len(by_project)} test project(s) no runner lists: nothing records them, "
             f"so `tests-for` selects every one on every change. Add them to a runner in {CONFIG} (check its "
             "`exclude`), or acknowledge the ones another job runs (`unrecorded = [patterns]`)"]
    for folder in order[:examples]:
        tids = by_project[folder]
        lines.append(f"  {folder}: {len(tids)} (e.g. {tids[0]})")
    if len(order) > examples:
        lines.append(f"  ... and {len(order) - examples} more test projects")
    return "\n".join(lines)


def runners(repo_root: str) -> list[Runner]:
    """The repository's runners: `.auryn/tests.toml` if it has one, else detected."""
    cfg = os.path.join(repo_root, CONFIG)
    if os.path.exists(cfg):
        with open(cfg, "rb") as f:
            data = tomllib.load(f)
        out = []
        for i, r in enumerate(data.get("runner", [])):
            kind = r.get("kind", "command")
            if kind not in ("pytest", "go", "cargo", "jest", "vitest", "maven", "gradle", "command", "dotnet"):
                raise ValueError(f"{CONFIG}: runner {i}: unknown kind {kind!r}")
            if kind == "command" and not (r.get("list") and r.get("run")):
                raise ValueError(f"{CONFIG}: runner {i}: a command runner needs `list` and `run`")
            if kind == "dotnet" and not r.get("projects"):
                raise ValueError(f"{CONFIG}: runner {i}: a dotnet runner needs `projects`, its test projects")
            out.append(Runner(name=r.get("name", f"{kind}{i}"), kind=kind, root=r.get("root", "").strip("/"),
                              command=r.get("command"), list=r.get("list"), run=r.get("run"),
                              format=r.get("format", "lcov"), jobs=int(r.get("jobs", 0)),
                              timeout=int(r.get("timeout", 600)), env=dict(r.get("env", {})),
                              projects=_globs(r.get("projects", []), i, "projects") if r.get("projects") else [],
                              exclude=_globs(r.get("exclude", []), i, "exclude") if r.get("exclude") else [],
                              args=r.get("args"), build=bool(r.get("build", True)),
                              query=_query(r.get("query"), i),
                              framework=str(r["framework"]).strip() if r.get("framework") else None,
                              why=CONFIG))
        return out
    return detect(repo_root)


def _query(value, i: int) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    if not (value.startswith("[") and value.endswith("]")):
        raise ValueError(f"{CONFIG}: runner {i}: `query` is the trait part of an xUnit query filter, in "
                         f"brackets: [(Suite=BVT)&(Provider=None)]")
    return value


def _class_query(cls: str, traits: str) -> str:
    """An xUnit v3 query filter for one class (`Ns.Outer+Inner`) and `traits`:
    /assembly/namespace/class/<traits>."""
    outer, plus, nested = cls.partition("+")
    ns, _, name = outer.rpartition(".")
    return f"/*/{ns or '*'}/{name}{plus}{nested}/{traits}"


def _walk(repo_root: str):
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
        rel = os.path.relpath(dirpath, repo_root).replace(os.sep, "/")
        yield ("" if rel == "." else rel), set(filenames)


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


# pytest 9 reads its native TOML table, [tool.pytest], as well as [tool.pytest.ini_options]
_PYPROJECT_PYTEST = re.compile(r"^\[tool\.pytest(?:\.ini_options)?\][ \t]*(?:#.*)?$", re.M)


def _pytest_config(dirpath: str, files: set[str]) -> str | None:
    for name in ("pytest.toml", ".pytest.toml", "pytest.ini"):   # pytest 9 adds the .toml files
        if name in files:
            return name
    if "pyproject.toml" in files:
        m = _PYPROJECT_PYTEST.search(_read(os.path.join(dirpath, "pyproject.toml")))
        if m:
            return f"{m.group(0).split('#')[0].strip()} in pyproject.toml"
    for name, marker in (("setup.cfg", "[tool:pytest]"), ("tox.ini", "[pytest]")):
        if name in files and marker in _read(os.path.join(dirpath, name)):
            return f"{marker} in {name}"
    return None


def detect(repo_root: str) -> list[Runner]:
    """Runners found from build files. A pytest configuration nested under another one belongs to
    it (pytest's rootdir); a Cargo package inside a workspace belongs to the workspace."""
    found: list[Runner] = []
    py_roots: list[str] = []
    cargo_roots: list[str] = []
    js_roots: list[str] = []
    jvm_roots: list[str] = []
    for rel, files in _walk(repo_root):
        here = os.path.join(repo_root, rel)
        under = lambda roots: any(rel == r or rel.startswith(r + "/") or r == "" for r in roots)  # noqa: E731
        why = _pytest_config(here, files) or ("conftest.py" if "conftest.py" in files and rel == "" else None)
        if why and not under(py_roots):
            py_roots.append(rel)
            found.append(Runner(name="pytest" + (f":{rel}" if rel else ""), kind="pytest", root=rel, why=why))
        if "go.mod" in files:
            found.append(Runner(name="go" + (f":{rel}" if rel else ""), kind="go", root=rel, why="go.mod"))
        js = _js_runner(here, files) if "package.json" in files and not under(js_roots) else None
        if js:
            js_roots.append(rel)
            found.append(Runner(name=js[0] + (f":{rel}" if rel else ""), kind=js[0], root=rel, why=js[1]))
        jvm = _jvm_build(files) if not under(jvm_roots) else None
        if jvm:
            jvm_roots.append(rel)
            found.append(Runner(name=jvm[0] + (f":{rel}" if rel else ""), kind=jvm[0], root=rel, why=jvm[1]))
        if "Cargo.toml" in files and not under(cargo_roots):
            cargo_roots.append(rel)
            found.append(Runner(name="cargo" + (f":{rel}" if rel else ""), kind="cargo", root=rel,
                                why="Cargo.toml" + (" (workspace)" if "[workspace]" in _read(
                                    os.path.join(here, "Cargo.toml")) else "")))
    return found


def _jvm_tool(cwd: str, gradle: bool, path: str | None, windows: bool = os.name == "nt") -> list[str]:
    """The build tool to run: the project's wrapper, or `gradle` / `mvn` found on `path` (the
    runner's own PATH, as the build will run with it). On Windows the wrapper is gradlew.bat /
    mvnw.cmd and `mvn` is mvn.cmd, which a bare name doesn't start: which() finds it."""
    names = (["gradlew.bat"] if gradle else ["mvnw.cmd"]) if windows else []
    names.append("gradlew" if gradle else "mvnw")
    wrapper = next((os.path.join(cwd, n) for n in names if os.path.exists(os.path.join(cwd, n))), None)
    name = "gradle" if gradle else "mvn"
    if path:  # a relative entry is relative to where the build runs, not to the collector
        path = os.pathsep.join(os.path.join(cwd, d) if d and not os.path.isabs(d) else d
                               for d in path.split(os.pathsep))
    return [wrapper] if wrapper else [shutil.which(name, path=path) or name]


def _jvm_build(files: set[str]) -> tuple[str, str] | None:
    """("gradle" | "maven", why) for the folder of a build; a Gradle wrapper wins over a pom beside it."""
    gradle = sorted(files & {"settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts"})
    if gradle and ("gradlew" in files or "gradlew.bat" in files or "pom.xml" not in files):
        return "gradle", gradle[0]
    if "pom.xml" in files:
        return "maven", "pom.xml"
    return None


def _js_runner(dirpath: str, files: set[str]) -> tuple[str, str] | None:
    """("vitest" | "jest", why) for a package.json folder whose tests one of them runs."""
    try:
        pkg = json.loads(_read(os.path.join(dirpath, "package.json")) or "{}")
    except ValueError:
        return None
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})} if isinstance(pkg, dict) else {}
    for kind in ("vitest", "jest"):
        conf = sorted(f for f in files if re.fullmatch(rf"{kind}\.config\.[cm]?[jt]s|{kind}\.config\.json", f))
        if kind in deps:
            return kind, f"package.json depends on {kind}"
        if conf:
            return kind, conf[0]
        if kind == "jest" and isinstance(pkg, dict) and "jest" in pkg:
            return kind, "package.json has a jest section"
    return None


# -- running -----------------------------------------------------------------------------------
def _env(r: Runner, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment the project's tests run in: ours without Auryn's own settings. A pinned
    graph, a home or a backend set for this job ($AURYN_GRAPH, $AURYN_HOME, ...) belong to the
    job, not to the tests -- a project that tests Auryn-aware code would see them and behave
    unlike its own CI. A runner's `env` (.auryn/tests.toml) may still set any of them.
    A recording this one runs inside (a test of Auryn's, recorded by Auryn) left its folder on
    $PYTHONPATH: its sitecustomize would hook every process here, reading this run's settings."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AURYN_")}
    outer = {os.path.realpath(os.path.dirname(os.environ[k])) for k in (source_compile.OUT, "AURYN_COV_CHILD_OUT")
             if os.environ.get(k)}
    if outer and env.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.pathsep.join(p for p in env["PYTHONPATH"].split(os.pathsep)
                                            if not p or os.path.realpath(p) not in outer)
    env.update(r.env)
    env.update(extra or {})
    return env


# Every command `_sh` has running, and whether the collector was interrupted: commands run in a
# process group of their own, which a terminal's Ctrl-C does not reach, and several run at once in
# worker threads (go / cargo / command runners), which an interrupt in the main thread does not
# reach either -- `_interruptible` stops them all.
_running: set[subprocess.Popen] = set()
_running_lock = threading.RLock()  # reentrant: the SIGINT handler may run on a thread holding it
_stopping = threading.Event()


def _sh(cmd: list[str] | str, cwd: str, env: dict, timeout: int | None = None,
        pass_fds: tuple[int, ...] = (), executable: str | None = None) -> subprocess.CompletedProcess:
    """Run `cmd` to the end; its output read from files, not pipes. A process the command leaves
    running (a server or a worker pool a test started) keeps any pipe it inherited open, and
    reading a pipe to its end would wait for that process too -- for ever, if it never exits.
    The command runs in a process group of its own, killed with whatever it left behind once the
    command ends, runs out of time or the collector is interrupted. (Native Windows has no process
    groups: there the command's process tree is killed on a timeout or an interrupt, and what a
    command that ended by itself left running is not.)"""
    if _stopping.is_set():
        raise KeyboardInterrupt
    with tempfile.TemporaryFile("w+", errors="replace") as out, tempfile.TemporaryFile("w+", errors="replace") as err:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                text=True, shell=isinstance(cmd, str), pass_fds=pass_fds,
                                executable=executable, start_new_session=os.name != "nt")
        try:  # from here on the command is ours to stop, an interrupt included
            with _running_lock:
                _running.add(proc)
            if _stopping.is_set():  # interrupted while it started: the handler may have missed it
                _kill_group(proc, tree=True)
            code = proc.wait(timeout=timeout)
        except BaseException:  # out of time, or interrupted
            _kill_group(proc, tree=True)
            proc.wait()
            raise
        finally:
            _kill_group(proc)  # what a finished command left running -- while still registered,
            with _running_lock:  # so an interrupt landing here stops it too
                _running.discard(proc)
        if _stopping.is_set():  # killed by `_interruptible`: not a result
            raise KeyboardInterrupt
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(cmd, code, out.read(), err.read())


def _kill_group(proc: subprocess.Popen, tree: bool = False) -> None:
    if os.name == "nt":
        if tree and proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # the group is gone already
        pass


@contextlib.contextmanager
def _interruptible():
    """On Ctrl-C (SIGINT, also what a CI cancel sends first), stop every command still running and
    refuse new ones, before the worker threads are waited for; then interrupt as usual."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)

    def stop(signum, frame):
        _stopping.set()
        with _running_lock:
            for proc in list(_running):
                _kill_group(proc, tree=True)
        raise KeyboardInterrupt

    _stopping.clear()
    signal.signal(signal.SIGINT, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous if previous is not None else signal.default_int_handler)
        # once interrupted it stays so: the worker threads still finishing must see it


def _tool(r: Runner, default: str) -> list[str]:
    return shlex.split(r.command) if r.command else [default]


def _prefix(root: str, rid: str) -> str:
    """A runner-folder-relative id or path -> repository-relative (`.::TestX`, a Go package at
    the module's root, becomes `<root>::TestX`)."""
    if not root:
        return rid
    if rid == "." or rid.startswith(".::"):
        return root + rid[1:]
    return f"{root}/{rid}"


def _rebase(cov: dict[str, dict[str, set[int]]], root: str) -> dict[str, dict[str, set[int]]]:
    """Coverage read relative to a runner's folder -> repository-relative ids and paths."""
    if not root:
        return cov
    return {_prefix(root, t): {_prefix(root, p) if not p.startswith("../") else os.path.normpath(
        os.path.join(root, p)).replace(os.sep, "/"): ls for p, ls in files.items()} for t, files in cov.items()}


def _every() -> float:
    """Seconds between progress lines ($AURYN_PROGRESS_EVERY, default 30)."""
    try:
        return max(0.0, float(os.environ.get("AURYN_PROGRESS_EVERY", "30")))
    except ValueError:
        return 30.0


def _duration(secs: float) -> str:
    m, s = divmod(int(secs), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


class _Progress:
    """A line every _every() seconds while tests run: how many of how many, time so far, time left
    at the rate so far. A recording of the whole suite takes minutes; CI logs stream these."""

    def __init__(self, total: int, log, what: str = "tests"):
        self.total, self.log, self.done, self.what = total, log, 0, what
        self.start = self.last = time.monotonic()
        self.lock = threading.Lock()

    def tick(self) -> None:
        with self.lock:
            self.done += 1
            now = time.monotonic()
            if now - self.last < _every() or self.done >= self.total:
                return
            self.last = now
            self.log(progress_line(self.done, self.total, now - self.start, self.what))


def progress_line(done: int, total: int, elapsed: float, what: str = "tests") -> str:
    left = elapsed / done * (total - done) if done else 0
    step = "coverage" if what in ("tests", "test classes") else "building"
    return (f"  {step}: {done:,} of {total:,} {what} ({100 * done // max(total, 1)}%), "
            f"{_duration(elapsed)} so far, about {_duration(left)} left")


def _parallel(fn, items: list, jobs: int, log=None, what: str = "tests") -> list:
    progress = _Progress(len(items), log, what) if log else None

    def run(item):
        try:
            return fn(item)
        finally:
            if progress:
                progress.tick()

    with ThreadPoolExecutor(max_workers=jobs or os.cpu_count() or 4) as pool:
        return list(pool.map(run, items))


# A runner id without its parameter case: the selection plugin's rule (`tests/[one]/test_x.py::test_x[1]`)
_bare_id = auryn_select.bare


def _wanted(tests: set[str] | None):
    """A filter on repository-relative runner ids: all of them (tests None), or those in `tests`,
    a parametrized id (`f.py::test_x[1]`) matching its bare form (`f.py::test_x`), and a Python
    file (`f.py`, which `tests-for` names when it can't tell its tests' ids), class (`f.py::TestX`)
    or folder every Python test in it, as the selection plugin keeps them."""
    if tests is None:
        return lambda rid: True
    bare = {_bare_id(t) for t in tests}
    # Python ids (`/` for a Windows `\`), and folders: matched as the plugin does. Other runners'
    # ids match exactly or by their case only (a Go package doesn't select its tests).
    py: set[str] = set()
    for t in tests:
        n = auryn_select.normalize(t)
        path = n.split("::", 1)[0]
        if path.endswith(".py") or ("::" not in n and "/" in n):
            py |= {n, _bare_id(n)}

    def want(rid: str) -> bool:
        if rid in tests or _bare_id(rid) in bare:
            return True
        return bool(py) and rid.split("::", 1)[0].endswith(".py") and auryn_select.keeps(py, rid)
    return want


def collect(repo_root: str, only: list[str] | None = None, dry_run: bool = False, jobs: int = 0,
            log=lambda msg: None, tests: set[str] | None = None) -> Collected:
    """Run every runner (or the `only` ones, by name) and gather each test's coverage. With `tests`
    (repository-relative runner ids), each runner still lists all its tests but runs only those:
    the coverage of every other test stays as recorded."""
    _static_skips.cache_clear()  # a recording reads the sources as they are now, once
    with _interruptible():
        return _collect(repo_root, only, dry_run, jobs, log, tests)


def _collect(repo_root, only, dry_run, jobs, log, tests) -> Collected:
    repo_root = os.path.abspath(repo_root)
    out = Collected()
    for r in runners(repo_root):
        if only and r.name not in only:
            continue
        r.want = _wanted(tests)
        r.subset = tests is not None
        r.tests = tests
        if jobs:
            r.jobs = jobs
        log(f"{r.describe()}")
        start = len(out.commands)
        out.untested_files.setdefault(r.name, set())  # what it tells untested, if anything (its runner adds)
        try:
            {"pytest": _pytest, "go": _go, "cargo": _cargo, "jest": _jest, "vitest": _vitest,
             "maven": _jvm, "gradle": _jvm, "command": _command, "dotnet": _dotnet}[r.kind](repo_root, r, out, dry_run, log)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            out.errors.append(f"{r.name}: {e}")
        if dry_run:
            for cmd in out.commands[start:]:
                log(f"  $ {cmd}")
    if not dry_run and not out.listed and not out.errors:
        out.errors.append("no runner lists any test")
    return out


def _check_runs(r: Runner, listed: int, failed: int, out: Collected) -> None:
    """A runner that listed nothing, or whose tests mostly failed (of a subset run: nearly all), ran
    in the wrong environment: its coverage would be wrong, so it is an error, not a result."""
    if listed == 0 and r.subset:
        return  # none of the tests asked for is this runner's
    if listed == 0:
        if r.why == CONFIG:  # a detected folder with no tests is normal; a configured runner is not
            out.errors.append(f"{r.name}: the runner lists no tests")
    elif failed > max(5, listed * 9 // 10 if r.subset else listed // 2):
        # a subset is the tests a change reaches: a bug in it can fail most of them, so there only
        # nearly all failing points to the environment
        out.errors.append(f"{r.name}: {failed} of {listed} tests failed -- is this the environment the tests run in?")


# Loaded with `-p auryn_progress` into the pytest run, whose output is captured: writes a progress
# line every $AURYN_PROGRESS_EVERY seconds straight to Auryn's stderr ($AURYN_PROGRESS_FD).
_PROGRESS_PLUGIN = """\
import os, time
import pytest
_fd = int(os.environ["AURYN_PROGRESS_FD"])
_every = float(os.environ.get("AURYN_PROGRESS_EVERY", "30"))
_s = {"total": 0, "done": 0, "start": time.monotonic(), "last": time.monotonic()}
def _d(x):
    m, s = divmod(int(x), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"
def pytest_configure(config):
    _s["worker"] = hasattr(config, "workerinput")  # an xdist worker: the controller reports
def pytest_collection_finish(session):
    if session.items:
        _s["total"] = len(session.items)
    _s["start"] = _s["last"] = time.monotonic()
@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node, ids):  # the controller collects nothing itself
    _s["total"] = len(ids)
def pytest_runtest_logfinish(nodeid, location):
    if _s.get("worker"):
        return
    _s["done"] += 1
    now, done, total = time.monotonic(), _s["done"], _s["total"]
    if now - _s["last"] < _every or done >= total:
        return
    _s["last"] = now
    el = now - _s["start"]
    left = el / done * (total - done)
    os.write(_fd, (f"  coverage: {done:,} of {total:,} tests ({100 * done // max(total, 1)}%), "
                   f"{_d(el)} so far, about {_d(left)} left\\n").encode())
"""


# Loaded with `-p auryn_imports` into a `--collect-only` run of its own: while pytest imports a test
# module, coverage records under the context `<module>|import`, and the modules first imported then
# are listed in $AURYN_IMPORTS_OUT.<pid>. test_impact.read_pytest_json uses it to give a test
# module's import-time lines to its tests rather than to every test. Not in the test run itself:
# switching contexts while an xdist worker collects corrupts the worker's coverage data.
_IMPORTS_PLUGIN = """\
import json, os, sys
import pytest
def _cov(config):  # pytest-cov's own Coverage, as its context plugin switches it (in xdist workers too)
    ctl = getattr(config.pluginmanager.getplugin("_cov"), "cov_controller", None)
    return ctl.cov if ctl is not None and getattr(ctl, "started", False) else None
@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    cov = _cov(collector.config) if isinstance(collector, pytest.Module) else None
    if cov is None:
        yield
        return
    before = set(sys.modules)
    cov.switch_context(collector.nodeid + "|import")
    try:
        yield
    finally:
        cov.switch_context("")
        new = [os.path.realpath(f) for f in (getattr(sys.modules.get(n), "__file__", None)
                                             for n in set(sys.modules) - before) if f]
        if new:
            with open(os.environ["AURYN_IMPORTS_OUT"] + "." + str(os.getpid()), "a") as fh:
                fh.write(json.dumps({"module": collector.nodeid, "new": new}) + "\\n")
"""


# Loaded with `-p auryn_fixtures` into the test run: a fixture wider than a test (class, module,
# package or session scope -- `setup_class`, `setup_module` and unittest's `setUpClass` are such
# fixtures too) sets up once, inside the first test that needs it, and tears down inside the last.
# Its setup and teardown run under a context of their own, `<that test>|fixture-<pid>-<n>`, and
# $AURYN_FIXTURES_OUT.<pid> lists every test that used that instance of the fixture, for
# test_impact.read_pytest_json to credit its lines to all of them: the fixtures the test resolved
# (`item._request._fixture_defs`, through other fixtures too; else, its setup having failed, the
# closure `item.fixturenames`), the one each overriding fixture overrides when it asks for its own
# name, and the fixtures one asked for at run time (`request.getfixturevalue`) as it set up. Without
# that file the context is read as the first test's own, as before.
_FIXTURES_PLUGIN = """\
import itertools, json, os
import pytest
import auryn_childcov
_s = {"phase": None, "item": None, "stack": [], "active": {}, "users": {}, "deps": {}, "n": itertools.count()}
def _cov(config):  # the Coverage pytest-cov switches per test (`--cov-context=test`), while started
    ctx = config.pluginmanager.getplugin("_cov_contexts")
    if ctx is None:
        return None
    ctl = getattr(ctx, "cov_controller", None)  # pytest-cov 7; before, the plugin held the Coverage
    if ctl is None:
        ctl = getattr(config.pluginmanager.getplugin("_cov"), "cov_controller", None)
        cov = getattr(ctx, "cov", None)
    else:
        cov = getattr(ctl, "cov", None)
    return cov if ctl is None or getattr(ctl, "started", True) else None
def _switch(config, context):
    cov = _cov(config)
    if cov is not None and context:
        auryn_childcov.under(context)  # a child process started now records under it
        try:
            cov.switch_context(context)
        except Exception:  # coverage stopped already (session teardown): nothing to record
            pass
def _back(config):
    _switch(config, _s["stack"][-1] if _s["stack"] else _s["phase"])
def _phase(item, when):  # the context pytest-cov switches to for each phase of a test
    _s["item"], _s["phase"] = item.nodeid, item.nodeid + "|" + when
    auryn_childcov.under(_s["phase"])
@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    _phase(item, "setup")
    exc = (yield).excinfo
    # a setup that failed (a fixture raising, or cached as raised) got only part of its fixtures; so
    # did one a fixture skipped, unlike one a mark skipped before any fixture set up
    _s["partial"] = exc is not None and (not isinstance(exc[1], pytest.skip.Exception) or _in_fixture(exc[2]))
def _in_fixture(tb):
    while tb is not None:
        name = tb.tb_frame.f_code.co_filename.replace(os.sep, "/")
        if name.endswith("/_pytest/fixtures.py"):
            return True
        tb = tb.tb_next
    return False
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    _phase(item, "run")
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item):  # before any fixture tears down: those of the test are all up
    _phase(item, "teardown")
    _use(item)
@pytest.hookimpl(hookwrapper=True, trylast=True)
def pytest_runtest_logfinish(nodeid, location):
    yield
    _s["item"] = _s["phase"] = None
    auryn_childcov.between()
def _defs(item):  # the fixtures the test got (a test skipped by a mark got none), else its closure
    used = None if _s.get("partial") else getattr(getattr(item, "_request", None), "_fixture_defs", None)
    by_name = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", None) or {}
    if isinstance(used, dict):
        todo = list(used.values())
    else:
        todo = [by_name[n][-1] for n in getattr(item, "fixturenames", ()) if by_name.get(n)]
    seen = []
    for d in todo:
        while d is not None:
            seen.append(d)
            # one asking for its own name gets the fixture it overrides, one level up
            defs = list(by_name.get(d.argname, ())) if d.argname in getattr(d, "argnames", ()) else []
            i = next((k for k, x in enumerate(defs) if x is d), 0)
            d = defs[i - 1] if i > 0 else None
    return seen
def _use(item):
    active = _s["active"]
    if not active:
        return
    for d in _defs(item):
        ctx = active.get(id(d))
        if ctx is not None:
            _s["users"][ctx][1].add(item.nodeid)
@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef, request):
    # the request's scope: `parametrize(..., indirect=True, scope="module")` shares a function fixture
    if getattr(request, "scope", fixturedef.scope) == "function" or _s["item"] is None or _cov(request.config) is None:
        yield
        return
    config = request.config
    ctx = "%s|fixture-%d-%d" % (_s["item"], os.getpid(), next(_s["n"]))
    key = id(fixturedef)
    def end():  # runs last of the fixture's finalizers: after its own teardown
        if _s["active"].get(key) == ctx:
            del _s["active"][key]
        if _s["stack"] and _s["stack"][-1] == ctx:
            _s["stack"].pop()
            _back(config)
    fixturedef.addfinalizer(end)
    get = getattr(request, "getfixturevalue", None)
    if get is not None:
        def getfixturevalue(argname):  # asked for at run time, set up now or before: a dependency too
            value = get(argname)
            try:
                dep = _s["active"].get(id(request._get_active_fixturedef(argname)))
            except Exception:
                dep = None
            if dep is not None and dep != ctx:
                _s["deps"].setdefault(ctx, set()).add(dep)
            return value
        request.getfixturevalue = getfixturevalue
    if _s["stack"]:  # asked for while another fixture sets up: each of its users uses this one too
        _s["deps"].setdefault(_s["stack"][-1], set()).add(ctx)
    _s["stack"].append(ctx)
    _switch(config, ctx)
    try:
        yield
    finally:
        _s["stack"].pop()
        _back(config)
    _s["active"][key] = ctx
    _s["users"][ctx] = ("%s::%s" % (fixturedef.baseid, fixturedef.argname), {_s["item"]})
    def begin():  # runs first: the teardown the fixture's own code does comes under its context
        _s["stack"].append(ctx)
        _switch(config, ctx)
    fixturedef.addfinalizer(begin)
def pytest_unconfigure(config):
    if not _s["users"]:
        return
    users, grew = _s["users"], True
    while grew:
        grew = False
        for parent, children in _s["deps"].items():
            for child in children:
                if parent in users and child in users and not users[parent][1] <= users[child][1]:
                    users[child][1].update(users[parent][1])
                    grew = True
    with open(os.environ["AURYN_FIXTURES_OUT"] + "." + str(os.getpid()), "a") as fh:
        for ctx, (fixture, tests) in _s["users"].items():
            fh.write(json.dumps({"ctx": ctx, "fixture": fixture, "tests": sorted(tests)}) + "\\n")
"""


# Loaded with `-p auryn_children` into the test run, beside `auryn_childcov.py` (child_coverage) and a
# `sitecustomize.py` that measures every Python the tests start under the test that started it.
_CHILDREN_PLUGIN = """\
import pytest
import auryn_childcov
def pytest_configure(config):
    auryn_childcov.setup(config)
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    auryn_childcov.arm()
def pytest_unconfigure(config):
    auryn_childcov.write_started()
"""

# On $PYTHONPATH for the test run and every process it starts: runs the sitecustomize it hides (an
# environment's own), then, in a process a test started, measures it (child_coverage.child_main).
_SITECUSTOMIZE = """\
import os, sys
def _auryn():
    here = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    ours = sys.modules.pop("sitecustomize", None)
    hidden = [(i, p) for i, p in enumerate(sys.path) if os.path.realpath(os.path.abspath(p or os.curdir)) == here]
    for i, _ in reversed(hidden):
        del sys.path[i]
    try:
        import sitecustomize  # noqa: F401
    except ImportError as e:
        if getattr(e, "name", None) != "sitecustomize":
            raise
        sys.modules["sitecustomize"] = ours
    finally:
        for i, p in hidden:
            sys.path.insert(i, p)
    if os.environ.get("AURYN_COMPILED_OUT"):  # what a test compiles from source (source_compile)
        try:
            import auryn_srccompile
            auryn_srccompile.setup()
        except Exception:
            pass
    if os.environ.get("AURYN_COV_CHILD"):
        try:
            import auryn_childcov
            auryn_childcov.child_main()
        except Exception:
            pass
_auryn()
del _auryn
"""


def _child_records(prefix: str) -> tuple[dict[tuple[str, int], int], dict[tuple[str, int], int]]:
    """The children plugin's files -> ({(context, pid): children that pid started under it},
    {(context, pid): children of that pid that saved their coverage under it})."""
    started: dict[tuple[str, int], int] = defaultdict(int)
    saved: dict[tuple[str, int], int] = defaultdict(int)
    folder, base = os.path.split(prefix)
    for f in os.listdir(folder):
        if not f.startswith(base + "."):
            continue
        with open(os.path.join(folder, f)) as fh:
            for line in fh:
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    rec = json.loads(line)
                    key = (rec["ctx"], int(rec["by"]))
                    if "started" in rec:
                        started[key] += int(rec["started"])
                    else:
                        saved[key] += 1
    return started, saved


def _unrecorded_children(started: dict[tuple[str, int], int], saved: dict[tuple[str, int], int],
                         fixtures: dict[str, tuple[str, set[str]]], combined: bool = True) -> set[str]:
    """The tests (pytest node ids) that started a Python process whose coverage didn't come back:
    under a context of the test, fewer children of some process saved their coverage than it
    started -- matched by the process that started them, so a Python started through a shell
    (counted by no one) can't stand in for a lost one. A shared fixture's context is each of its
    users'. Not `combined` (the children's data couldn't be folded into the run's): every test that
    started one. `saved` is read before the children's data is combined (a child saves its data,
    then says so): a child saving later, past the run, has its data left out, and counts as lost."""
    out: set[str] = set()
    for (ctx, by), n in started.items():
        if not combined or saved.get((ctx, by), 0) < n:
            out |= {ctx.rsplit("|", 1)[0]} | (fixtures[ctx][1] if ctx in fixtures else set())
    return out


def _combine_children(py: list[str], cwd: str, env: dict, data: str, timeout: int | None, log) -> bool:
    """Fold into the run's data file the child processes' parallel data files pytest-cov left
    (it combines those written before it ends; a child may outlive it). False if that failed."""
    folder, base = os.path.split(data)
    left = sorted(os.path.join(folder, f) for f in os.listdir(folder) if f.startswith(base + "."))
    if not left:
        return True
    res = _sh(py + ["-m", "coverage", "combine", "--append", "-q", *left], cwd, env, timeout)
    ok = res.returncode == 0 and not any(os.path.exists(f) for f in left)  # it skips a file it can't read
    if not ok:
        log(f"  couldn't combine the coverage of {len(left)} child processes ({_tail(res.stderr or res.stdout, 3)}): "
            "the tests that started processes run on every change")
    return ok


def _fixture_users(prefix: str) -> dict[str, tuple[str, set[str]]]:
    """The fixture plugin's files -> {fixture context: (the fixture, the tests that used it)}."""
    out: dict[str, tuple[str, set[str]]] = {}
    folder, base = os.path.split(prefix)
    for f in os.listdir(folder):
        if not f.startswith(base + "."):
            continue
        with open(os.path.join(folder, f)) as fh:
            for line in fh:
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    rec = json.loads(line)
                    out[rec["ctx"]] = (rec["fixture"], set(rec["tests"]))
    return out


# Our `--cov=.` beside a project's coverage `include` makes coverage.py warn as it starts; in a project that
# makes warnings errors (`filterwarnings = error`) that ended the run with nothing recorded. This warning
# only: its others (conflicting dynamic contexts) mean a recording under the wrong test ids.
_QUIET_COVERAGE = ["-W", "ignore:--include is ignored because --source is set"]


def _import_contexts(py, cwd, env, r, tmp, xdist: bool, log) -> tuple[str | None, dict[str, set[str]]]:
    """A `--collect-only` run (seconds: it only imports the test modules) recording what each test
    module's import ran: (its coverage report, the modules first imported by each). (None, {}) if
    it fails: what ran outside the tests then counts for every test -- more selected, never less."""
    with open(os.path.join(tmp, "auryn_imports.py"), "w") as fh:
        fh.write(_IMPORTS_PLUGIN)
    prefix, data, js = (os.path.join(tmp, n) for n in ("imports", ".coverage-imports", "import-coverage.json"))
    ienv = dict(env, COVERAGE_FILE=data, AURYN_IMPORTS_OUT=prefix)
    cmd = py + ["-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q", "--cov=.", "--cov-context=test",
                "--cov-report=", "-p", "auryn_imports", *_QUIET_COVERAGE,
                # in this process, whatever the project's addopts say (`-n auto --dist loadgroup`):
                # with any xdist distribution left on, pytest-cov sets up for workers that never
                # start and records no import contexts at all
                *(["-n", "0", "--dist", "no"] if xdist else [])]
    res = _sh(cmd, cwd, ienv, r.timeout)
    if xdist and res.returncode == 4:  # usage error: pytest-xdist installed but switched off (`-p no:xdist`)
        res = _sh(cmd[:-4], cwd, ienv, r.timeout)
    if res.returncode == 0 and os.path.exists(data):
        rep = _coverage_report(py, cwd, ienv, data, js, tmp, r.timeout, 1)  # one test module's imports: small
        if rep.returncode == 0 and os.path.exists(js):
            return js, _first_imports(prefix, cwd)
    log("  couldn't tell which test module's import ran what; code run outside the tests counts for all of them")
    return None, {}


_READER = "auryn_covread.py"


def _coverage_report(py: list[str], cwd: str, env: dict, data: str, dest: str, tmp: str, timeout: int | None,
                     jobs: int) -> subprocess.CompletedProcess:
    """What each context (test) ran, by file, from the coverage data a pytest run wrote: Auryn's
    reader (`coverage_reader`, the files read in parallel, by the project's Python, where
    coverage.py is installed), else -- a coverage.py too old for it -- `coverage json
    --show-contexts`, which `test_impact.read_pytest_json` reads as well. Either way code
    coverage.py can't find the source of (attrs' tests exec generated code under a made-up file
    name, `__init__`) is skipped -- it can't be in the graph anyway -- instead of failing the whole
    report (`-i`)."""
    script = os.path.join(tmp, _READER)  # put there by _pytest, before the runs that read it
    rep = _sh(py + [script, data, dest, str(jobs)], cwd, env, timeout)
    if rep.returncode == 0 and os.path.exists(dest):
        return rep
    # (every measured file, as the reader: these replace the project's [report] include and omit)
    rep = _sh(py + ["-m", "coverage", "json", "-q", "-i", "--show-contexts", "--include=*", "--omit=auryn-omits-none", "-o", dest],
              cwd, env, timeout)
    if rep.returncode == 2 and os.path.exists(dest):  # written, and under the project's [report] fail_under
        rep.returncode = 0
    return rep


def _contexts_filtered(py: list[str], cwd: str, env: dict) -> bool:
    """Whether the project's `[report] contexts` leaves tests out of the report (or it can't be told)."""
    res = _sh(py + ["-c", "import coverage; print(bool(coverage.Coverage().config.report_contexts))"], cwd, env, 60)
    return res.stdout.split()[-1:] != ["False"]


def _compiled(prefix: str) -> dict[str, dict[str, set[int]]]:
    """source_compile's files -> {context: {file: lines of the functions compiled under it}}."""
    out: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    folder, base = os.path.split(prefix)
    for f in os.listdir(folder):
        if not f.startswith(base + "."):
            continue
        with open(os.path.join(folder, f)) as fh:
            for line in fh:
                if not line.strip():
                    continue
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    rec = json.loads(line)
                    first, last = (int(n) for n in rec["lines"])
                    out[str(rec["ctx"])][str(rec["file"])].update(range(first, last + 1))
    return out


def _credited_outside(prefix: str, cwd: str) -> set[str]:
    """The contexts that credited an isolated child (`child_coverage._credit`, `<prefix>.child<pid>`)
    with a script outside `cwd`: the coverage keeps no file there, so the child's run would be
    neither recorded nor counted lost -- its tests count as unrecorded instead."""
    root = os.path.realpath(cwd) + os.sep
    out: set[str] = set()
    folder, base = os.path.split(prefix)
    for f in os.listdir(folder):
        if not f.startswith(base + ".child"):
            continue
        with open(os.path.join(folder, f)) as fh:
            for line in fh:
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    rec = json.loads(line) if line.strip() else None
                    if rec and not os.path.realpath(str(rec["file"])).startswith(root):
                        out.add(str(rec["ctx"]).rsplit("|", 1)[0])
    return out


def _first_imports(prefix: str, cwd: str) -> dict[str, set[str]]:
    """The plugin's files -> {test module: repo-relative files first imported while importing it}."""
    root = os.path.realpath(cwd) + os.sep
    out: dict[str, set[str]] = defaultdict(set)
    folder, base = os.path.split(prefix)
    for f in os.listdir(folder):
        if not f.startswith(base + "."):
            continue
        with open(os.path.join(folder, f)) as fh:
            for line in fh:
                rec = json.loads(line)
                out[rec["module"]] |= {p[len(root):] for p in rec["new"] if p.startswith(root)}
    return out


# pytest: one run, every test recorded apart (coverage.py dynamic contexts)
_COLLECTED = re.compile(r"\b[1-9]\d*\s+tests?\s+collected\b|\bcollected\s+[1-9]\d*\s+items?\b|^\S[^:]*:\s*[1-9]\d*\s*$",
                        re.M)


def _collected_some(listing: str) -> bool:
    """Whether a `--collect-only` run's output says it collected any test: its summary (`3 tests
    collected`, `collected 3 items`) or a per-file count (`tests/test_x.py: 3`, at `-qq`)."""
    return bool(_COLLECTED.search(listing))


def _pytest(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    py = _tool(r, shutil.which("python") or shutil.which("python3") or sys.executable)
    # one `path::test` line per test, whatever verbosity the project's addopts or PYTEST_ADDOPTS ask
    # for (both go before these arguments): a `-v` there prints a tree instead, a `-q` (pytest's own
    # documented `-ra -q`) per-file counts -- the last --verbosity given wins
    listing = py + ["-m", "pytest", "--collect-only", "-p", "no:cacheprovider", "--verbosity=-1",
                    *_QUIET_COVERAGE]  # (the project's addopts may hold --cov)
    def run_cmd(junit):
        # --maxfail=0 (no limit) after the project's addopts: a `-x` / `--maxfail` there would stop
        # the run at the first failures, leaving the rest of the suite unrecorded
        return py + ["-m", "pytest", "-p", "no:cacheprovider", "--cov=.", "--cov-context=test",
                     "--cov-report=", f"--junitxml={junit}", "-q", "--maxfail=0", *_QUIET_COVERAGE]
    out.commands += [shlex.join(listing), shlex.join(run_cmd("<tmp>/junit.xml"))]
    if dry:
        return
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        data, junit, js = os.path.join(tmp, ".coverage"), os.path.join(tmp, "junit.xml"), os.path.join(tmp, "cov.json")
        run = run_cmd(junit)
        env = _env(r, {"COVERAGE_FILE": data, "PYTHONDONTWRITEBYTECODE": "1"})  # leave the tree clean
        # a tracer, not coverage.py's sys.monitoring core (the default from Python 3.14, or a
        # project's own COVERAGE_CORE=sysmon): that records a line once per process, so with per-test
        # contexts only the first test to run a line would be credited with it. The C tracer, or the
        # Python one where coverage.py was installed without its C extension
        has_ctracer = _sh(py + ["-c", "import coverage.tracer"], cwd, env, 60).returncode == 0
        env["COVERAGE_CORE"] = "ctrace" if has_ctracer else "pytrace"
        lst = _sh(listing, cwd, env, r.timeout)
        if lst.returncode not in (0, 5):  # 5: no tests; else collection broke (an import error): the list is partial
            raise ValueError(f"pytest --collect-only exited with code {lst.returncode}: {_tail(lst.stdout + lst.stderr)}")
        ids = test_impact.read_test_list(lst.stdout, cwd, "pytest")
        # it found tests (its summary says how many; a hook may turn "none collected", 5, into 0) and
        # named none: nothing would be recorded
        if not ids and lst.returncode == 0 and _collected_some(lst.stdout):
            raise ValueError("pytest --collect-only found tests but listed none as `path::test` lines (a plugin "
                             f"changing its output?), so no test can be recorded: {_tail(lst.stdout + lst.stderr)}")
        listed = list(ids)  # the whole suite, whichever of it runs
        out.listed += [_prefix(r.root, i) for i in ids]
        if r.subset:  # the asked-for tests that pytest lists
            ids = [i for i in ids if r.want(_prefix(r.root, i))]
            if not ids:
                log("  none of the tests asked for is listed here")
                return
            # A plugin keeps them, read from a file: thousands of ids on the command line would
            # pass the system's limit on arguments.
            keep = os.path.join(tmp, "tests.txt")
            with open(keep, "w", encoding="utf-8", errors="surrogateescape") as fh:  # as the plugin reads it
                fh.write("\n".join(ids))
            # the plugin `tests-for --pytest-plugin` hands a CI job: one set of matching rules
            shutil.copyfile(auryn_select.__file__, os.path.join(tmp, "auryn_select.py"))
            env[auryn_select.ENV] = keep
            # a listed case keeps every case of its test: the ids are the listing's, and a case's id
            # may differ in the run (built from a set, a repr) -- its test is recorded whole
            env[auryn_select.WHOLE_ENV] = "1"
            env.pop(auryn_select.CASES_ENV, None)
            run = run + ["-p", "auryn_select"]
        # pytest-xdist, if the project has it: the tests split across processes, one per CPU. Each
        # test's coverage is still its own; a worker's first test also gets the one-time setup
        # the process runs (more lines, never fewer: a little more selected, never less).
        workers = r.jobs or os.cpu_count() or 1
        xdist: list[str] = []
        has_xdist = _sh(py + ["-c", "import xdist"], cwd, env, 60).returncode == 0
        if workers > 1 and len(ids) > 1 and has_xdist:
            xdist = ["-n", str(min(workers, len(ids)))]
            log(f"  {len(ids)} tests {'to run' if r.subset else 'listed'}; running them with per-test contexts, "
                f"{min(workers, len(ids))} processes (pytest-xdist)")
        else:
            log(f"  {len(ids)} tests {'to run' if r.subset else 'listed'}; running them once with per-test contexts"
                + ("" if workers <= 1 else " (install pytest-xdist to use every CPU)"))
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [tmp, env.get("PYTHONPATH")]))
        try:  # progress goes past pytest's captured output, straight to our stderr
            # (POSIX only: Windows can't hand a child process a file descriptor -- no progress lines there)
            fd = None if os.name == "nt" else os.dup(sys.stderr.fileno())
        except (AttributeError, OSError, ValueError):  # stderr isn't a file (an in-process test runner)
            fd = None
        if fd is not None:
            with open(os.path.join(tmp, "auryn_progress.py"), "w") as fh:
                fh.write(_PROGRESS_PLUGIN)
            env["AURYN_PROGRESS_FD"] = str(fd)
            env.setdefault("AURYN_PROGRESS_EVERY", str(_every()))  # _env leaves ours out; a runner's own stays
            run = run + ["-p", "auryn_progress"]
        shutil.copyfile(coverage_reader.__file__, os.path.join(tmp, _READER))
        # which tests used each fixture wider than a test: its setup is credited to all of them
        with open(os.path.join(tmp, "auryn_fixtures.py"), "w") as fh:
            fh.write(_FIXTURES_PLUGIN)
        fixtures_out = os.path.join(tmp, "fixtures")
        env["AURYN_FIXTURES_OUT"] = fixtures_out
        run = run + ["-p", "auryn_fixtures"]
        # what a test runs in a child process: measured there, under the test
        shutil.copyfile(child_coverage.__file__, os.path.join(tmp, "auryn_childcov.py"))
        for name, text in (("auryn_children.py", _CHILDREN_PLUGIN), ("sitecustomize.py", _SITECUSTOMIZE)):
            with open(os.path.join(tmp, name), "w") as fh:
                fh.write(text)
        children_out = os.path.join(tmp, "children")
        env["AURYN_COV_CHILD_OUT"] = children_out
        run = run + ["-p", "auryn_children"]
        # what a test compiles from source (torch.jit.script) runs no Python line: credited as run
        shutil.copyfile(source_compile.__file__, os.path.join(tmp, "auryn_srccompile.py"))
        compiled_out = os.path.join(tmp, "compiled")
        env[source_compile.OUT] = compiled_out
        # which cached results live on an object no other test had: their coverage names every reader
        shutil.copyfile(object_cache.__file__, os.path.join(tmp, "auryn_objects.py"))
        objects_out = os.path.join(tmp, "objects")
        importing_env = dict(env)
        env[object_cache.OUT] = objects_out
        run = run + ["-p", "auryn_objects"]
        # what each test module's import runs: a short collect-only pass, beside the test run
        importing = ThreadPoolExecutor(1).submit(_import_contexts, py, cwd, importing_env, r, tmp, has_xdist, log)
        try:
            res = _sh(run + xdist, cwd, env, None, pass_fds=(fd,) if fd is not None else ())
            if xdist and "Different tests were collected" in res.stdout + res.stderr:
                # tests collected differently, or in another order, from one process to the next
                # (parameters built from sets, object reprs): xdist refuses to run any, so run them
                # all in one process
                log("  pytest-xdist's workers collected different tests (or in a different order); "
                    "running them in one process")
                for f in os.listdir(tmp):
                    if f.startswith((".coverage", "fixtures.", "children.", "compiled.", "objects.")):
                        os.remove(os.path.join(tmp, f))
                res = _sh(run, cwd, env, None, pass_fds=(fd,) if fd is not None else ())
        finally:
            if fd is not None:
                os.close(fd)
        if res.returncode not in (0, 1):  # 0: all passed, 1: some failed; else no real run happened
            raise ValueError(f"pytest exited with code {res.returncode}: {_tail(res.stdout + res.stderr)}")
        if not os.path.exists(data):
            raise ValueError(f"pytest wrote no coverage (is pytest-cov installed?): {_tail(res.stderr)}")
        saved = _child_records(children_out)[1]  # before combining: see _unrecorded_children
        combined = _combine_children(py, cwd, env, data, r.timeout, log)
        rep = _coverage_report(py, cwd, env, data, js, tmp, r.timeout, r.jobs or os.cpu_count() or 1)
        if rep.returncode != 0 or not os.path.exists(js):
            raise ValueError(f"coverage json failed: {_tail(rep.stderr or rep.stdout)}")
        imports, first = importing.result()
        every: dict[str, set[int]] = {}
        users = _fixture_users(fixtures_out)
        promoted: dict[str, set[int]] = {}
        untested, ran = set(), set()
        children: dict[str, set[int]] = {}
        cov = _rebase(test_impact.read_pytest_json(js, cwd, imports, first, every, users, listed, promoted,
                                                   _compiled(compiled_out), untested, ran, children), r.root)
        out.ran_files.update(_prefix(r.root, p) for p in ran)
        out.untested_files.setdefault(r.name, set()).update(_prefix(r.root, p) for p in untested)
        for p, ls in next(iter(_rebase({"": promoted}, r.root).values())).items():
            out.fixture_everywhere.setdefault(p, set()).update(ls)

        # what a child process ran is shared: unwatched, it may live on and keep what it computed for a later test
        ran_there = {(p, ln): None for p, ls in next(iter(_rebase({"": children}, r.root).values())).items() for ln in ls}

        def ran_lines(test: str, path: str, lines: list[int]) -> bool:
            return not cov.get(_prefix(r.root, test), {}).get(path, set()).isdisjoint(lines)
        for seen in (ran_there, None if _contexts_filtered(py, cwd, env)
                     else object_cache.read(objects_out, repo_root, ran_lines)):
            out.per_object = object_cache.combine(out.per_object, seen)
        lost = _unrecorded_children(_child_records(children_out)[0], saved, users, combined)
        for ctx in _credited_outside(compiled_out, cwd):  # a shared fixture's context is each of its users'
            lost |= {ctx.rsplit("|", 1)[0]} | (users[ctx][1] if ctx in users else set())
        out.unrecorded += sorted(_prefix(r.root, t) for t in lost)
        # its one entry, whatever key the root gave it (`""` becomes `<root>/`), its paths rebased
        for p, ls in next(iter(_rebase({"": every}, r.root).values())).items():
            out.everywhere.setdefault(p, set()).update(ls)
        unmeasured, ran_ok = (
            [_prefix(r.root, i) for i in fam] for fam in _junit_skipped(junit, cwd))
        # pytest ran, but recorded none of the tests it listed: an error -- unless every one was
        # skipped (nothing ran, so nothing to record)
        if ids and not cov and (ran_ok or not unmeasured):
            raise ValueError(f"pytest listed {len(ids)} tests but recorded none running: {_tail(res.stdout + res.stderr)}")
        # every listed test has an outcome, by id: stopped early (a `--stepwise` in addopts, a crash),
        # or another test run in its place (a collection hook), the rest never ran. Parameter cases
        # by count: their ids may differ from one process to the next (built from sets, reprs).
        reported = _junit_cases(junit)
        bare = {(c, n.split("[", 1)[0] if c else _bare_id(n)) for c, n in reported}
        missing = [i for i in ids if not any(k in bare for k in _junit_keys(_bare_id(i)))]
        if not missing and len(reported) < len(ids):
            missing = [i for i in ids if not any(k in reported for k in _junit_keys(i))] or ids
        if missing:
            raise ValueError(f"pytest reported no outcome for {len(missing)} of the {len(ids)} tests it listed "
                             f"(e.g. {missing[0]}): the run stopped early (--stepwise, --exitfirst in addopts?) "
                             f"or ran other tests: {_tail(res.stdout + res.stderr)}")
        failed = [_prefix(r.root, i) for i in _junit_failures(junit, cwd)]
        # each passing case's time, by the id its run recorded (a case's id may differ from the listing's)
        times, base = _junit_times(junit), (r.root + "/" if r.root else "")
        measured = {rid: times[k] for rid in cov if rid.startswith(base)
                    and (k := next((k for k in _junit_keys(rid[len(base):]) if k in times), None)) is not None}
        _record_times(out, r.name, [_prefix(r.root, i) for i in ids], measured)
        for f in failed:  # failed before running a line of the repository: still recorded as failed
            cov.setdefault(f, {})
        ran_bare = {_bare_id(k) for k in cov}
        for u in unmeasured:  # skipped before a context of its own: still recorded, to be marked
            if u not in ran_bare:
                cov[u] = {}
        out.unmeasured += unmeasured
        out.measured += ran_ok
        out.passed_cases |= set(measured)  # a case one runner skipped and another passed ran
        out.skipped_cases = [i for i in out.skipped_cases + [_prefix(r.root, i) for i in _junit_skipped_cases(junit, cwd)]
                             if i not in out.passed_cases]
        _merge_coverage(out.coverage, cov)  # another runner's run of the same test adds to it
        out.failed += failed
        _check_runs(r, len(ids), len(failed), out)


def _junit_cases(path: str) -> set[tuple[str, str]]:
    """The (classname, name) of every test pytest's junit report has an outcome for (passed, failed,
    skipped, errored)."""
    if not os.path.exists(path):
        return set()
    return {(c.get("classname"), c.get("name")) for c in ET.parse(path).iter("testcase")}


def _junit_times(path: str) -> dict[tuple[str, str], float]:
    """The seconds pytest's junit report gives each test case that passed (setup, call and
    teardown), by (classname, name). A failed, errored or skipped case stopped early: its time is
    not the test's. A name reported twice (a rerun) is left out: which time is the test's is unclear."""
    out: dict[tuple[str, str], float] = {}
    seen: set[tuple[str, str]] = set()
    if not os.path.exists(path):
        return out
    for c in ET.parse(path).iter("testcase"):
        key = (c.get("classname"), c.get("name"))
        if key in seen:
            out.pop(key, None)
            continue
        seen.add(key)
        if any(c.find(k) is not None for k in ("failure", "error", "skipped")):
            continue
        with contextlib.suppress(TypeError, ValueError):
            out[key] = float(c.get("time"))
    return out


def _junit_key(nodeid: str) -> tuple[str, str]:
    """A pytest node id as pytest >= 9.2's junit report names it (`junitxml.mangle_test_address`):
    `a/test_x.py::C::t[p]` -> ("a.test_x.C", "t[p]"), keeping brackets in folder or file names."""
    bare = _bare_id(nodeid)
    names = bare.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += nodeid[len(bare):]
    return ".".join(names[:-1]), names[-1]


def _junit_keys(nodeid: str) -> tuple[tuple[str, str], ...]:
    """The (classname, name) keys pytest's junit report may use for `nodeid`: pytest >= 9.2's form,
    and pytest < 9.2's too when the path before `::` holds `[` (`("", "tests.[one]/test_x.py::t[p]")`)."""
    key = _junit_key(nodeid)
    path, bracket, params = nodeid.partition("[")
    if not bracket or "::" in path:
        return (key,)
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += bracket + params
    legacy = (".".join(names[:-1]), names[-1])
    return (key, legacy) if legacy != key else (key,)


def _merge_coverage(into: dict[str, dict[str, set[int]]], more: dict[str, dict[str, set[int]]]) -> None:
    """Add `more`'s coverage to `into`, by test, file and line: two runners recording one test (two
    environments) each add what their run of it ran, rather than the last one replacing it."""
    for rid, files in more.items():
        dst = into.setdefault(rid, {})
        for path, lines in files.items():
            dst.setdefault(path, set()).update(lines)


def _split_classname(classname: str) -> list[str]:
    """A junit classname's parts: split at each `.` outside a folder's `[...]` (pytest 9.2 names
    `tests/[a.b]/test_x.py` `tests.[a.b].test_x`); an unmatched `]` opens nothing."""
    parts, depth, start = [], 0, 0
    for k, ch in enumerate(classname):
        if ch == "[":
            depth += 1
        elif ch == "]" and depth:
            depth -= 1
        elif ch == "." and not depth:
            parts.append(classname[start:k])
            start = k + 1
    return parts + [classname[start:]]


def _junit_module_id(case, cwd: str) -> str | None:
    """A junit testcase's pytest id: classname `pkg.tests.test_x.TestC` + name ->
    `pkg/tests/test_x.py::TestC::name`, the module part being the longest prefix that is a file."""
    classname, name = case.get("classname", ""), case.get("name", "")
    if not classname and "::" in name:  # pytest < 9.2 when a folder above the module holds `[`
        head, _, rest = name.partition("::")
        before, bracket, after = head.partition("[")
        mod = before.replace(".", "/") + bracket + after
        return f"{mod}::{rest}" if os.path.exists(os.path.join(cwd, mod)) else None
    parts = _split_classname(classname)
    for k in range(len(parts), 0, -1):
        mod = "/".join(parts[:k]) + ".py"
        if os.path.exists(os.path.join(cwd, mod)):
            return "::".join([mod, *parts[k:], name])
    return None


def _junit_skipped(path: str, cwd: str) -> tuple[list[str], list[str]]:
    """pytest's junit report -> the ids (without a parameter case) of (the tests every case of which
    was skipped, the tests a case of which ran). A case ran when it passed, failed or errored (a
    skipped test whose teardown errs too), or ran as an expected failure; `xfail(run=False)`
    ([NOTRUN]) did not."""
    if not os.path.exists(path):
        return [], []
    outcome: dict[str, set[bool]] = defaultdict(set)  # id -> {skipped?} over its cases
    for case in ET.parse(path).iter("testcase"):
        rid = _junit_module_id(case, cwd)
        if rid is None:
            continue
        skip = case.find("skipped")
        failed = case.find("failure") is not None or case.find("error") is not None
        not_run = skip is not None and (skip.get("type") != "pytest.xfail"
                                        or (skip.get("message") or "").startswith("[NOTRUN]"))
        outcome[_bare_id(rid)].add(not_run and not failed)
    return (sorted(rid for rid, skips in outcome.items() if skips == {True}),
            sorted(rid for rid, skips in outcome.items() if False in skips))


def _junit_skipped_cases(path: str, cwd: str) -> list[str]:
    """pytest's junit report -> the ids of the parameter cases that didn't run (skipped, or
    `xfail(run=False)`), as `_junit_skipped` reads an outcome."""
    if not os.path.exists(path):
        return []
    out = []
    for case in ET.parse(path).iter("testcase"):
        rid = _junit_module_id(case, cwd)
        skip = case.find("skipped")
        if rid is None or rid == _bare_id(rid) or skip is None:
            continue
        if case.find("failure") is None and case.find("error") is None and (
                skip.get("type") != "pytest.xfail" or (skip.get("message") or "").startswith("[NOTRUN]")):
            out.append(rid)
    return sorted(out)


def _junit_failures(path: str, cwd: str) -> list[str]:
    """pytest's junit report -> the ids of the tests that failed or errored: classname
    `pkg.tests.test_x.TestC` + name -> `pkg/tests/test_x.py::TestC::name`, the module part being
    the longest prefix that is a file."""
    if not os.path.exists(path):
        return []
    out = []
    for case in ET.parse(path).iter("testcase"):
        if case.find("failure") is None and case.find("error") is None:
            continue
        rid = _junit_module_id(case, cwd)
        if rid is not None:
            out.append(rid)
    return out


# go: per package, build the test binary once, then each test alone
def _go_build_tests(go, module, pkgs, cwd, env, timeout, tmp, errors, runner) -> dict[str, str]:
    """Each package's test binary, built with coverage: {pkg: binary}. One `go test -c -o DIR`
    builds many packages at once, compiling a shared dependency once and linking side by side;
    separate builds run together would each compile it again. A binary is named as go names it (the
    import path's last element, a `/v2` suffix skipped), so packages sharing that name go in
    separate rounds. A package that fails to build is left
    out, with its error; the rest still build."""
    names = {}
    listing = _sh(go + ["list", "-f", "{{.Dir}}\t{{.ImportPath}}", *[_go_arg(p) for p in pkgs]], cwd, env, timeout)
    for line in listing.stdout.splitlines():
        d, _, path = line.partition("\t")
        names[os.path.relpath(d, cwd).replace(os.sep, "/")] = _go_exec_name(path)
    rounds: list[dict[str, str]] = []
    for pkg in pkgs:
        name = names.get(pkg, re.sub(r"\W", "_", pkg))
        free = next((rd for rd in rounds if name not in rd.values()), None)
        if free is None:
            rounds.append(free := {})
        free[pkg] = name
    bins: dict[str, str] = {}
    for i, rd in enumerate(rounds):
        dest = os.path.join(tmp, f"bin{i}")
        os.makedirs(dest)
        res = _sh(go + ["test", "-c", "-cover", f"-coverpkg={module}/...", "-o", dest + os.sep,
                        *[_go_arg(p) for p in rd]], cwd, env, timeout)
        for pkg, name in rd.items():
            b = os.path.join(dest, name + (".test.exe" if os.name == "nt" else ".test"))  # go adds .exe on Windows
            if os.path.exists(b):
                bins[pkg] = b
            else:  # its own error lines, or the whole tail when go named none
                own = "\n".join(ln for ln in res.stderr.splitlines() if pkg in ln or f"/{name}" in ln)
                errors.append(f"{runner}: building {pkg} failed: {_tail(own or res.stderr)}")
    return bins


def _go_passed(name: str, output: str) -> bool:
    """Whether a `-test.v` run reports test `name` passed (a `t.Skip` one exits 0 too). The indent
    before `---` is spaces or tabs only: `\\s*` would cross lines, scanning blank output again and again."""
    return re.search(rf"^[ \t]*--- PASS: {re.escape(name)} ", output, re.M) is not None


def _go_skipped(name: str, output: str) -> bool:
    """Whether a `-test.v` run reports test `name` skipped: `t.Skip` (`--- SKIP: Name`), or a test
    every leaf subtest of which skipped (go reports the test, and a group whose cases all skipped,
    as `--- PASS`), as a suite whose every case skips here does."""
    n = re.escape(name)
    if re.search(rf"^[ \t]*--- SKIP: {n} ", output, re.M):
        return True
    subs = {m.group(2): m.group(1)
            for m in re.finditer(rf"^[ \t]*--- (PASS|FAIL|SKIP): ({n}/\S+) ", output, re.M)}
    leaves = [o for sub, o in subs.items() if not any(other.startswith(sub + "/") for other in subs)]
    return bool(leaves) and all(o == "SKIP" for o in leaves)


def _go_exec_name(import_path: str) -> str:
    """The name go gives a package's test binary: the import path's last element, or the one
    before it when the last is a major version, v2 or later, as go's isVersionElement has it
    (`.../write/v2` -> write; `.../api/v1` stays v1)."""
    parts = import_path.rstrip("/").split("/")
    if len(parts) > 1 and re.fullmatch(r"v([2-9]|[1-9][0-9]+)", parts[-1]):
        return parts[-2]
    return parts[-1]


def _go_relauncher(binary: str, tally: str, folder: str) -> str | None:
    """A script that stands for a package's test binary as the name it runs under (its argv[0], which
    is what `os.Args[0]` re-execs use): a test that starts its own binary again as the program under
    test (`exec.Command(os.Args[0], ...)` with a TestMain that runs main()) goes through it, which
    writes the process id to `tally` and execs the binary in place, under the script's name again (so
    a process that child starts the same way is counted too). Such a child is the coverage-built test
    binary, so it writes its coverage to $GOCOVERDIR when it exits -- unless it is killed, which
    `tally` tells apart. One per test (tests run side by side), in `folder`, under the binary's own
    name. None where there is no POSIX shell (Windows)."""
    if os.name == "nt":
        return None
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, os.path.basename(binary))
    bash = shutil.which("bash")
    # bash's `exec -a` keeps argv[0]. A plain sh's exec can't, so a process the child starts the same
    # way is not counted: there, each start is marked `?` (see _go_started), and the test counts as
    # one whose children's coverage is incomplete
    run = f'exec -a "$0" {shlex.quote(binary)} "$@"' if bash else f'exec {shlex.quote(binary)} "$@"'
    mark = "$$" if bash else "?"
    with open(path, "w") as f:
        f.write(f"#!{bash or '/bin/sh'}\necho {mark} >> {shlex.quote(tally)}\n{run}\n")
    os.chmod(path, 0o755)
    return path


# `go` commands that run no code of a package, nor build any to be run
_GO_HARMLESS = "bug|clean|doc|env|fmt|get|help|list|mod|telemetry|version|work"


def _go_tool_shim(tally: str, folder: str, env: dict[str, str], cwd: str) -> None:
    """Put a `go` first on the PATH of one test (`env`, run in `cwd`): it marks `?` in `tally` (see _go_started)
    when the test, or a script or program it starts, has the go tool build or run code, whose
    coverage nothing records; then it execs the go that PATH had. Not seen: a go started by its path
    ($GOROOT/bin/go), or after the test replaced its PATH, and any on Windows (no POSIX shell)."""
    had = env.get("PATH", "")  # a relative folder on it is relative to where a command runs
    if os.name == "nt" or not shutil.which("go", path=os.pathsep.join(os.path.join(cwd, p) for p in had.split(os.pathsep))):
        return
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "go")
    with open(path, "w") as f:
        f.write('#!/bin/sh\ncase "$1" in -C|--C) cmd=$3 ;; -C=*|--C=*) cmd=$2 ;; *) cmd=$1 ;; esac\n'
                f'case "$cmd" in ""|-h|-help|--help|{_GO_HARMLESS}) ;; *) echo "?" >> {shlex.quote(tally)} ;; esac\n'
                f'go=$(PATH={shlex.quote(had)}; command -v go)\n'
                'case "$go" in */*) ;; *) go=./$go ;; esac\n'  # an empty entry: a bare name, this script's again
                'exec "$go" "$@"\n')
    os.chmod(path, 0o755)
    env["PATH"] = folder + os.pathsep + had


def _go_started(tally: str) -> set[str]:
    """The ids of the processes the relauncher started; `?` (no bash: a start whose own re-execs go
    uncounted; or the go tool, _go_tool_shim) never matches a process that wrote counters, so the test is unrecorded."""
    try:
        with open(tally) as f:
            return {ln.strip() for ln in f if ln.strip()}
    except OSError:
        return set()


def _go_child_profile(go: list[str], covdir: str, out_file: str, cwd: str, env: dict) -> tuple[set[str], str | None, bool]:
    """What processes a test started wrote to its $GOCOVERDIR (a coverage-built binary writes there
    as it exits, `covcounters.<hash>.<pid>.<time>`): (the ids of the processes that wrote counters,
    the merged profile in the coverprofile text format or None, whether it could be read)."""
    pids = {n.split(".")[2] for n in os.listdir(covdir) if n.startswith("covcounters.") and n.count(".") >= 3}
    if not pids:
        return pids, None, True
    res = _sh(go + ["tool", "covdata", "textfmt", f"-i={covdir}", f"-o={out_file}"], cwd, env)
    # counters without their meta-data convert to an empty profile (the `mode:` line alone)
    ok = res.returncode == 0 and os.path.exists(out_file) and _has_blocks(out_file)
    return pids, (out_file if ok else None), ok


def _has_blocks(profile: str) -> bool:
    with open(profile, errors="replace") as f:
        return any(ln.strip() and not ln.startswith("mode:") for ln in f)


def _go_arg(pkg: str) -> str:
    return "./" + pkg if pkg != "." else "."


def _go(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    go = _tool(r, "go")
    module = test_impact._go_module(cwd)
    listing = go + ["test", "-list", ".", "./..."]
    out.commands.append(shlex.join(listing))
    out.commands.append(shlex.join(go + ["test", "-c", "-cover", f"-coverpkg={module}/...", "-o", "<pkg>.test", "./<pkg>"])
                        + "; <pkg>.test -test.run '^Name$' -test.coverprofile=<file>  # per test")
    if dry:
        return
    env = _env(r)
    lst = _sh(listing, cwd, env, r.timeout)
    if lst.returncode != 0:  # a package that doesn't build is missing from the list: it is partial
        # (an error, so nothing is ingested; the listed packages still run, to show their own errors)
        out.errors.append(f"{r.name}: go test -list exited with code {lst.returncode}: "
                          f"{_tail(lst.stderr or lst.stdout)}")
    ids = test_impact.read_test_list(lst.stdout, cwd, "go")
    out.listed += [_prefix(r.root, i) for i in ids]
    ids = [i for i in ids if r.want(_prefix(r.root, i))]
    by_pkg: dict[str, list[str]] = defaultdict(list)
    for rid in ids:
        pkg, name = rid.split("::", 1)
        by_pkg[pkg].append(name)
    log(f"  {len(ids)} tests in {len(by_pkg)} packages; building their test binaries")
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        bins = _go_build_tests(go, module, list(by_pkg), cwd, env, r.timeout, tmp, out.errors, r.name)
        jobs = [(pkg, name) for pkg, names in by_pkg.items() if pkg in bins for name in names]
        log(f"  running {len(jobs)} tests, {r.jobs or os.cpu_count()} at a time")

        index = {job: i for i, job in enumerate(jobs)}

        def one(job):
            pkg, name = job
            # its own folder: two packages whose names differ only in what \W folds (a-b, a_b)
            # with a test of the same name must not share a relauncher or a profile
            base = os.path.join(tmp, f"t{index[job]}", f"{re.sub(r'\W', '_', pkg)}.{name}")
            os.makedirs(os.path.dirname(base), exist_ok=True)
            prof, covdir, tally = base + ".cov", base + ".covdir", base + ".started"
            os.makedirs(covdir, exist_ok=True)
            # a process the test starts from a coverage-built binary (its own test binary started
            # again as the program under test) writes its coverage there as it exits
            env = _env(r, {"GOCOVERDIR": covdir})
            relaunch = _go_relauncher(bins[pkg], tally, base + ".bin")
            _go_tool_shim(tally, base + ".bin", env, os.path.join(cwd, pkg))
            start = time.monotonic()
            try:
                res = _sh([relaunch or bins[pkg], "-test.run", f"^{re.escape(name)}$", "-test.count=1", "-test.v",
                           f"-test.coverprofile={prof}"], os.path.join(cwd, pkg), env, r.timeout,
                          executable=bins[pkg])
                ok = res.returncode == 0
                # passed, not skipped (`t.Skip`: exit 0 too) -- only then is the time the test's
                passed = ok and _go_passed(name, res.stdout)
                skipped = ok and _go_skipped(name, res.stdout)
                # ...and none of its subtests skipped: then every part of it ran (for _Untested); or it
                # failed with none of them skipped (selected on every change: _Untested's `failed`)
                none_skipped = re.search(r"^[ \t]*--- SKIP: ", res.stdout, re.M) is None
                whole = passed and not skipped and none_skipped
                failed_whole = not ok and none_skipped
            except subprocess.TimeoutExpired:
                ok = passed = skipped = whole = failed_whole = False
            secs = time.monotonic() - start if passed and not skipped else None
            started = _go_started(tally)
            exited, child, readable = _go_child_profile(go, covdir, base + ".children.cov", cwd, _env(r))
            # a child killed before it exited (SIGKILL) wrote nothing, code the go tool built or ran
            # recorded none, and counters go can't read are no better: what it ran is unknown
            lost = bool(started - exited) or not readable
            return f"{pkg}::{name}", prof, ok, secs, child, lost, skipped, whole and not lost, failed_whole and not lost

        paths = test_impact._RepoPaths(cwd)
        failed = 0
        measured: dict[str, float] = {}
        zero = _Untested()
        for rid, prof, ok, secs, child, lost, skipped, whole, failed_whole in _parallel(one, jobs, r.jobs, log):
            full = _prefix(r.root, rid)
            seen: dict[str, bool] | None = None
            if os.path.exists(prof):
                seen = {}
                cov = test_impact.read_coverage_file(prof, paths, seen)
                if child:  # what the processes it started ran is the test's too
                    for p, ls in test_impact.read_coverage_file(child, paths, seen).items():
                        cov.setdefault(p, set()).update(ls)
                out.coverage[full] = {_prefix(r.root, p): ls for p, ls in cov.items()}
                if secs is not None:  # its own run of the package's test binary, passed
                    measured[full] = secs
            elif ok:  # passed with no profile (an os.Exit(0)): empty coverage would replace what it covered
                raise ValueError(f"{full} passed but wrote no coverage profile")
            # passed, nothing skipped: a `t.Skip` ran part of it, or none -- or failed, nothing skipped
            zero.add(seen, whole, failed=failed_whole)
            if not ok:  # also with no profile: empty coverage carries the failure, the old edges stay
                out.coverage.setdefault(full, {})
                out.failed.append(full)
                failed += 1
            if lost:  # with a profile of its own or not (one that ran out of time)
                out.unrecorded.append(full)
            # skipped here (`t.Skip`: a flag, a platform, a missing service): what it tests never
            # ran, and it may run in a CI job that has them -- it runs on every change until a
            # recording sees it run
            (out.unmeasured if skipped else out.measured).append(full)
        if len(jobs) < len(ids):  # a package whose test binary didn't build: its tests ran nothing
            zero.add(None)
        zero.into(out, r, r.root)
        _record_times(out, r.name, [_prefix(r.root, f"{p}::{n}") for p, n in jobs], measured)
        _check_runs(r, len(ids), failed, out)


# cargo: build the test binaries once with coverage, then each test alone, exported as LCOV
def _rustc_errors(stdout: str, most: int = 3) -> str:
    """The compiler's own error messages: with --message-format=json they are JSON on stdout, and
    stderr has only cargo's summary."""
    errs: list[str] = []
    for line in stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        m = msg.get("message") or {}
        if msg.get("reason") == "compiler-message" and m.get("level") == "error" and m.get("rendered"):
            # a link error renders the whole linker command line: keep its head, not the megabytes
            lines = [ln if len(ln) < 300 else ln[:200] + " ..." for ln in m["rendered"].splitlines()]
            text = "\n".join(lines[:40])
            if text not in errs:
                errs.append(text)
    return "\n".join(errs[:most])


def _llvm_tool(name: str, cargo: list[str], cwd: str, env: dict) -> str:
    rustc = ["rustc", *[a for a in cargo[1:] if a.startswith("+")]]  # `cargo +toolchain` -> `rustc +toolchain`
    sysroot = _sh([*rustc, "--print", "sysroot"], cwd, env, 60).stdout.strip()
    host = re.search(r"host: (\S+)", _sh([*rustc, "-vV"], cwd, env, 60).stdout)
    cand = os.path.join(sysroot, "lib", "rustlib", host.group(1) if host else "", "bin", name)
    if os.path.exists(cand):
        return cand
    found = shutil.which(name)
    if not found:
        raise ValueError(f"{name} not found: `rustup component add llvm-tools` (or put {name} on PATH)")
    return found


_COVERAGE_FLAGS = ["-C", "instrument-coverage"]


def _cargo_configs(cwd: str, env: dict[str, str]) -> list[dict]:
    """The cargo config files cargo reads from `cwd`: each folder up to the root, then CARGO_HOME."""
    paths, d = [], os.path.abspath(cwd)
    while True:
        paths += [os.path.join(d, ".cargo", "config.toml"), os.path.join(d, ".cargo", "config")]
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    home = env.get("CARGO_HOME") or os.path.join(os.path.expanduser("~"), ".cargo")
    paths += [os.path.join(home, "config.toml"), os.path.join(home, "config")]
    out = []
    for p in dict.fromkeys(paths):
        try:
            with open(p, "rb") as f:
                out.append(tomllib.load(f))
        except (OSError, tomllib.TOMLDecodeError):
            continue
    return out


def _coverage_rustflags(cwd: str, env: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """How to add `-C instrument-coverage` to a cargo build without dropping the project's own
    rustflags: (environment to set, extra cargo arguments). RUSTFLAGS in the environment REPLACES
    every config rustflags, so it is only extended when already set. Otherwise the flag goes into
    the config layer cargo actually uses: rustflags of every matching [target.*] table are joined
    (an always-true cfg joins them), and [build] rustflags are used only when no target table has
    any -- there, config layers' arrays merge."""
    if env.get("CARGO_ENCODED_RUSTFLAGS"):
        return {"CARGO_ENCODED_RUSTFLAGS": env["CARGO_ENCODED_RUSTFLAGS"] + "\x1f" + "\x1f".join(_COVERAGE_FLAGS)}, []
    if env.get("RUSTFLAGS"):
        return {"RUSTFLAGS": f"{env['RUSTFLAGS']} {' '.join(_COVERAGE_FLAGS)}"}, []
    flags = "[" + ", ".join(f"'{f}'" for f in _COVERAGE_FLAGS) + "]"
    targeted = any(k.startswith("CARGO_TARGET_") and k.endswith("_RUSTFLAGS") for k in env) or any(
        isinstance(t, dict) and "rustflags" in t
        for cfg in _cargo_configs(cwd, env) for t in (cfg.get("target") or {}).values())
    key = "target.'cfg(all())'.rustflags" if targeted else "build.rustflags"
    return {}, ["--config", f"{key}={flags}"]


def _cargo(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    cargo = _tool(r, "cargo")
    target = os.path.join(cwd, "target", "auryn-cov")
    env = _env(r)
    cov_env, cov_args = _coverage_rustflags(cwd, env)
    build = cargo + ["test", "--workspace", "--no-run", "--message-format=json", "--target-dir", target, *cov_args]
    out.commands += ["".join(f"{k}={shlex.quote(v)} " for k, v in cov_env.items()) + shlex.join(build),
                     "<test binary> --exact <name> --test-threads=1  # per test, LLVM_PROFILE_FILE per test",
                     "llvm-profdata merge -sparse; llvm-cov export -format=lcov  # per test"]
    if dry:
        return
    env.update(cov_env)
    log("  building the test binaries with coverage")
    res = _sh(build, cwd, env, None)
    binaries: list[tuple[str, str, str]] = []  # (binary, crate root file (repo-relative), package folder)
    for line in res.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("reason") == "compiler-artifact" and msg.get("executable") and msg.get("profile", {}).get("test"):
            src = os.path.relpath(msg["target"]["src_path"], repo_root).replace(os.sep, "/")
            pkg_dir = os.path.dirname(msg.get("manifest_path", "")) or cwd
            binaries.append((msg["executable"], src, pkg_dir))
    if res.returncode != 0:  # some binaries may have built: coverage from part of the suite is wrong
        rustc = _rustc_errors(res.stdout)
        raise ValueError("building the test binaries failed: "
                         + ("\n    " + rustc.replace("\n", "\n    ") + _tail(res.stderr, 5) if rustc else _tail(res.stderr)))
    if not binaries:
        raise ValueError(f"cargo built no test binaries: {_tail(res.stderr)}")
    profdata, llvm_cov = _llvm_tool("llvm-profdata", cargo, cwd, env), _llvm_tool("llvm-cov", cargo, cwd, env)
    jobs = []
    for exe, src, pkg_dir in binaries:
        lst = _sh([exe, "--list", "--format=terse"], pkg_dir, env, r.timeout)
        if lst.returncode != 0:  # a binary that can't start lists nothing: say so, don't count zero
            out.errors.append(f"{r.name}: {os.path.relpath(exe, cwd)} --list failed "
                              f"(exit {lst.returncode}): {_tail(lst.stderr or lst.stdout)}")
            continue
        before = len(jobs)
        for line in lst.stdout.splitlines():
            m = re.match(r"^(\S+): test$", line.strip())
            if m:
                *mods, name = m.group(1).split("::")
                rid = test_impact._rust_file_id(repo_root, src, mods, name) or "::".join([src, *mods, name])
                jobs.append((rid, exe, m.group(1), pkg_dir))
        listed = len(jobs) - before
        log(f"    {os.path.relpath(exe, cwd)} ({src}): {listed} tests"
            + ("" if listed else f"; it printed: {_tail(lst.stdout + lst.stderr, 5)}"))
    out.listed += [j[0] for j in jobs]
    jobs = [j for j in jobs if r.want(j[0])]
    log(f"  {len(jobs)} tests in {len(binaries)} binaries; running each alone, {r.jobs or os.cpu_count()} at a time")
    paths = test_impact._RepoPaths(repo_root)
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        def one(k_job):
            k, (rid, exe, name, pkg_dir) = k_job
            d = os.path.join(tmp, str(k))
            os.makedirs(d)
            start = time.monotonic()
            try:
                res = _sh([exe, "--exact", name, "--test-threads=1"], pkg_dir,
                          _env(r, {"LLVM_PROFILE_FILE": os.path.join(d, "%p-%m.profraw")}), r.timeout)
                ok = res.returncode == 0
                # the test binary's run alone, not the export below; only when the test ran and
                # passed (an `#[ignore]` one exits 0 having run nothing)
                passed = ok and re.search(r"test result: ok\. 1 passed", res.stdout) is not None
            except subprocess.TimeoutExpired:
                ok = passed = False
            secs = time.monotonic() - start if passed else None
            raws = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".profraw")]
            if not raws:
                if ok:  # it passed but wrote no profile: empty coverage would replace what it covered
                    raise ValueError(f"{rid} passed but wrote no coverage profile")
                return rid, {}, ok, secs, None
            merged = os.path.join(d, "t.profdata")
            # either step failing leaves no coverage: an error, not a test that ran nothing
            merge = _sh([profdata, "merge", "-sparse", *raws, "-o", merged], d, env, r.timeout)
            if merge.returncode != 0:
                raise ValueError(f"llvm-profdata merge failed for {rid}: {_tail(merge.stderr or merge.stdout)}")
            lcov = _sh([llvm_cov, "export", "-format=lcov", f"-instr-profile={merged}", exe], d, env, r.timeout)
            if lcov.returncode != 0:
                raise ValueError(f"llvm-cov export failed for {rid}: {_tail(lcov.stderr)}")
            f = os.path.join(d, "t.info")
            with open(f, "w") as fh:
                fh.write(lcov.stdout)
            seen: dict[str, bool] = {}
            cov = test_impact.read_coverage_file(f, paths, seen) if lcov.stdout.strip() else {}
            shutil.rmtree(d, ignore_errors=True)
            return rid, cov, ok, secs, seen

        failed = 0
        measured: list[tuple[str, float]] = []  # an id built into two binaries runs twice: both count
        zero = _Untested()
        for rid, cov, ok, secs, seen in _parallel(one, list(enumerate(jobs)), r.jobs, log):
            # passed, not `#[ignore]`d (exit 0 having run nothing); or failed (one test: nothing skipped)
            zero.add(seen, secs is not None, failed=not ok)
            # an id built into two binaries (a module in a library and a binary): both runs' lines
            mine = out.coverage.setdefault(rid, {})
            for path, ls in cov.items():
                mine.setdefault(path, set()).update(ls)
            if ok and secs is not None:
                measured.append((rid, secs))
            if not ok:
                out.failed.append(rid)
                failed += 1
        zero.into(out, r)
        _record_times(out, r.name, [j[0] for j in jobs], measured)
    _check_runs(r, len(jobs), failed, out)


# command: the repository says how to list its tests and run one
def _node_bin(repo_root: str, cwd: str, name: str, r: Runner) -> list[str]:
    """The project's own `name` (node_modules/.bin, in its folder or one above, up to the repository's
    root: a workspace hoists it), else `npx --no-install name`."""
    if r.command:
        return shlex.split(r.command)
    d = cwd
    while True:
        b = os.path.join(d, "node_modules", ".bin", name)
        if os.path.exists(b):
            return [b]
        if os.path.samefile(d, repo_root) or os.path.dirname(d) == d:
            return ["npx", "--no-install", name]
        d = os.path.dirname(d)


# A Jest reporter: each test file's own coverage (Jest keeps it per file, in its result) and whether
# any of its tests failed, one JSON file per test file in $AURYN_JEST_DIR.
_JEST_REPORTER = """\
const fs = require('fs'), path = require('path');
class AurynReporter {
  constructor() { this.dir = process.env.AURYN_JEST_DIR; this.n = 0; }
  onTestResult(test, r) {
    fs.writeFileSync(path.join(this.dir, `${this.n++}.json`), JSON.stringify({
      test: r.testFilePath, failed: !!(r.numFailingTests || r.testExecError), coverage: r.coverage || {},
      secs: r.perfStats && r.perfStats.runtime != null ? r.perfStats.runtime / 1000 : null,
      skipped: !!r.skipped, passing: r.numPassingTests || 0,
      pending: (r.numPendingTests || 0) + (r.numTodoTests || 0)}));
  }
}
module.exports = AurynReporter;
"""


_JEST_NO_COVERAGE = (
    "jest ran {n} test files that passed and recorded no coverage for any of them: Jest's coverage "
    "doesn't reach the tests in this setup -- a custom `runner` (jest-light-runner runs native ESM "
    "without Jest's instrumentation), or a `transform` that skips babel-jest. Record each test file "
    "under c8 instead (Node's own V8 coverage, as LCOV) with a command runner in .auryn/tests.toml: "
    "see \"Jest without its coverage\" in https://github.com/FalkorDB/Auryn/blob/main/docs/cli.md")


def _js_tests(paths: list[str], repo_root: str, cwd: str) -> list[str]:
    """Test files a runner listed (absolute, or relative to its folder) -> repository-relative paths."""
    out = []
    for p in paths:
        full = os.path.realpath(p if os.path.isabs(p) else os.path.join(cwd, p))
        rel = os.path.relpath(full, os.path.realpath(repo_root)).replace(os.sep, "/")
        if not rel.startswith("../"):
            out.append(rel)
    return out


def _jest(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    jest = _node_bin(repo_root, cwd, "jest", r)
    listing = jest + ["--listTests"]
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        reporter, results = os.path.join(tmp, "auryn-reporter.js"), os.path.join(tmp, "results")
        # the babel provider: per-file coverage is in each result (V8's is merged at the end only);
        # the json report goes to our folder, leaving the project's coverage folder alone
        run = jest + ["--ci", "--coverage", "--coverageProvider=babel", "--coverageReporters=json",
                      f"--coverageDirectory={os.path.join(tmp, 'all')}", "--reporters=default",
                      f"--reporters={reporter}",
                     # every file runs, in every project: a `bail` stop would leave a file's second
                     # project run out and its time short
                     "--coverageThreshold={}", "--bail=0"] + ([f"--maxWorkers={r.jobs}"] if r.jobs else [])
        out.commands += [shlex.join(listing), shlex.join(run)]
        if dry:
            return
        env = _env(r, {"AURYN_JEST_DIR": results, "CI": "true"})
        lst = _sh(listing, cwd, env, r.timeout)
        if lst.returncode != 0:
            raise ValueError(f"jest --listTests exited with code {lst.returncode}: {_tail(lst.stderr or lst.stdout)}")
        ids = _js_tests([ln.strip() for ln in lst.stdout.splitlines() if ln.strip().startswith(("/", "."))
                         or os.path.isabs(ln.strip())], repo_root, cwd)
        out.listed += ids
        if r.subset:
            ids = [i for i in ids if r.want(i)]
            if not ids:
                log("  none of the tests asked for is listed here")
                return
            run += ["--runTestsByPath"] + [os.path.relpath(os.path.join(repo_root, i), cwd) for i in ids]
        log(f"  {len(ids)} test files {'to run' if r.subset else 'listed'}; running them once, each file's "
            f"coverage apart")
        with open(reporter, "w") as fh:
            fh.write(_JEST_REPORTER)
        os.makedirs(results)
        res = _sh(run, cwd, env, None)
        paths = test_impact._RepoPaths(repo_root)
        got: dict[str, dict] = {}  # a file `projects` runs twice: both runs' lines, failed if either did
        zero = _Untested()
        for f in os.listdir(results):
            with open(os.path.join(results, f)) as fh:
                d = json.load(fh)
            rid = next(iter(_js_tests([d["test"]], repo_root, cwd)), None)
            if rid is None:  # a test file outside the repository (a `roots` entry): not ours to record
                continue
            seen: dict[str, bool] = {}
            lines = test_impact.istanbul_lines(d["coverage"], paths, seen)
            # a file whose tests were all skipped ran none: its time is not the file's
            secs = d.get("secs") if isinstance(d.get("secs"), (int, float)) and not d.get("skipped") \
                and (d.get("passing") or 0) > 0 else None
            # whether a test of it passed: a file whose tests were all skipped ran none
            ran = not d.get("skipped") and (d.get("passing") is None or d.get("passing") > 0)
            # each run's report apart (a file two `projects` run: what one measured, the other may not)
            zero.add(seen, not d["failed"] and not d.get("skipped") and (d.get("passing") or 0) > 0
                     and d.get("pending") == 0,  # (a reporter that doesn't count them: not whole)
                     failed=bool(d["failed"]) and not d.get("skipped") and d.get("pending") == 0)
            if rid in got:
                for p, ls in lines.items():
                    got[rid]["lines"].setdefault(p, set()).update(ls)
                got[rid]["failed"] = got[rid]["failed"] or d["failed"]
                got[rid]["ran"] = got[rid]["ran"] or ran
                # run twice (two `projects`): both runs' time, unknown if either's is
                got[rid]["secs"] = None if got[rid]["secs"] is None or secs is None else got[rid]["secs"] + secs
            else:
                got[rid] = {"lines": lines, "failed": d["failed"], "secs": secs, "ran": ran}
        if ids and not got:  # jest ran no test file: a configuration error, not "no coverage"
            raise ValueError(f"jest exited with code {res.returncode} and ran none of the {len(ids)} test files "
                             f"it listed: {_tail(res.stderr or res.stdout)}")
        missing = [i for i in ids if i not in got]
        if missing:
            raise ValueError(f"jest reported no outcome for {len(missing)} of the {len(ids)} test files it listed "
                             f"(e.g. {missing[0]}; --bail in the configuration?): {_tail(res.stderr or res.stdout)}")
        passed = [rid for rid in ids if not got[rid]["failed"] and got[rid]["ran"]]
        if passed and not any(got[rid]["lines"] for rid in passed):
            # every file ran and none recorded a line: Jest's coverage doesn't reach the tests here,
            # and a graph built from this would select nothing for any change
            raise ValueError(_JEST_NO_COVERAGE.format(n=len(passed)))
        failed = 0
        for rid in ids:
            out.coverage[rid] = got[rid]["lines"]
            if got[rid]["failed"]:
                out.failed.append(rid)
                failed += 1
        zero.into(out, r)
        # each passing file's own run time, as Jest reports it
        _record_times(out, r.name, ids, {rid: got[rid]["secs"] for rid in ids
                                                 if not got[rid]["failed"] and got[rid]["secs"] is not None})
        if res.returncode != 0 and not failed:  # e.g. a globalTeardown that threw: the run failed
            raise ValueError(f"jest exited with code {res.returncode} though every test file passed: "
                             f"{_tail(res.stderr or res.stdout)}")
        _check_runs(r, len(ids), failed, out)


def _vitest(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    vitest = _node_bin(repo_root, cwd, "vitest", r)
    listing = vitest + ["list", "--filesOnly", "--json"]
    def run_cmd(path, dest):
        # each file alone (its own coverage), with the coverage provider the project configures. Vitest
        # matches a file by prefix: `a.test.ts` also runs `a.test.tsx`. Each file's outcome comes from
        # the JSON report, by file; such a pair's coverage stays combined (more selected, never less).
        return vitest + ["run", path, "--coverage.enabled=true", "--coverage.reporter=json",
                         f"--coverage.reportsDirectory={dest}", "--coverage.reportOnFailure=true",
                         # the suite's thresholds don't hold for one file: they'd fail a passing run
                         "--coverage.thresholds.lines=0", "--coverage.thresholds.functions=0",
                         "--coverage.thresholds.branches=0", "--coverage.thresholds.statements=0",
                         "--coverage.thresholds.perFile=false",
                         "--reporter=dot", "--reporter=json", f"--outputFile.json={os.path.join(dest, 'results.json')}"]
    out.commands += [shlex.join(listing), shlex.join(run_cmd("<test file>", "<tmp>/<n>"))]
    if dry:
        return
    env = _env(r, {"CI": "true"})
    lst = _sh(listing, cwd, env, r.timeout)
    if lst.returncode != 0:  # what it printed may be part of the list
        raise ValueError(f"vitest list exited with code {lst.returncode}: {_tail(lst.stderr or lst.stdout)}")
    text = lst.stdout[lst.stdout.find("["):] if "[" in lst.stdout else ""
    try:
        listed = [e["file"] for e in json.loads(text)]
    except (ValueError, KeyError, TypeError):
        raise ValueError(f"vitest list exited with code {lst.returncode}, no JSON list (Vitest 2.1+ needed): "
                         f"{_tail(lst.stderr or lst.stdout)}") from None
    ids = list(dict.fromkeys(_js_tests(listed, repo_root, cwd)))
    out.listed += ids
    ids = [i for i in ids if r.want(i)]
    log(f"  {len(ids)} test files {'to run' if r.subset else 'listed'}; running each alone, "
        f"{r.jobs or os.cpu_count()} at a time")
    paths = test_impact._RepoPaths(repo_root)
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        def one(k_id):
            k, rid = k_id
            dest = os.path.join(tmp, str(k))
            if not os.path.exists(os.path.join(repo_root, rid)):  # removed since the listing
                return rid, None, True, "gone", None
            try:
                res = _sh(run_cmd(os.path.join(repo_root, rid), dest), cwd, env, r.timeout)
            except subprocess.TimeoutExpired:
                return rid, {}, False, "", None
            ok, secs = res.returncode == 0, None
            with contextlib.suppress(OSError, ValueError):  # this file's own outcome, when reported
                with open(os.path.join(dest, "results.json")) as fh:
                    results = json.load(fh).get("testResults", [])
                me = os.path.realpath(os.path.join(repo_root, rid))
                mine = [t for t in results if os.path.realpath(t.get("name", "")) == me]
                others_failed = any(t.get("status") != "passed" for t in results if t not in mine)
                # a non-zero exit no other file's failure explains (an unhandled error reported after
                # the tests) is this file's
                if mine and (res.returncode == 0 or others_failed):
                    ok = all(t.get("status") == "passed" for t in mine)
                elif not mine and results:  # a prefix sibling ran instead: neither outcome nor coverage is its
                    return rid, None, True, "gone", None
                # the file's own run, as Vitest reports it (start to end, in ms); not the process's
                # only when a test of it passed: a file whose tests were all skipped ran none
                # every test of it ran and passed, none skipped or todo (for _Untested)
                statuses = [a.get("status") for t in mine for a in t.get("assertionResults") or ()]
                whole_by[rid] = bool(statuses) and all(x == "passed" for x in statuses)
                failed_whole_by[rid] = bool(statuses) and all(x in ("passed", "failed") for x in statuses)
                if mine and all(isinstance(t.get(k), (int, float)) for t in mine for k in ("startTime", "endTime")) \
                        and any(a.get("status") == "passed" for t in mine for a in t.get("assertionResults") or ()):
                    secs = sum(t["endTime"] - t["startTime"] for t in mine) / 1000
            f = os.path.join(dest, "coverage-final.json")
            if not os.path.exists(f):
                return rid, None if ok else {}, ok, res.stdout + res.stderr, secs
            seen_by[rid] = {}
            with open(f) as fh:
                return rid, test_impact.istanbul_lines(json.load(fh), paths, seen_by[rid]), ok, "", secs

        failed, missing, why = 0, [], ""
        measured: dict[str, float] = {}
        seen_by: dict[str, dict[str, bool]] = {}  # each test file's report's files (read_coverage_file)
        whole_by: dict[str, bool] = {}  # ...and whether every test of it ran and passed
        failed_whole_by: dict[str, bool] = {}  # ...or ran, passed or failed (none skipped or todo)
        zero = _Untested()
        for rid, cov, ok, text, secs in _parallel(one, list(enumerate(ids)), r.jobs, log, what="test files"):
            if text == "gone":
                log(f"  {rid}: not run (removed, or a prefix sibling ran); its coverage is left as it was")
                out.skipped.append(rid)
                zero.add(None)
                continue
            zero.add(seen_by.get(rid), ok and whole_by.get(rid, False),
                     failed=not ok and failed_whole_by.get(rid, False))
            if cov is None:
                missing.append(rid)
            else:
                out.coverage[rid] = cov
                if ok and secs is not None:
                    measured[rid] = secs
            if not ok:
                out.failed.append(rid)
                failed += 1
                why = why or text
        zero.into(out, r)
    _record_times(out, r.name, ids, measured)
    if missing:
        out.errors.append(f"{r.name}: {len(missing)} test files passed but wrote no coverage (e.g. {missing[0]})")
    m = re.search(r"@vitest/coverage-(v8|istanbul)", why) if ids and failed == len(ids) else None
    if m or (ids and failed == len(ids) and "Cannot find dependency" in why):
        pkg = m.group(0) if m else "@vitest/coverage-v8"
        out.errors.append(f"{r.name}: the coverage provider is not installed (npm i -D {pkg}):{_tail(why)}")
    _check_runs(r, len(ids), failed, out)


def _command(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    out.commands += [r.list, r.run]
    if dry:
        return
    lst = _sh(r.list, cwd, _env(r), r.timeout)
    if lst.returncode != 0:  # what it printed may be part of the list
        raise ValueError(f"the list command exited with code {lst.returncode}: {_tail(lst.stderr or lst.stdout)}")
    ids = test_impact.read_test_list(lst.stdout, cwd, "ids")
    out.listed += [_prefix(r.root, i) for i in ids]
    ids = [i for i in ids if r.want(_prefix(r.root, i))]
    log(f"  {len(ids)} tests listed; running each alone, {r.jobs or os.cpu_count()} at a time")
    paths = test_impact._RepoPaths(cwd)
    suffix = {"lcov": ".info", "cobertura": ".xml", "go": ".cov"}.get(r.format, ".out")
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        def one(k_id):
            k, rid = k_id
            f = os.path.join(tmp, f"{k}{suffix}")
            cmd = r.run.replace("{id}", shlex.quote(rid)).replace("{coverage_out}", shlex.quote(f))
            start = time.monotonic()
            try:
                ok = _sh(cmd, cwd, _env(r, {"TMPDIR": tmp}), r.timeout).returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
            secs = time.monotonic() - start
            if not os.path.exists(f):  # failed: added to nothing (still marked failed); passed: a broken `run`
                return rid, {} if not ok else None, ok, secs, None
            seen: dict[str, bool] = {}
            return rid, test_impact.read_coverage_file(f, paths, seen), ok, secs, seen

        failed = 0
        missing = []
        measured: dict[str, float] = {}
        zero = _Untested()
        for rid, cov, ok, secs, seen in _parallel(one, list(enumerate(ids)), r.jobs, log):
            full = _prefix(r.root, rid)
            zero.add(seen, ok, failed=not ok)  # failed: selected on every change, its report still counts
            if cov is None:
                missing.append(full)
            else:
                out.coverage[full] = {_prefix(r.root, p): ls for p, ls in cov.items()}
                if ok:  # the whole `run` command: what running this test alone takes
                    measured[full] = secs
            if not ok:
                out.failed.append(full)
                failed += 1
        zero.into(out, r, r.root)
    _record_times(out, r.name, [_prefix(r.root, i) for i in ids], measured)
    if missing:  # empty coverage would replace what these tests covered
        out.errors.append(f"{r.name}: {len(missing)} tests passed but wrote no {{coverage_out}} (e.g. {missing[0]})")
    _check_runs(r, len(ids), failed, out)


# -- JUnit Platform, through Maven or Gradle ---------------------------------------------------
_JVM_SOURCES = (".java", ".kt", ".groovy", ".scala")
_JAVA_PACKAGE = re.compile(r"^\s*package\s+([\w.]+)", re.M)

# Applied with --init-script: every Test task runs (never up to date or from the build cache), carries
# on past failing tests, and starts its JVMs with Auryn's agents.
_GRADLE_INIT = """\
allprojects {
    tasks.withType(Test).configureEach {
        // a provider, not added jvmArgs: a build that assigns `jvmArgs = [...]` after this runs
        // (Kafka's does) would drop the agents, and its tests would record nothing
        def aurynArgs = [%s]
        jvmArgumentProviders.add({ aurynArgs } as CommandLineArgumentProvider)
        doFirst {
            // the project's own `jacoco` plugin would load a second JaCoCo agent, which fails the JVM
            def j = extensions.findByName('jacoco'); if (j != null) j.enabled = false
            // again here: the build may set its own after this configuration
            ignoreFailures = true
        }
        ignoreFailures = true
        outputs.upToDateWhen { false }
        outputs.cacheIf { false }
    }
}
"""


def _jvm(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    cwd = os.path.join(repo_root, r.root)
    gradle = r.kind == "gradle"
    if r.command:
        tool = shlex.split(r.command)
    else:
        tool = _jvm_tool(cwd, gradle, _env(r).get("PATH"))
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        rec, init = os.path.join(tmp, "rec"), os.path.join(tmp, "auryn-init.gradle")
        if gradle:
            run = tool + ["test", "--continue", "--init-script", init]
        else:  # the project's own JaCoCo plugin would load a second agent
            run = tool + ["-B", "test", "-Dmaven.test.failure.ignore=true", "-Djacoco.skip=true"]
        out.commands.append(shlex.join(run) + "  # with JaCoCo's and Auryn's agents in the test JVMs")
        if dry:
            return
        env = _env(r)
        t = junit_tools.tools(env, log)
        sources = _jvm_source_index(repo_root)
        includes = _jvm_includes(repo_root, cwd)
        # JaCoCo's agent first: Auryn's wraps the classes JaCoCo instrumented (see Wrap.java)
        # classdumpdir: the bytes each class ran as, for a class rewritten after compiling (a shadow
        # jar's relocation), whose compiled file no longer matches the run (see Analyze)
        dump = os.path.join(tmp, "dump")
        args = [f"-javaagent:{t.jacoco_agent}=output=none,includes={includes},classdumpdir={dump}",
                f"-javaagent:{t.auryn_agent}={includes}", f"-Dauryn.out={rec}",
                # one test at a time: coverage is read from probes every test shares (a system
                # property overrides junit-platform.properties)
                "-Djunit.jupiter.execution.parallel.enabled=false"]
        keep: list[str] = []
        if r.subset:
            keep = sorted(filter(None, (_jvm_test_id(repo_root, rid) for rid in (r.tests or ()))))
            with open(os.path.join(tmp, "keep"), "w") as fh:
                fh.write("".join(k + "\n" for k in keep))
            args.append(f"-Dauryn.keep={os.path.join(tmp, 'keep')}")
        if gradle:
            with open(init, "w") as fh:
                # single-quoted: Groovy interpolates `$` in a double-quoted string (`Lib$*`)
                fh.write(_GRADLE_INIT % ", ".join("'" + a.replace("\\", "\\\\").replace("'", "\\'") + "'" for a in args))
        else:  # every JVM Maven starts, the surefire forks too, whatever argLine the pom sets
            # quoted: the JVM splits the variable at spaces, and a cache or temp path may hold one
            env["JAVA_TOOL_OPTIONS"] = " ".join(filter(None, [env.get("JAVA_TOOL_OPTIONS", ""),
                                                              *(f'"{a}"' if " " in a else a for a in args)]))
        log(f"  running {'the test task' if gradle else 'mvn test'} once, each test's coverage apart"
            + (f" ({len(keep)} tests asked for)" if r.subset else ""))
        res = _sh(run, cwd, env, None)
        # Test failures don't fail the build (`maven.test.failure.ignore`, `ignoreFailures`): any
        # nonzero exit is something else -- a module that didn't compile -- and its results are partial.
        if res.returncode != 0:
            raise ValueError(f"{shlex.join(run)} exited with code {res.returncode}: {_tail(res.stdout + res.stderr)}")
        broken = sorted(f for f in os.listdir(rec) if f.endswith(".broken")) if os.path.isdir(rec) else []
        if broken:
            with open(os.path.join(rec, broken[0]), encoding="utf-8") as fh:
                raise ValueError(f"the recording is incomplete ({fh.read().strip()}): no coverage was replaced")
        listed, failed, skipped, finished = _jvm_events(rec)
        if not listed:
            raise ValueError(f"{shlex.join(run)} exited with code {res.returncode} and ran no JUnit Platform test "
                             f"(JUnit 4 needs junit-vintage-engine): {_tail(res.stdout + res.stderr)}")
        spec, cov = os.path.join(tmp, "spec"), os.path.join(tmp, "coverage.json")
        class_dirs = _jvm_class_dirs(cwd)
        if not class_dirs:  # a build directory of its own: no class file to read coverage against
            raise ValueError("found no compiled classes (target/classes, build/classes/...) after the build: "
                             "a custom build directory isn't supported yet, and its coverage would read as none")
        with open(spec, "w") as fh:
            fh.writelines(f"classes {d}\n" for d in class_dirs)
            fh.writelines(f"exec {os.path.join(rec, f)}\n" for f in sorted(os.listdir(rec)) if f.endswith(".exec"))
            fh.writelines(f"events {os.path.join(rec, f)}\n" for f in sorted(os.listdir(rec)) if f.endswith(".events"))
            fh.write(f"dump {dump}\n")
        ana = _sh([t.java, "-cp", os.pathsep.join(t.analyze_classpath), "auryn.junit.Analyze", spec, cov], cwd, env, None)
        if ana.returncode != 0:
            raise ValueError(f"analyzing the coverage failed: {_tail(ana.stderr or ana.stdout)}")
        with open(cov) as fh:
            analyzed = json.load(fh)
        tests, test_sources = analyzed["tests"], analyzed.get("classes", {})
        # a project class that ran from a class directory we didn't read: its coverage would be lost
        elsewhere = _jvm_unread_project_classes(analyzed.get("unmatched", ()), sources)
        if elsewhere:
            raise ValueError(f"{len(elsewhere)} project classes ran whose coverage can't be read -- built in a "
                             "directory not read (a custom build directory isn't supported yet), without debug "
                             f"info (-g:none), or changed since the run -- e.g. {elsewhere[0]}")
        rid_of = {jid: _jvm_runner_id(jid, sources, test_sources, repo_root) for jid in listed}
        unplaced = sorted(j for j, rid in rid_of.items() if rid is None)
        if unplaced:  # generated tests (under target/ or build/), say: left out, nothing would select them
            raise ValueError(f"{len(unplaced)} tests ran whose source file isn't in the repository "
                             f"(generated tests aren't supported yet), e.g. {unplaced[0]}")
        out.listed += sorted({rid for rid in rid_of.values() if rid})
        ran = [j for j in listed if rid_of[j] and j not in skipped and (not r.subset or j in keep)]
        n_skipped = 0
        for jid in sorted(skipped):  # none of its invocations ran: recorded, to run until one does
            if rid_of.get(jid) and (not r.subset or jid in keep):
                out.coverage.setdefault(rid_of[jid], {})
                out.unmeasured.append(rid_of[jid])
                n_skipped += 1
        out.measured += [rid_of[j] for j in ran]
        # a module whose tests ran but whose classes we found none of: built somewhere we don't read
        missing = _jvm_modules_without_classes(
            cwd, class_dirs, {os.path.join(repo_root, rid_of[j].split("::", 1)[0]) for j in ran})
        if missing:
            raise ValueError(f"found no compiled classes for {', '.join(missing)} after the build: "
                             "a custom build directory isn't supported yet")
        # every test that should have run has an outcome: one without (a test JVM that died, a
        # fork that never reported) has no coverage to tell from a test that covered nothing
        lost = [j for j in ran if j not in finished]
        if lost:
            raise ValueError(f"{len(lost)} tests have no recorded outcome (did a test JVM die?), e.g. {lost[0]}: "
                             f"{_tail(res.stdout + res.stderr)}")
        n_failed = 0
        for jid in ran:
            rid = rid_of[jid]
            lines = out.coverage.setdefault(rid, {})
            for src, ls in tests.get(jid, {}).items():
                path = _jvm_source(src, sources, repo_root)
                if path:
                    lines.setdefault(path, set()).update(ls)
            if jid in failed:
                out.failed.append(rid)
                n_failed += 1
        if ran and not r.subset and not any(out.coverage.get(rid_of[j]) for j in ran):
            raise ValueError(f"{len(ran)} tests ran and none covered a line of the compiled classes "
                             f"({', '.join(class_dirs)}): the classes the tests ran are elsewhere")
        # the failure rate is of the tests that ran; a suite all skipped still lists tests
        _check_runs(r, len(ran) or n_skipped, n_failed, out)


def _jvm_events(rec: str) -> tuple[list[str], set[str], set[str], set[str]]:
    """The tests the JVMs listed (each once), failed, skipped and ran, from the agents' `.events`
    files. A parameterized test is skipped only when none of its invocations ran."""
    listed: dict[str, None] = {}
    failed: set[str] = set()
    skipped: set[str] = set()
    ran: set[str] = set()
    for f in sorted(os.listdir(rec)) if os.path.isdir(rec) else []:
        if f.endswith(".events"):
            with open(os.path.join(rec, f), encoding="utf-8") as fh:
                for line in fh:
                    kind, _, jid = line.rstrip("\n").partition(" ")
                    if kind == "L":
                        listed[jid] = None
                    elif kind == "F":
                        failed.add(jid)
                    elif kind == "S":
                        skipped.add(jid)
                    elif kind == "R":
                        ran.add(jid)
    return list(listed), failed, skipped - ran, ran


def _jvm_source_index(repo_root: str) -> dict[str, list[str]]:
    """JVM source files by package path and name (`org/x/Foo.java` -> its repository paths): how
    class files and test ids name them."""
    index: dict[str, list[str]] = defaultdict(list)
    for rel, files in _walk(repo_root):
        for f in files:
            if f.endswith(_JVM_SOURCES):
                path = f"{rel}/{f}" if rel else f
                m = _JAVA_PACKAGE.search(_read(os.path.join(repo_root, path))[:8192])
                pkg = m.group(1).replace(".", "/") + "/" if m else ""
                index[pkg + f].append(path)
                index["*/" + f].append(path)  # by name alone: a Kotlin class in a file of another name
    return index


def _jvm_source(src: str, index: dict[str, list[str]], repo_root: str = "") -> str | None:
    """The repository path of a source as the analyzer names it: `pkg/Foo.java`, or
    `CLASSDIR!pkg/Foo.java` with the class directory it was compiled into. When several modules hold
    `pkg/Foo.java`, the one the class directory belongs to (the longest shared path); None when the
    file isn't the project's. Raises when it can't tell which: dropping it would lose coverage."""
    classdir, _, rel = src.rpartition("!")
    paths = index.get(rel, [])
    # a copy kept as a test resource (Kafka's test plugins copy real classes) is data, not what the
    # build compiled: the real source wins
    paths = [p for p in paths if not _jvm_resource(p, rel)] or paths
    if len(paths) <= 1 or not classdir:
        return paths[0] if len(paths) == 1 else None
    where = os.path.relpath(classdir, repo_root).replace(os.sep, "/").split("/")

    def shared(path: str) -> int:
        return len(os.path.commonprefix([path.split("/"), where]))

    best = max(shared(p) for p in paths)
    found = [p for p in paths if shared(p) == best]
    if len(found) > 1:
        # several modules under the same parent (Kafka's streams/upgrade-system-tests-NN/src/test/...
        # beside streams/src/testFixtures/...): the build's source-set directory names the source set
        # it compiled (build/classes/java/testFixtures -> src/testFixtures/)
        source_set = _jvm_source_set(classdir)
        sets = [_jvm_source_set_of(p, rel) for p in found]
        named = [p for p, s in zip(found, sets) if s == source_set] if source_set and None not in sets else []
        found = named or found
    if len(found) > 1:
        raise ValueError(f"{rel} (compiled into {classdir}) could be any of {', '.join(sorted(found))}")
    return found[0]


def _jvm_runner_id(jid: str, index: dict[str, list[str]], classes: dict[str, list[str]] | None = None,
                   repo_root: str = "") -> str | None:
    """`org.x.FooTest$Inner#method` -> `src/test/java/org/x/FooTest.java::FooTest::Inner::method`: the
    file the class was compiled from (`classes`, from its class file: it need not be named after the
    class), else the file named after it."""
    cls, _, method = jid.partition("#")
    top, *inner = cls.split("$")
    pkg, _, name = top.rpartition(".")
    names = [name, *inner, *([method] if method else [])]
    compiled = (classes or {}).get(cls) or (classes or {}).get(top) or []
    paths = {path for src in compiled if (path := _jvm_source(src, index, repo_root))}
    if len(paths) > 1:
        raise ValueError(f"test class {cls} is compiled from several files: {', '.join(sorted(paths))}")
    if paths:
        return "::".join([paths.pop(), *names])
    for ext in _JVM_SOURCES:
        path = _jvm_source((pkg.replace(".", "/") + "/" if pkg else "") + name + ext, index)
        if path:
            return "::".join([path, *names])
    return None


def _jvm_test_id(repo_root: str, rid: str) -> str | None:
    """The inverse of `_jvm_runner_id`: the id JUnit is told to run, the package read from the file."""
    path, names = test_impact._split_runner_id(rid)
    if not path.endswith(_JVM_SOURCES) or not names:
        return None
    m = _JAVA_PACKAGE.search(_read(os.path.join(repo_root, path))[:8192])
    cls = (m.group(1) + "." if m else "") + "$".join(names[:-1] if len(names) > 1 else names)
    return f"{cls}#{names[-1]}" if len(names) > 1 else cls


_JVM_TYPE_DECL = re.compile(r"(?<![\w$@])(?:class|interface|enum|record|object)\s+([A-Za-z_$][\w$]*)")


def _jvm_includes(repo_root: str, cwd: str) -> str:
    """JaCoCo's `includes`: the project's own top-level packages (`org.x.*:com.y.*`), so a JVM the
    build starts for itself (Maven's, a compiler's) instruments none of its own classes."""
    tops = set()
    for rel, files in _walk(cwd):
        for f in files:
            if f.endswith(_JVM_SOURCES):
                m = _JAVA_PACKAGE.search(_read(os.path.join(cwd, rel, f))[:8192])
                if m:
                    tops.add(".".join(m.group(1).split(".")[:2]) + ".*")
                else:  # the default package: every class the file declares, with its nested and local ones
                    stem = f.rsplit(".", 1)[0]
                    names = {stem, stem + "Kt"} | set(_JVM_TYPE_DECL.findall(_read(os.path.join(cwd, rel, f))))
                    tops.update(n for name in names for n in (name, name + "$*"))
    return ":".join(sorted(tops)) or "*"


# Classes made at run time, with no class file: Spring's and other CGLIB proxies (`Foo$$SpringCGLIB$$0`),
# lambdas (`Foo$$Lambda`), ByteBuddy, Hibernate, Mockito and Javassist subclasses. Their code is
# generated, not the project's source; the class they stand in for has its own class file and coverage.
# By each generator's marker: a bare `$$` is also in compiled classes (Scala's `A$$anon$1`, Kotlin's
# `A$run$$inlined$map$1`), which have class files and must not be let off.
_JVM_GENERATED = re.compile(r"\$\$(?:SpringCGLIB|EnhancerBy\w*CGLIB|FastClassBy\w*CGLIB|Lambda)|\$\$_javassist_"
                            r"|\$ByteBuddy\$|\$HibernateProxy\$|\$MockitoMock\$")


# Where a JVM source sits: the first standard root above its package path (or anywhere in its path,
# for a file outside its package's folders or found by name alone): src/<set>/<language>/ for a
# source set's code, src/<set>/resources/ for data -- Kafka's test plugins keep copies of real
# classes there, compiled while tests run. Folders below a root (a package's own, `org/src/main/`)
# are never read as one. The source-set tie-break needs a language root right above the package
# path: any other layout (a custom root) leaves the ambiguity.
_JVM_SOURCE_LAYOUT = re.compile(r"(?:^|/)src/([^/]+)/(java|kotlin|scala|groovy|resources)/")
_JVM_LANGUAGE_ROOT = re.compile(r"(?:^|/)src/([^/]+)/(?:java|kotlin|scala|groovy)/$")


def _jvm_above_package(path: str, key: str) -> str | None:
    if key.startswith("*/") or not (path == key or path.endswith("/" + key)):
        return None
    return path[:len(path) - len(key)]


def _jvm_resource(path: str, key: str) -> bool:
    """A copy kept as data: the first standard root above its package path is a resource folder."""
    above = _jvm_above_package(path, key)
    m = _JVM_SOURCE_LAYOUT.search(path if above is None else above)
    return bool(m and m.group(2) == "resources")


def _jvm_source_set_of(path: str, key: str) -> str | None:
    above = _jvm_above_package(path, key)
    m = _JVM_LANGUAGE_ROOT.search(above) if above is not None else None
    return m.group(1) if m else None


# the source set a class directory holds: Gradle's build/classes/<language>/<set>, Maven's
# target/classes and target/test-classes
_JVM_CLASSDIR_SET = re.compile(r"(?:^|/)build/classes/[^/]+/([^/]+)/?$")
_MAVEN_CLASSDIR_SET = {"classes": "main", "test-classes": "test"}


def _jvm_source_set(classdir: str) -> str | None:
    norm = classdir.replace(os.sep, "/").rstrip("/")
    m = _JVM_CLASSDIR_SET.search(norm)
    if m:
        return m.group(1)
    parent, _, last = norm.rpartition("/")
    return _MAVEN_CLASSDIR_SET.get(last) if parent.rpartition("/")[2] == "target" else None


def _jvm_unread_project_classes(unmatched, sources: dict) -> list[str]:
    """The classes that ran without a class file read whose source is the project's: built somewhere
    not read, or changed since the run. Classes made at run time (see _JVM_GENERATED) aren't, nor
    those compiled at run time from sources kept as test resources."""
    def project(key):
        return any(not _jvm_resource(p, key) for p in sources.get(key, ()))
    return sorted(n for n in unmatched if not _JVM_GENERATED.search(n) and (
        any(project(n.split("$")[0] + ext) for ext in (".java", ".kt", ".groovy", ".scala"))
        or (n.endswith("Kt") and project(n[:-2] + ".kt"))))


# a type a source declares, wherever it is (after annotations, modifiers, ...): linear, and a
# false match only names a class file that won't be there
_JVM_TYPE = re.compile(r"\b(?:class|interface|enum|record|object|trait)\s+([\w$]+)")
_JVM_SOURCE_ROOT = re.compile(r"(^|/)src/[^/]+/(java|kotlin|scala|groovy)/")


def _jvm_modules_without_classes(cwd: str, class_dirs: list[str], test_files: set[str]) -> list[str]:
    """The modules of `test_files` -- tests that ran -- whose compiled classes none of
    `class_dirs` holds: built somewhere we don't read, so their coverage would be lost. A test is
    found by a class file of a type it declares (its package and type name, in any class
    directory), whatever the layout: a module configured from the root's build file (Kafka's), test
    sources another project compiles, a package named `src`. Failing that, a class directory in the
    build folder (build/ or target/) of any folder above the test counts. Tests outside `cwd`, or
    the run didn't include, aren't checked."""
    out = set()
    top = os.path.abspath(cwd)
    roots = [os.path.abspath(c) for c in class_dirs]
    for f in test_files:
        f = os.path.abspath(f)
        if not f.startswith(top + os.sep):
            continue
        text = ""
        with contextlib.suppress(OSError):
            with open(f, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        m = re.search(r"^\s*package\s+([\w.]+)", text, re.M)
        pkg = m.group(1).split(".") if m else []
        names = set(_JVM_TYPE.findall(text)) | {os.path.splitext(os.path.basename(f))[0]}
        if any(os.path.exists(os.path.join(c, *pkg, n + ".class")) for c in roots for n in names):
            continue
        # else a class directory in the build folder of a folder on the way up to, and including,
        # the nearest one with a build file (a root build file may configure the module below it)
        d, owned = os.path.dirname(f), False
        while d.startswith(top) and not owned:
            owned = any(c.startswith((os.path.join(d, "target") + os.sep, os.path.join(d, "build") + os.sep)) for c in roots)
            if any(os.path.exists(os.path.join(d, b)) for b in ("pom.xml", "build.gradle", "build.gradle.kts")):
                break
            d = os.path.dirname(d)
        if not owned:  # named by its module: the folder holding its outermost src/<set>/<language>/
            rel = os.path.relpath(f, top).replace(os.sep, "/")
            m = _JVM_SOURCE_ROOT.search(rel)
            out.add(rel[:m.start()] or "." if m else os.path.dirname(rel) or ".")
    return sorted(out)


def _jvm_class_dirs(cwd: str) -> list[str]:
    """The build's compiled classes: Maven's `target/classes` and `target/test-classes`, Gradle's
    `build/classes/<language>/<source set>`, in every module."""
    found = []
    for dirpath, dirnames, _ in os.walk(cwd):
        dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", ".gradle") and not d.startswith(".")]
        parts = dirpath.replace(os.sep, "/").split("/")
        if parts[-2:-1] == ["target"] and parts[-1] in ("classes", "test-classes"):
            found.append(dirpath)
            dirnames[:] = []
        elif len(parts) >= 4 and parts[-4:-2] == ["build", "classes"]:
            found.append(dirpath)
            dirnames[:] = []
    return found



# -- .NET: Microsoft.Testing.Platform test applications (xUnit v3) ---------------------------------
_DOTNET_PROJECTS = (".csproj", ".fsproj", ".vbproj")
COVERAGE_FORMAT = "xml"  # what each class's report becomes: Microsoft's XML coverage; "cobertura" works too


def _dotnet_projects(cwd: str, r: Runner) -> list[str]:
    """The runner's test projects: the project files its `projects` globs match (a folder stands
    for the project files in it), minus those `exclude` matches; relative to the runner's root."""
    found: list[str] = []
    for pattern in r.projects:
        for hit in sorted(glob.glob(os.path.join(cwd, pattern), recursive=True)):
            files = [hit] if hit.endswith(_DOTNET_PROJECTS) else sorted(
                os.path.join(hit, f) for f in os.listdir(hit) if f.endswith(_DOTNET_PROJECTS)) if os.path.isdir(hit) else []
            found += [os.path.relpath(f, cwd).replace(os.sep, "/") for f in files]
    out = []
    for p in dict.fromkeys(found):
        if not any(fnmatch.fnmatch(p, x) or fnmatch.fnmatch(posixpath.dirname(p), x.rstrip("/")) for x in r.exclude):
            out.append(p)
    return out


def _dotnet(repo_root: str, r: Runner, out: Collected, dry: bool, log) -> None:
    """Each test class runs alone, in a process of its own, under `dotnet-coverage collect`, against
    assemblies `dotnet-coverage instrument` rewrote: a class's coverage holds all it ran, its fixtures
    and whatever the process sets up once (a cache, a singleton), so a class is the test. Its report
    is converted to Microsoft's XML coverage format. Its runner id is `path/File.cs::Class` (`::Outer::Inner` for a nested
    class)."""
    cwd = os.path.join(repo_root, r.root)
    env = _env(r, {"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "MSBUILDDISABLENODEREUSE": "1",
                   **dotnet_tools.COVERAGE_ENV})
    projects = _dotnet_projects(cwd, r)
    extra = shlex.split(r.args or "")
    if r.build:
        out.commands += [f"dotnet build {p}" + (f" -f {r.framework}" if r.framework else "") for p in projects]
    out.commands += ["dotnet-coverage instrument <each assembly with symbols>",
                     "dotnet-coverage collect -f coverage -- dotnet exec <test application> --filter-class <class>"
                     "  # each test class alone",
                     f"dotnet-coverage merge -f {COVERAGE_FORMAT} <its report>"]
    if dry:
        return
    if not projects:
        raise ValueError(f"no project file matches {r.projects}" + (f" (less {r.exclude})" if r.exclude else ""))
    dotnet = dotnet_tools.find_dotnet(env)
    for p in projects if r.build else ():
        res = _sh([dotnet, "build", p, "-nologo", "-v:q", "-nr:false", *(["-f", r.framework] if r.framework else [])],
                  cwd, env, None)
        if res.returncode != 0:
            raise ValueError(f"dotnet build {p} exited with code {res.returncode}: {_tail(res.stdout + res.stderr)}")
    apps = [dotnet_tools.evaluate(dotnet, p, cwd, env, r.framework) for p in projects]
    tool = dotnet_tools.coverage_tool(dotnet, env, log)
    index = dotnet_tools.source_index(repo_root)
    listed, work, sliced = _dotnet_list(r, out, apps, index, dotnet, env, log)  # before instrumenting
    # every assembly a test project builds, in each application's folder (each needs its symbols),
    # and any other there with symbols beside it: a library referenced as a file may be built from
    # the repository too (one that isn't covers nothing in it, and costs only the instrumenting)
    # ...and in that of every other application the repository builds: a test may start one as a
    # process (a server, an older version of a service), which runs the repository's code from its
    # own folder; instrumented there too, its coverage reaches the class's report as any child
    # process of the run does
    files, missing = set(), set()
    tests_at = {os.path.dirname(a.path) for a in apps}
    others = [os.path.join(folder, f[:-len(".runtimeconfig.json")] + ".dll")
              for folder in dotnet_tools.app_folders(repo_root, r.framework) if folder not in tests_at
              for f in os.listdir(folder) if f.endswith(".runtimeconfig.json")]
    for app in [a.path for a in apps] + others:
        folder = os.path.dirname(app)
        built = {f for f in dotnet_tools.project_assemblies(app) if os.path.exists(os.path.join(folder, f))}
        missing |= {f for f in built if not os.path.exists(os.path.join(folder, os.path.splitext(f)[0] + ".pdb"))}
        files |= {os.path.join(folder, f) for f in built - missing}
        files |= {os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".dll")
                  and os.path.exists(os.path.join(folder, f[:-4] + ".pdb"))}
    files, missing = sorted(files), sorted(missing)
    if missing:  # a library with no symbols gets no coverage: no change to it would select its tests
        raise ValueError(f"no debug symbols (.pdb) beside {', '.join(missing[:5])}{' and more' if len(missing) > 5 else ''}: "
                         "build the projects with portable symbols (not DebugType=none or embedded)")
    log(f"  {len(listed)} test classes listed; instrumenting {len(files)} assemblies, then running each "
        f"class alone, {r.jobs or os.cpu_count()} at a time")
    # the originals of the assemblies it rewrites, kept apart: removed only once they are back
    backups = tempfile.mkdtemp(prefix="auryn-dotnet-originals-")
    with tempfile.TemporaryDirectory(prefix="auryn-cov-", ignore_cleanup_errors=True) as tmp:
        # its long form: given a Windows 8.3 short name (C:\Users\RUNNER~1\...), `dotnet-coverage merge`
        # writes an empty report
        tmp = os.path.realpath(tmp)
        try:
            settings = dotnet_tools.write_settings(tmp)
            dotnet_tools.instrument(tool, files, backups, env, settings)
            _dotnet_run(r, out, log, apps, work, listed, tool, dotnet, env, extra, tmp, repo_root, settings, sliced)
        finally:
            try:
                dotnet_tools.restore(backups)
            except OSError as e:
                raise ValueError(f"couldn't put the original test assemblies back ({e}): they are in {backups}, "
                                 "listed in its backups.txt (backup, original); or rebuild the projects") from e
            shutil.rmtree(backups, ignore_errors=True)


def _report_files(path: str) -> list[str]:
    """The source files a converted report names (with hits or not), for a diagnostic."""
    import xml.etree.ElementTree as ET

    seen: dict[str, None] = {}
    try:
        for _, el in ET.iterparse(path, events=("end",)):
            if el.tag in ("class", "source_file"):  # Cobertura's, Microsoft XML's
                seen.setdefault(el.get("filename") or el.get("path") or "", None)
                el.clear()
            elif el.tag == "function":
                el.clear()
    except ET.ParseError:
        pass
    return [f for f in seen if f]


_MTP_ZERO_TESTS = 8  # Microsoft.Testing.Platform's exit code when no test matched


def _dotnet_list(r: Runner, out: Collected, apps, index, dotnet: str, env: dict, log=print):
    """The test classes of every application, by runner id, those to run (`want`), and those `sliced`:
    classes the runner's `query` lists some tests of, not all (another runner may run the rest)."""
    listed: dict[str, set[str]] = {}            # runner id -> the methods listed under it
    sliced: set[str] = set()                    # with a query: classes it lists part of, in some application
    work: list[tuple[int, str, str, frozenset]] = []  # (app, class, runner id, the methods it lists)
    unplaced: list[str] = []
    unnamed: list[str] = []  # tests listed without their class (a DisplayName)
    for k, app in enumerate(apps):
        # every test the project has, its own filter aside: one it filters out here (a platform's)
        # may run in another job, so its class is marked to run on every change
        query = ["--filter-query", f"/{r.query}"] if r.query else []
        # xUnit refuses a query next to a simple filter, and ORs two queries (one would widen the class's)
        own = [a for a in (*app.args, *shlex.split(r.args or "")) if a.startswith("--filter-")]
        if r.query and own:
            raise ValueError(f"{app.project}: its test arguments filter with {own[0]}, which can't go with the "
                             f"runner's `query`: put that filter in the query instead")
        res = _sh([dotnet, "exec", app.path, "--list-tests", "--method-display", "classAndMethod", *query],
                  os.path.dirname(app.path), env, r.timeout)
        before = len(unnamed)
        classes = dotnet_tools.parse_listing(res.stdout, unnamed)
        if r.query:  # a class in no namespace is queried by `*`: no other class may answer to its name
            names = Counter(c.split("+", 1)[0].rpartition(".")[2] + c.partition("+")[1] + c.partition("+")[2]
                            for c in classes)
            clash = sorted(c for c in classes if "." not in c.split("+", 1)[0] and names[c] > 1)
            if clash:
                raise ValueError(f"{app.project}: test class {clash[0]} is in no namespace and another class has its "
                                 f"name: a query can't run it alone")
        # 8: the platform found no test, as a query can match none of a project's: nothing to run here
        if res.returncode != 0 and not (res.returncode == _MTP_ZERO_TESTS and not classes):
            raise ValueError(f"{app.project}: --list-tests exited with code {res.returncode}: {_tail(res.stdout + res.stderr)}")
        near = posixpath.normpath(posixpath.join(r.root, posixpath.dirname(app.project)))
        if r.query and classes:  # the application's whole list: which classes the query cuts in two
            whole = _sh([dotnet, "exec", app.path, "--list-tests", "--method-display", "classAndMethod"],
                        os.path.dirname(app.path), env, r.timeout)
            if whole.returncode != 0:
                raise ValueError(f"{app.project}: --list-tests exited with code {whole.returncode}: "
                                 f"{_tail(whole.stdout + whole.stderr)}")
            unnamed_all: list[str] = []
            every = dotnet_tools.parse_listing(whole.stdout, unnamed_all)
            rows, rows_all = dotnet_tools.listing_rows(res.stdout), dotnet_tools.listing_rows(whole.stdout)
            # a test the query left out that has no class of its own (a DisplayName): any class may be cut
            blind = len(unnamed_all) > len(unnamed) - before
            for cls, methods in classes.items():
                # by rows: a query may take some of a theory's rows (a trait on a data row)
                if blind or every.get(cls, set()) - methods or rows_all[cls] != rows[cls]:
                    if rid := dotnet_tools.test_id(index, cls, near):
                        sliced.add(rid)
        for cls, methods in sorted(classes.items()):
            rid = dotnet_tools.test_id(index, cls, near)
            if rid is None:
                unplaced.append(cls)
                continue
            listed.setdefault(rid, set()).update(methods)
            if r.want(rid):
                work.append((k, cls, rid, frozenset(methods)))
    if unnamed:
        log(f"  {r.name}: {len(unnamed)} tests listed by a display name without their class (e.g. `{unnamed[0]}`): "
            f"their classes run whole with their other tests, or count as unlisted")
    if unplaced:  # their tests would never be selected
        raise ValueError(f"{len(unplaced)} test classes whose source file wasn't found (a generated class?), "
                         f"e.g. {unplaced[0]}")
    out.listed += sorted(listed)
    return listed, work, frozenset(sliced)


@functools.lru_cache(maxsize=2)
def _static_skips(repo_root: str) -> dotnet_tools.StaticSkips:
    return dotnet_tools.StaticSkips(repo_root)  # once for every runner of a recording


def _dotnet_run(r, out, log, apps, work, listed, tool, dotnet, env, extra, tmp, repo_root, settings,
                sliced=frozenset()) -> None:
    paths = test_impact._RepoPaths(repo_root)
    # tests a source attribute skips everywhere (`Skip = "..."`, [Ignore]): they leave a class whole
    static = _static_skips(repo_root)

    def one(item):
        n, (k, cls, rid, methods) = item
        app = apps[k]
        folder = os.path.join(tmp, f"c{n}")
        os.makedirs(folder)
        report, converted = os.path.join(folder, "run.coverage"), os.path.join(folder, "coverage.xml")
        # the binary report, converted after to Microsoft's XML format (`merge -f xml`): Cobertura holds
        # the same lines but takes ~3.5 times as long to write (`collect -f cobertura` far longer still)
        cmd = [tool, "collect", "--nologo", "-s", settings, "-f", "coverage", "-o", report, "--",
               dotnet, "exec", app.path, *app.args,
               *(["--filter-query", _class_query(cls, r.query)] if r.query else ["--filter-class", cls]),
               "--report-xunit-junit",
               "--report-xunit-junit-filename", "junit.xml", "--results-directory", folder, *extra]
        start = time.monotonic()
        try:
            res = _sh(cmd, os.path.dirname(app.path), env, r.timeout)
            code, text = res.returncode, res.stdout + res.stderr
        except subprocess.TimeoutExpired:
            code, text = None, f"timed out after {r.timeout} s"
        secs = time.monotonic() - start
        junit = os.path.join(folder, "junit.xml")
        outcomes = dotnet_tools.read_junit(junit) if os.path.exists(junit) else None
        cov = seen = None
        if os.path.exists(report):
            try:
                conv = _sh([tool, "merge", "--nologo", report, "-f", COVERAGE_FORMAT, "-o", converted], folder,
                           env, r.timeout)
                why = None if conv.returncode == 0 and os.path.exists(converted) else \
                    f"exited with code {conv.returncode}: {_tail(conv.stdout + conv.stderr)}"
            except subprocess.TimeoutExpired:
                why = f"timed out after {r.timeout} s"
            if why is None:
                seen = {}
                cov = test_impact.read_coverage_file(converted, paths, seen)
                if not cov:  # say what it named instead: sources outside the repository, or none
                    names = _report_files(converted)
                    text += f"\nits report names {len(names)} source files" + (f", e.g. {names[0]}" if names else "")
            else:  # no coverage: the class counts as failed, the others keep theirs
                code = None
                log(f"  {rid}: converting its coverage report (dotnet-coverage merge -f {COVERAGE_FORMAT}) {why}")
        shutil.rmtree(folder, ignore_errors=True)  # reports run to tens of MB each
        # every test this application lists of the class ran here (another application's run of
        # one doesn't stand for this one's: a linked class may run other code in each)
        # (in a class the query cuts in two, a row it left out may be the one a source attribute skips)
        excused = static.excused(rid, outcomes) if outcomes is not None and rid not in sliced else set()
        whole = outcomes is not None and not (methods - outcomes.ran - excused) and not (outcomes.skipped - excused)
        seen_by[n] = seen
        return k, rid, cov, outcomes, code, text, secs, whole

    seen_by: dict[int, dict[str, bool] | None] = {}  # each class run's report's files (read_coverage_file)
    results = _parallel(one, list(enumerate(work)), r.jobs, log, "test classes")
    zero = _Untested()
    for n in range(len(work)):
        zero.add(seen_by.get(n))
    measured: dict[str, float] = {}
    by_id: dict[str, list] = defaultdict(list)  # one class may run in several projects (shared sources)
    for k, rid, hits, outcomes, code, text, secs, whole in results:
        by_id[rid].append((k, hits, outcomes, code, text, secs, whole))
    failed = blind = 0
    hint = ""  # the first such class's last output lines
    for rid, runs in sorted(by_id.items()):
        lines: dict[str, set[int]] = {}
        ran: set[str] = set()
        skipped: set[str] = set()  # a method with a case skipped here (a theory's), which may run elsewhere
        excused: set[str] = set()  # ...but not one a source attribute skips everywhere
        bad = False
        for k, hits, outcomes, code, text, secs, _ in runs:
            for path, ls in (hits or {}).items():
                lines.setdefault(path, set()).update(ls)
            # exit code 8: no test ran (all skipped or filtered out here), which `ran` tells
            if outcomes is None or code is None or outcomes.failed or (code != 0 and (code != 8 or outcomes.ran)):
                bad = True  # a failing test, or a process that died or failed after its tests: partial coverage
                if outcomes is None:
                    log(f"  {rid} ({apps[k].project}): no test report, exit code {code}:{_tail(text, 8)}")
            elif not hits and outcomes.ran:
                blind += 1  # passed with nothing covered in the repository: no report, or no symbols
                hint = hint or _tail(text, 2)
                log(f"  {rid}: tests ran but covered no line of the repository{_tail(text, 2)}")
                log(f"  {rid}: tests ran but no coverage was written")
            if outcomes is not None:
                ran |= outcomes.ran
                skipped |= outcomes.skipped
                excused |= static.excused(rid, outcomes) if rid not in sliced else set()
        _merge_coverage(out.coverage, {rid: lines})  # another runner may run the class too
        if bad:
            # failed, selected on every change: its reports (above) still count -- not one with no test
            # report (what ran is unknown); one that skipped or didn't run a test is told below
            if any(run[2] is None for run in runs):
                zero.add({}, False)
            out.failed.append(rid)
            failed += 1
        elif all(code == 0 for _, _, _, code, _, _, _ in runs):
            measured[rid] = sum(run[5] for run in runs)  # (k, hits, outcomes, code, text, secs, whole)
        if not ran and not (listed[rid] - excused) and all(run[-1] for run in runs):  # skipped everywhere
            zero.add({}, False)  # it ran nothing: what it tests is unknown
            out.measured.append(rid)
        elif not ran or listed[rid] - ran - excused or skipped - excused or not all(run[-1] for run in runs):
            zero.add({}, False)
            out.unmeasured.append(rid)  # some (or none) ran: those that didn't (a platform's, a skip) may elsewhere
            if rid in sliced:  # another runner measuring its other tests whole doesn't make it whole
                out.unrecorded.append(rid)
        else:
            out.measured.append(rid)
    zero.into(out, r)
    _record_times(out, r.name, sorted(by_id), measured)
    if blind:
        out.errors.append(f"{r.name}: {blind} test classes ran but covered no line of the repository "
                          f"(dotnet-coverage wrote no report, or the assemblies' symbols name other sources):{hint}")
    _check_runs(r, len(by_id), failed, out)
