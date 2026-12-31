"""The test-impact (TIA) stages of the benchmark: what the GitHub Action runs, through the same CLI.

    tia_ingest   `auryn ingest repo --ref` of each project at its corpus commit
    tia_collect  `auryn coverage collect`: the whole suite once, each test's coverage apart
    tia_select   per scenario (corpus.py TIA_SCENARIOS, one commit each): copy the graph, ingest the
                 commit into the copy, `auryn tests-for` base..commit -- the action's pull-request job

Projects live in the corpus under `tia/<name>/` (a pytest project, a Go module, a Maven/JUnit build), with the scenarios in
`tia/scenarios.json`. The commands run in-process (`auryn.cli.cli`), so cachegrind counts them, against
a second embedded FalkorDB that listens on a loopback port: they reach it with `--host/--port`, the
way the action reaches a remote graph, and need nothing of Auryn's internals. The commands are the
action's: `ingest repo --ref`, `coverage collect`, `graph copy --replace`, `tests-for --json`,
`graph delete`.

Besides the usual counts, these stages report:
  * test_runs        tests the collect ran (a suite run twice, or a test run per process, shows here)
  * tests_selected   tests selected over all scenarios (any growth is gated: over-selection is cost);
                     a pytest test by its parameter cases, as the selection plugin runs them
                     (`tests-for --pytest-plugin`, the action's way): a test selected whole counts
                     every case pytest lists of it, one selected by case only those it keeps
  * tests_missed     tests that FAIL at a scenario's commit but weren't selected: must be 0, always
  * runner_instructions (run.py, under cachegrind) CPU instructions of the Python processes the
                     collect starts -- pytest with coverage, Auryn's plugins, the coverage reader.
                     The JVMs a Maven build starts aren't measured (a JVM under valgrind takes
                     too long): the Java project is gated on tests_selected and tests_missed.
"""

from __future__ import annotations

import ast
import concurrent.futures
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterable

STAGES = ("tia_ingest", "tia_collect", "tia_select")
HERE = pathlib.Path(__file__).resolve().parent
CHILD = HERE / "tia_child"  # sitecustomize + pytest plugin for the processes the collect starts
_GIT = ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.com"]
_DATES = {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run([*_GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=dict(os.environ, **_DATES)).stdout.strip()


def _kind(repo: pathlib.Path) -> str:
    if (repo / "go.mod").exists():
        return "go"
    if (repo / "pom.xml").exists():
        return "maven"
    if any((repo / f).exists() for f in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py")):
        return "pytest"
    raise RuntimeError(f"{repo}: neither a Go module, a Maven build nor a pytest project")


class Tia:
    """The TIA projects of one harness run: their checkouts under WORK/tia, their graphs in WORK/tia.rdb."""

    def __init__(self, work: pathlib.Path, corpus_src: pathlib.Path) -> None:
        self.root = work / "tia"
        self.src = corpus_src / "tia"
        self.client = None
        self.port = 0
        self.meter = None

    @property
    def present(self) -> bool:
        return (self.src / "scenarios.json").exists()

    def projects(self) -> list[str]:
        return sorted({s["project"] for s in self.scenarios()})

    def scenarios(self) -> list[dict]:
        return json.loads((self.src / "scenarios.json").read_text())

    def setup(self) -> None:
        """Each project a git repo: the corpus commit on `main`, each scenario a commit on top of it
        (branch `s/<name>`). Fixed dates: the shas repeat run to run, and land in the graph."""
        for name in self.projects():
            repo = self.root / name
            shutil.copytree(self.src / name, repo)
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "corpus")
        for s in self.scenarios():
            repo = self.root / s["project"]
            _git(repo, "checkout", "-q", "-b", f"s/{s['name']}", "main")
            for rel, old, new in s["edits"]:
                text = (repo / rel).read_text()
                if text.count(old) != 1:
                    raise RuntimeError(f"scenario {s['name']}: {old!r} occurs {text.count(old)} times in {rel}")
                (repo / rel).write_text(text.replace(old, new))
            _git(repo, "commit", "-qam", s["name"])
            _git(repo, "checkout", "-q", "main")

    # -- the database -------------------------------------------------------------------------------

    def start(self, meter_cls=None) -> None:
        """The TIA graphs' own embedded server, on a free loopback port (a fresh one per process: the
        cachegrind processes run side by side). `meter_cls`: harness._DbMeter, natively."""
        from auryn.core.graph_client import open_embedded

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.client = open_embedded(str(self.root.parent / "tia.rdb"), serverconfig={"port": str(self.port)})
        if meter_cls is not None:
            import falkordb

            # The CLI talks to the server with falkordb-py's own client: meter that class.
            self.meter = meter_cls(falkordb.FalkorDB(host="127.0.0.1", port=self.port).select_graph("tia_meter"))

    def save(self) -> None:
        if self.client is not None:
            self.client.connection.save()

    def stop(self) -> None:
        if self.client is not None:
            with contextlib.suppress(Exception):
                self.client.connection.shutdown(nosave=True)

    def graphs(self):
        return [self.client.select_graph(f"tia_{p}") for p in self.projects()]

    # -- the CLI ------------------------------------------------------------------------------------

    def cli(self, *args: str, graph: str, ok: tuple[int, ...] = (0,)) -> str:
        """One `auryn` command, in this process. Its stdout is returned; a failure raises (a command
        that failed would read as less work)."""
        from auryn.cli import cli

        out = io.StringIO()
        os.environ["AURYN_GRAPH"] = graph
        code = 0
        try:
            with contextlib.redirect_stdout(out):
                cli(list(args), standalone_mode=False)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
        except Exception as e:  # click.ClickException and the like: a broken stage
            raise RuntimeError(f"auryn {' '.join(args)} failed: {e}\n{out.getvalue()[-2000:]}") from e
        finally:
            os.environ.pop("AURYN_GRAPH", None)
        if code not in ok:
            raise RuntimeError(f"auryn {' '.join(args)} exited {code}\n{out.getvalue()[-2000:]}")
        return out.getvalue()

    def _conn(self) -> list[str]:
        return ["--host", "127.0.0.1", "--port", str(self.port)]

    def _ingest(self, project: str, ref: str, graph: str) -> None:
        out = self.cli("ingest", *self._conn(), "repo", str(self.root / project), "--ref", ref, "--project-name",
                       project, "--trigger", "manual", "--deep", "off", graph=graph)
        # A failed language exits non-zero; a failed post-ingest hook is only reported, in the summary's
        # `enrichments: {...}` line -- and would read as less work.
        for line in out.splitlines():
            if line.strip().startswith("enrichments: "):
                hooks = ast.literal_eval(line.strip()[len("enrichments: "):])
                failed = {k: v["error"] for k, v in hooks.items() if isinstance(v, dict) and v.get("error")}
                if failed:
                    raise RuntimeError(f"ingest of {project} at {ref[:12]}: hooks failed: {failed}")

    # -- the stages ---------------------------------------------------------------------------------

    def ingest(self) -> dict:
        for p in self.projects():
            self._ingest(p, _git(self.root / p, "rev-parse", "main"), f"tia_{p}")
        return {}

    def collect(self) -> dict:
        runs = self.root.parent / "tia-test-runs"
        runs.unlink(missing_ok=True)
        # Only for the processes the collect starts (os.environ is what Auryn hands its runners, less
        # its own AURYN_* settings): the plugin counts the tests pytest runs; sitecustomize switches
        # cachegrind on in each Python child when run.py asks (BENCH_CHILD_VGMARK).
        extra = {"PYTHONPATH": os.pathsep.join(filter(None, [str(CHILD), os.environ.get("PYTHONPATH")])),
                 "PYTEST_ADDOPTS": " ".join(filter(None, [os.environ.get("PYTEST_ADDOPTS"), "-p auryn_bench_child"])),
                 "BENCH_TEST_RUNS": str(runs)}
        saved = {k: os.environ.get(k) for k in extra}
        os.environ.update(extra)
        try:
            for p in self.projects():
                self.cli("coverage", "collect", "--path", str(self.root / p), *self._conn(), "--jobs", "1",
                         graph=f"tia_{p}")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return {"test_runs": sum(int(n) for n in runs.read_text().split())} if runs.exists() else {}

    def select(self) -> dict:
        """Each scenario as the action's pull-request job sees it: copy the graph, ingest the commit
        into the copy, select, drop the copy."""
        selected = 0
        self._chosen: dict[str, tuple[set[str], bool]] = {}
        detail: dict[str, dict] = {}
        for s in self.scenarios():
            repo, name = self.root / s["project"], s["name"]
            base, head = _git(repo, "rev-parse", "main"), _git(repo, "rev-parse", f"s/{name}")
            graph = f"tia_{s['project']}_pr"
            self.cli("graph", "copy", f"tia_{s['project']}", graph, "--replace", *self._conn(), graph=graph)
            _git(repo, "checkout", "-q", f"s/{name}")
            # pytest's selection as the action hands it on: with the plugin, which also runs the cases
            # of a test selected by case that no recording measured (auryn_cases.txt)
            plugin = self.root.parent / f"tia-plugin-{name}"
            shutil.rmtree(plugin, ignore_errors=True)
            extra = ["--pytest-plugin", str(plugin)] if _kind(repo) == "pytest" else []
            try:
                self._ingest(s["project"], head, graph)
                sel = json.loads(self.cli("tests-for", "--path", str(repo), *self._conn(), "--base", base,
                                          "--head", head, "--json", *extra, graph=graph))
            finally:
                _git(repo, "checkout", "-q", "main")
            self.cli("graph", "delete", graph, *self._conn(), graph=graph)
            n = int(sel.get("known_tests") or 0) if sel["run_all"] else len(sel["tests"])
            selected += n
            cases = plugin / "auryn_cases.txt"
            measured = set(cases.read_text(encoding="utf-8").splitlines()) if cases.exists() else set()
            self._chosen[name] = (set(sel["tests"]), bool(sel["run_all"]), measured)
            detail[name] = {"selected": n, "run_all": bool(sel["run_all"])}
        return {"tests_selected": selected, "scenarios": detail}

    def missed(self, result: dict) -> dict:
        """After select (outside the measured window): run each scenario's suite, and count the tests
        that fail there and weren't selected."""
        missed = 0
        listed = {p: _pytest_ids(self.root / p) for p in self.projects() if _kind(self.root / p) == "pytest"}
        for s in self.scenarios():
            repo, name = self.root / s["project"], s["name"]
            chosen, run_all, measured = self._chosen[name]
            _git(repo, "checkout", "-q", f"s/{name}")
            try:
                failing = _failing(repo, listed=listed.get(s["project"], ()))
            finally:
                _git(repo, "checkout", "-q", "main")
            lost = [] if run_all else [t for t in failing if not _keeps(chosen, measured, t)]
            missed += len(lost)
            result["scenarios"][name].update(failing=len(failing), missed=lost)
            if s["project"] in listed:  # pytest's: counted by the cases the plugin runs
                ids = listed[s["project"]]
                n = len(ids) if run_all else len(_kept(chosen, measured, ids))
                result["tests_selected"] += n - result["scenarios"][name]["selected"]
                result["scenarios"][name]["selected"] = n
        result["tests_missed"] = missed
        return result


def _bare(tid: str) -> str:
    """A pytest id without its parameter case (as the selection plugin splits it)."""
    if not tid.endswith("]") or "::" not in tid:
        return tid
    i = tid.find("[", tid.find("::") + 2)
    return tid[:i] if i > 0 else tid


def _keeps(chosen: set[str], measured: set[str], tid: str) -> bool:
    """Whether a selection runs test `tid` (see _kept)."""
    return bool(_kept(chosen, measured, [tid]))


def _kept(chosen: set[str], measured: set[str], tids: Iterable[str]) -> list[str]:
    """Those of the tests `tids` a selection runs, as the selection plugin decides (auryn_select.py): listed
    as it is, or its test, class, file or folder listed without a case; or a case of a test some
    cases of which are listed that the recording never measured (`measured`: auryn_cases.txt)."""
    whole = {t for t in chosen if _bare(t) == t}
    some = {_bare(t) for t in chosen - whole} & {_bare(m) for m in measured}

    def kept(tid: str) -> bool:
        bare = _bare(tid)
        parts = bare.split("::")
        folders = parts[0].split("/")
        return (tid in chosen or any("::".join(parts[:n]) in whole for n in range(len(parts), 0, -1))
                or any("/".join(folders[:n]) in whole for n in range(1, len(folders)))
                or bare != tid and bare in some and tid not in measured)
    return [t for t in tids if kept(t)]


def _pytest_ids(repo: pathlib.Path) -> list[str]:
    """The tests pytest collects in the project, at its checked-out commit: what a count of cases
    is out of."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTEST_ADDOPTS", None)
    res = subprocess.run([shutil.which("python") or sys.executable, "-m", "pytest", "--collect-only", "-q",
                          "-p", "no:cacheprovider"], cwd=repo, env=env, capture_output=True, text=True, check=False)
    if res.returncode not in (0, 5):
        raise RuntimeError(f"pytest --collect-only exited {res.returncode}:\n{res.stdout[-2000:]}")
    return [line.strip() for line in res.stdout.splitlines() if "::" in line]


def _pytest_failures(out: str, listed: Iterable[str] = ()) -> list[str]:
    """The ids in pytest's `FAILED id - message` lines: the longest of the project's own (`listed`) the line
    starts with, since a case's id may hold spaces, brackets and ` - ` itself (`t[a[0] - b]`)."""
    listed, failed = set(listed), set()
    for line in re.findall(r"^(?:FAILED|ERROR) (\S+?::.*?)\s*$", out, re.MULTILINE):
        parts = line.split(" - ")
        known = (" - ".join(parts[:n]) for n in range(len(parts), 0, -1))
        found = re.match(r"\S+?::[^\[\s]+(?:\[.*?\])?(?= - |$)", line)
        failed.add(next((i for i in known if i in listed), found[0] if found else parts[0]))
    return sorted(failed)


def _suite(cmd: list[str], repo: pathlib.Path, env: dict, limit: float | None) -> subprocess.CompletedProcess:
    """A whole test run; past `limit` seconds it is stopped with every process it started, a RuntimeError."""
    with subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          start_new_session=True) as p:
        try:
            out, err = p.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            raise RuntimeError(f"the tests hang: stopped after {limit:.0f} s") from None
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def _failing(repo: pathlib.Path, limit: float | None = None, pytest_args: tuple[str, ...] = (),
             listed: Iterable[str] = ()) -> list[str]:
    """The tests that fail at the checked-out commit, as Auryn names them (`path::test` for pytest,
    `dir::TestName` for Go, `path/FooTest.java::FooTest::method` for JUnit)."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", GOTOOLCHAIN="local", GOFLAGS="-count=1")
    env.pop("PYTEST_ADDOPTS", None)
    if _kind(repo) == "maven":
        return _failing_junit(repo, env, limit)
    if _kind(repo) == "go":
        res = _suite(["go", "test", "-json", "./..."], repo, env, limit)  # failing tests are the point
        module = re.search(r"^module\s+(\S+)", (repo / "go.mod").read_text(), re.MULTILINE).group(1)
        failed, ended, broken = set(), set(), set()   # broken: packages that failed, with or without saying by which test
        for line in res.stdout.splitlines():
            if not line.startswith("{"):
                continue
            ev = json.loads(line)
            pkg = ev.get("Package", module)
            rel = "." if pkg == module else pkg[len(module) + 1:]
            if ev.get("Action") == "fail":
                broken.add(rel)
            if ev.get("Action") in ("pass", "skip", "fail") and ev.get("Test") and "/" not in ev["Test"]:
                ended.add(f"{rel}::{ev['Test']}")
                if ev["Action"] == "fail":
                    failed.add(f"{rel}::{ev['Test']}")
        failed.update(_go_cut_off(repo, env, limit, broken, ended))
        if res.returncode != 0 and not failed:
            raise RuntimeError(f"go test failed without a failing test (a build error?):\n{res.stderr[-2000:]}")
        return sorted(failed)
    res = _suite([shutil.which("python") or sys.executable, "-m", "pytest", "-q", "-rfE",
                  "-p", "no:cacheprovider", "--no-header", *pytest_args], repo, env, limit)
    # Failures and errors both: a test that errors in fixture setup or teardown fails too. A collection
    # error names a file, not a test, and pytest exits 2 for it -- that raises below.
    failed = _pytest_failures(res.stdout, listed)
    if res.returncode not in (0, 1) or (res.returncode == 1 and not failed):
        raise RuntimeError(f"pytest exited {res.returncode} without a failing test:\n{res.stdout[-2000:]}")
    return failed


def _go_cut_off(repo: pathlib.Path, env: dict, limit: float | None, packages: Iterable[str], ended: set[str]) -> list[str]:
    """The failing tests a whole run never got to: a panic ends its package's test binary, and the tests
    after it say nothing (nor does the one a goroutine of which panicked). Each such test of `packages` is run alone."""
    def go(*args: str) -> subprocess.CompletedProcess:
        return _suite(["go", "test", *args], repo, env, limit)
    left = [t for p in sorted(packages) for name in go("-list", "^(Test|Example|Fuzz)", f"./{p}").stdout.split()
            if re.match("Test|Example|Fuzz", name) and (t := f"{p}::{name}") not in ended]
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        codes = pool.map(lambda t: go("-run", f"^{t.split('::')[1]}$", f"./{t.split('::')[0]}").returncode, left)
        return [t for t, code in zip(left, codes, strict=True) if code]


def _failing_junit(repo: pathlib.Path, env: dict, limit: float | None = None) -> list[str]:
    """`mvn test` with failures allowed, read from surefire's XML reports. A class `org.ex.A$B` is
    `src/test/java/org/ex/A.java::A::B`; a parameterized test's `name(String)[2]` is its method."""
    reports = repo / "target" / "surefire-reports"
    shutil.rmtree(reports, ignore_errors=True)
    res = _suite([shutil.which("mvn") or "mvn", "-B", "-q", "test", "-Dmaven.test.failure.ignore=true"],
                 repo, env, limit)
    # failures are allowed: a nonzero exit is a build that broke, and no report is no run at all
    # (0 failing would read as 0 missed)
    if res.returncode != 0 or not any(reports.glob("TEST-*.xml")):
        raise RuntimeError(f"mvn test exited {res.returncode} (reports: {any(reports.glob('TEST-*.xml'))}):\n"
                           f"{(res.stdout + res.stderr)[-2000:]}")
    return _junit_failures(reports, repo)


def _junit_failures(reports: pathlib.Path, repo: pathlib.Path) -> list[str]:
    """The failed or errored tests in surefire's TEST-*.xml reports, as Auryn names them. A build may
    have more test folders than src/test/java (jsoup's src/test/java11): the class's file says which."""
    failed = set()
    for xml in reports.glob("TEST-*.xml"):
        for case in ET.parse(xml).getroot().iter("testcase"):
            if case.find("failure") is None and case.find("error") is None:
                continue
            outer, *inner = case.get("classname", "").split("$")
            file = outer.replace(".", "/") + ".java"
            held = sorted(p for p in repo.glob("src/test/*/") if (p / file).is_file())
            path = f"{held[0].relative_to(repo).as_posix() if held else 'src/test/java'}/{file}"
            method = re.split(r"[(\[]", case.get("name", ""), maxsplit=1)[0]
            failed.add("::".join([path, outer.rsplit(".", 1)[-1], *inner, method]))
    return sorted(failed)
