"""Test selection by parameter case (#1229): a pytest test parametrized over many models is
selected by the cases that ran the changed code, not whole. Real pytest runs in a temp project:
recorded with `coverage collect`'s pytest runner, selected with `tests-for --json --pytest-plugin`,
and run with the selection plugin, as the GitHub Action does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import auryn_select, ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

pytest.importorskip("pytest_cov")

MODEL = '''\
from pkg.layers import act


def forward(x):
    return act(x) + {n}
'''

FILES = {
    "pytest.ini": "[pytest]\n",
    "pkg/__init__.py": "",
    "pkg/layers.py": "def act(x):\n    return max(x, 0)\n",
    "pkg/setup.py": "def make_device():\n    return 'cpu'\n",
    "pkg/models/__init__.py": "",
    **{f"pkg/models/m_{m}.py": MODEL.format(n=i + 1) for i, m in enumerate("abc")},
    "pkg/registry.py": '''\
from pkg.models import m_a, m_b, m_c

REGISTRY = {"a": m_a.forward, "b": m_b.forward, "c": m_c.forward}


def run(name, x):
    return REGISTRY.get(name, m_a.forward)(x)
''',
    "tests/__init__.py": "",
    "tests/conftest.py": '''\
import pytest

from pkg.registry import REGISTRY


def pytest_generate_tests(metafunc):
    if "gen_name" in metafunc.fixturenames:
        metafunc.parametrize("gen_name", ["a", "b", "c"])


@pytest.fixture
def model(request):
    return REGISTRY[request.param]
''',
    "tests/test_models.py": '''\
import os

import pytest

from pkg.registry import run

MODELS = ["a", "b", pytest.param("c", marks=pytest.mark.skipif(os.environ.get("SKIP_C") == "1", reason="c"))]


@pytest.fixture(scope="module")
def device():
    from pkg.setup import make_device
    return make_device()


@pytest.mark.parametrize("name", MODELS)
def test_forward(name, device):
    assert run(name, 3) > 3


def test_generated(gen_name):
    assert run(gen_name, 1) > 1


@pytest.mark.parametrize("model", ["a", "b", "c"], indirect=True)
def test_indirect(model):
    assert model(2) > 2


def test_plain():
    assert run("a", 0) == 1
''',
}
T = "tests/test_models.py::"


def _project(tmp_path):
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo = git.Repo.init(str(root), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "T"); cw.set_value("user", "email", "t@example.com")
    return root, repo


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _record(graph, root, monkeypatch, skip_c=False):
    """`auryn coverage collect`'s pytest run of the whole suite, ingested as it does."""
    monkeypatch.setenv("SKIP_C", "1" if skip_c else "0")
    runner = test_collect.Runner(name="pytest", kind="pytest", root="", command=sys.executable, jobs=1)
    out = test_collect.Collected()
    test_collect._pytest(str(root), runner, out, False, lambda m: None)
    assert not out.errors and not out.failed, (out.errors, out.failed)
    test_impact.mark_tests(graph, out.listed, str(root))
    test_impact.ingest_coverage(graph, out.coverage, everywhere=out.everywhere, complete=True, failed=out.failed,
                                unmeasured=out.unmeasured, measured=out.measured, unrecorded=out.unrecorded,
                                durations=out.durations, skipped_cases=out.skipped_cases)
    monkeypatch.setenv("SKIP_C", "0")
    return out


def _setup(graph, tmp_path, monkeypatch, skip_c=False):
    root, repo = _project(tmp_path)
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _record(graph, root, monkeypatch, skip_c)
    test_impact.set_coverage_commit(graph, base)
    return root, repo, base


def _tests_for(monkeypatch, graph, root, base, *extra):
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", "HEAD", "--json",
                                       *extra])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    out = res.stdout
    return json.loads(out[out.index("{"):])  # (an older click mixes stderr's notes in)


def _select(monkeypatch, graph, root, base, tmp_path):
    """tests-for with the plugin, then the job's pytest with it: (the selection, the tests that ran)."""
    plugin = tmp_path / "select"
    sel = _tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(plugin))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AURYN_", "COV_"))}
    res = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "auryn_select", "-v"],
                         cwd=root, env={**env, "PYTHONPATH": str(plugin), "SKIP_C": "0"}, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    ran = sorted(line.split(" PASSED")[0] for line in res.stdout.splitlines() if " PASSED" in line)
    return sel, ran


def _edit(root, repo, rel, old, new):
    p = root / rel
    assert old in p.read_text(), (rel, old)
    p.write_text(p.read_text().replace(old, new))
    return _commit(repo, f"{rel}: {old} -> {new}")


ALL_CASES = sorted([T + f"test_forward[{m}]" for m in "abc"] + [T + f"test_generated[{m}]" for m in "abc"]
                   + [T + f"test_indirect[{m}]" for m in "abc"] + [T + "test_plain"])


def test_one_model_selects_its_cases_and_shared_code_every_case(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    # each test keeps its measured cases; an edge into one model's code says which case ran it
    cases = dict(graph.query("MATCH (t) WHERE t._cases IS NOT NULL RETURN t.name, t._cases").result_set)
    assert cases == {"test_forward": ["a", "b", "c"], "test_generated": ["a", "b", "c"], "test_indirect": ["a", "b", "c"]}
    only = sorted(graph.query("MATCH (t)-[c:COVERS]->(f) WHERE c._only IS NOT NULL "
                              "RETURN t.name, f.file_path, c._only").result_set)
    assert ["test_forward", "pkg/models/m_b.py", "1"] in only
    assert not [r for r in only if r[1] in ("pkg/layers.py", "pkg/registry.py", "pkg/setup.py")], only

    # one model's code: exactly its cases, and the plugin runs exactly those
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    want = [T + "test_forward[b]", T + "test_generated[b]", T + "test_indirect[b]"]
    assert sorted(sel["tests"]) == want and ran == want, (sel, ran)
    # the run-all threshold's counts are of cases: 3 of 10, not 3 of 4 tests
    assert (sel["selected_tests"], sel["known_tests"]) == (3, 10)
    assert (tmp_path / "select" / auryn_select.CASES_FILE).read_text().splitlines() == sorted(
        f"{T}{t}[{m}]" for t in ("test_forward", "test_generated", "test_indirect") for m in "abc")
    # without the plugin or the runner's list, nothing would run the cases no recording measured: whole
    plain = _tests_for(monkeypatch, graph, root, base)
    assert sorted(plain["tests"]) == [T + "test_forward", T + "test_generated", T + "test_indirect"]
    assert (plain["selected_tests"], plain["known_tests"]) == (3, 4)
    # with the runner's list: the cases by id
    listing = tmp_path / "list.txt"
    listing.write_text("\n".join(ALL_CASES) + "\n")
    assert sorted(_tests_for(monkeypatch, graph, root, base, "--test-list", str(listing), "--test-list-format", "ids")
                  ["tests"]) == want

    # shared code every case runs: every case, by the tests' own ids
    repo.git.reset("--hard", base)
    _edit(root, repo, "pkg/layers.py", "max(x, 0)", "max(x, 0) + 0")
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert sorted(sel["tests"]) == [T + "test_forward", T + "test_generated", T + "test_indirect", T + "test_plain"]
    assert ran == ALL_CASES


def test_a_module_fixture_every_case_uses_selects_every_case(graph, tmp_path, monkeypatch):
    """A module-scoped fixture sets up once, under the first case's context: its code is credited to
    every case that used it (#1210), so a change to it runs them all."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "pkg/setup.py", "return 'cpu'", "return 'cpu' + ''")
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert sorted(sel["tests"]) == [T + "test_forward"], sel
    assert ran == [T + f"test_forward[{m}]" for m in "abc"]
    assert (sel["selected_tests"], sel["known_tests"]) == (3, 10)  # counted on cases


@pytest.mark.parametrize("old, new", [
    ("    assert run(name, 3) > 3\n", "    assert run(name, 3) >= 3\n"),                # the test's body
    ('MODELS = ["a", "b", ', 'MODELS = ["b", "a", '),                                 # its parameter list
])
def test_an_edit_to_the_test_or_its_parameters_selects_every_case(graph, tmp_path, monkeypatch, old, new):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "tests/test_models.py", old, new)
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert T + "test_forward" in sel["tests"] and not [t for t in sel["tests"] if "test_forward[" in t], sel
    assert {T + f"test_forward[{m}]" for m in "abc"} <= set(ran)
    assert "test_forward" not in (tmp_path / "select" / auryn_select.CASES_FILE).read_text()


def test_a_new_case_added_in_the_change_runs(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "tests/test_models.py", 'MODELS = ["a", ', 'MODELS = ["d", "a", ')
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert not sel["run_all"] and T + "test_forward[d]" in ran, (sel, ran)
    assert sel["selected_tests"] >= 3 and "test_forward" not in (tmp_path / "select" / auryn_select.CASES_FILE).read_text()


def test_a_case_skipped_when_recorded_runs_with_the_cases_selected(graph, tmp_path, monkeypatch):
    """`test_forward[c]` was skipped by the recording: nothing tells what it runs, so whenever its
    test is selected by case, it runs too -- kept by the plugin (it isn't in auryn_cases.txt), or
    named from the runner's list."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch, skip_c=True)
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t._cases").result_set == [[["a", "b"]]]
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert T + "test_forward[b]" in sel["tests"] and T + "test_forward[c]" not in sel["tests"]
    assert T + "test_forward[c]" in ran and T + "test_forward[a]" not in ran, ran
    listing = tmp_path / "list.txt"
    listing.write_text("\n".join(ALL_CASES) + "\n")
    listed = _tests_for(monkeypatch, graph, root, base, "--test-list", str(listing), "--test-list-format", "ids")
    assert {T + "test_forward[b]", T + "test_forward[c]"} <= set(listed["tests"]), listed
    assert T + "test_forward[a]" not in listed["tests"]


def test_a_failed_case_runs_again_alone(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "test_forward[b]": {"pkg/models/m_b.py": {5}}}, failed=[T + "test_forward[b]"])
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t.last_failed, t._failed_cases, t._cases"
                       ).result_set == [[True, ["b"], ["a", "b", "c"]]]
    _edit(root, repo, "pkg/models/m_a.py", "act(x) + 1", "act(x) + 10")
    sel = _tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select"))
    assert sorted(t for t in sel["tests"] if "test_forward" in t) == [T + "test_forward[a]", T + "test_forward[b]"], sel
    assert sel["tests"][T + "test_forward[b]"] == ["failed last run"]


def test_a_partial_rerun_keeps_what_each_case_ran(graph, tmp_path, monkeypatch):
    """`coverage collect --tests` of some cases: the edges of the cases it didn't run stay theirs."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)

    def edges():
        return sorted(graph.query("MATCH (t {name: 'test_forward'})-[c:COVERS]->(f) RETURN f.file_path, f.name, c._only"
                                  ).result_set)
    before = edges()
    test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}, "pkg/layers.py": {2}}})
    assert edges() == before
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t._cases").result_set == [[["a", "b", "c"]]]


def test_a_suite_without_parameters_carries_no_case_properties(graph, tmp_path, monkeypatch):
    root = tmp_path / "plain"
    files = {"pytest.ini": "[pytest]\n", "pkg/__init__.py": "", "pkg/lib.py": "def f(x):\n    return x + 1\n",
             "tests/__init__.py": "", "tests/test_lib.py": "from pkg.lib import f\n\n\ndef test_f():\n    assert f(1) == 2\n"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="plain", deep="off", embed="off")
    _record(graph, root, monkeypatch)
    assert graph.query("MATCH (t)-[:COVERS]->() RETURN count(t)").result_set[0][0] > 0
    assert graph.query("MATCH (n) WHERE n._cases IS NOT NULL OR n._failed_cases IS NOT NULL RETURN count(n)"
                       ).result_set == [[0]]
    assert graph.query("MATCH ()-[c:COVERS]->() WHERE c._only IS NOT NULL RETURN count(c)").result_set == [[0]]


def test_the_case_annotations_survive_a_resync(graph, tmp_path, monkeypatch):
    """Incremental == full: a resync that rebuilds the test module and a model's module puts the
    tests' cases and each edge's `_only` back as they were."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)

    def state():
        return (sorted(graph.query("MATCH (t) WHERE t.is_test = true RETURN t.name, t._cases").result_set),
                sorted(graph.query("MATCH (t)-[c:COVERS]->(f) RETURN t.name, f.name, f.file_path, c._only").result_set))
    before = state()
    assert [e for e in before[1] if e[3] is not None] and [t for t in before[0] if t[1]]
    (root / "pkg" / "models" / "m_b.py").write_text("import os\n\n" + MODEL.format(n=2))
    (root / "tests" / "test_models.py").write_text("\n" + FILES["tests/test_models.py"])
    _commit(repo, "move")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    assert state() == before
    # commit to commit (a snapshot of the changed files' coverage only), a test's file and a model's
    cache = tmp_path / "cache"
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    assert state() == before
    (root / "pkg" / "models" / "m_c.py").write_text("\n\n" + MODEL.format(n=3))
    (root / "tests" / "test_models.py").write_text("\n\n" + FILES["tests/test_models.py"])
    _commit(repo, "move again")
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    assert state() == before


def test_the_order_check_compares_cases(graph, tmp_path, monkeypatch):
    """Code run once for every case, credited to whichever case ran first (a cache filled lazily):
    two runs in different orders credit it to different cases of the same test. It is setup they
    share, so a change to it runs every test of the file -- not the one case a run credited."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    first = {T + "test_forward[a]": {"pkg/layers.py": {2}}, T + "test_forward[b]": {"pkg/models/m_b.py": {5}}}
    second = {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}, T + "test_forward[b]": {"pkg/layers.py": {2}}}
    flagged = test_impact.mark_order_dependent(graph, first, second)
    assert [f.rsplit(".", 1)[-1] for f in flagged["scope"]] == ["act(x)"], flagged
    _edit(root, repo, "pkg/layers.py", "max(x, 0)", "max(x, 0) + 0")
    sel = _tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select"))
    assert {T + "test_forward", T + "test_generated", T + "test_indirect", T + "test_plain"} <= set(sel["tests"]), sel


@pytest.mark.parametrize("idx, n, form", [
    ({0, 1, 2, 3, 300}, 400, "0-3,300"),        # a range list
    (set(range(40)) - {5, 30, 31}, 40, "!5,30-31"),  # all but a few
    ({1, 3, 5, 7, 9, 11, 13, 15}, 16, "xaaaa"),  # scattered: a bitmap
    (set(), 3, ""),
])
def test_the_case_encoding_round_trips(idx, n, form):
    assert test_impact._encode_cases(idx, n) == form
    assert test_impact._decode_cases(form, n) == idx
    assert test_impact._encode_cases(range(n), n) is None and test_impact._decode_cases(None, n) == set(range(n))


def test_the_case_encoding_round_trips_any_set():
    import random

    rnd = random.Random(1229)
    for n in (1, 2, 9, 10, 11, 64, 1200):
        for _ in range(200):
            idx = set(rnd.sample(range(n), rnd.randint(0, n)))
            text = test_impact._encode_cases(idx, n)
            assert test_impact._decode_cases(text, n) == idx, (n, idx, text)
            assert text is None or len(text) <= n // 4 + 2


def test_a_failed_case_stays_failed_until_a_run_of_it_passes(graph, tmp_path, monkeypatch):
    _setup(graph, tmp_path, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "test_forward[b]": {"pkg/models/m_b.py": {5}}}, failed=[T + "test_forward[b]"])
    marks = "MATCH (t {name: 'test_forward'}) RETURN t.last_failed, t._failed_cases"
    test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}})  # [b] not rerun
    assert graph.query(marks).result_set == [[True, ["b"]]]
    test_impact.ingest_coverage(graph, {T + "test_forward[c]": {"pkg/models/m_c.py": {5}}}, failed=[T + "test_forward[c]"])
    assert graph.query(marks).result_set == [[True, ["b", "c"]]]
    test_impact.ingest_coverage(graph, {T + f"test_forward[{m}]": {"pkg/models/m_a.py": {5}} for m in "bc"})
    assert graph.query(marks).result_set == [[False, None]]


def test_a_list_of_another_runners_tests_selects_python_tests_whole(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    listing = tmp_path / "go.txt"
    listing.write_text("pkg::TestX\n")
    sel = _tests_for(monkeypatch, graph, root, base, "--test-list", str(listing), "--test-list-format", "ids")
    assert T + "test_forward" in sel["tests"] and not [t for t in sel["tests"] if "[" in t], sel


def test_selected_tests_counts_what_runs_once():
    units = {"t/a.py::test_p": ["t/a.py::test_p[1]", "t/a.py::test_p[2]", "t/a.py::test_p[3]"],
             "t/a.py::test_q": ["t/a.py::test_q"], "t/b.py::test_r": ["t/b.py::test_r"]}
    assert len(cli._selected_units(["t/a.py", "t/a.py::test_p"], units)) == 4          # a file, and a test in it
    assert len(cli._selected_units(["t/a.py::test_p[2]", "t/b.py::test_r"], units)) == 2
    assert len(cli._selected_units(["t/c.py::test_new", "t"], units)) == 6
    # cases of a test the graph counts whole are that one test
    assert cli._selected_units(["t/a.py::test_q[x]", "t/a.py::test_q[y]"], units) == {"t/a.py::test_q"}
    assert cli._selected_units(["t/a.py::test_p[9]"], units) == {"t/a.py::test_p[9]"}  # a case not measured


def test_a_failed_case_skipped_by_a_full_recording_stays_failed(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "test_forward[b]": {"pkg/models/m_b.py": {5}}}, failed=[T + "test_forward[b]"])
    test_impact.ingest_coverage(graph, {T + f"test_forward[{m}]": {"pkg/models/m_a.py": {5}} for m in "ac"},
                                complete=True)
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t.last_failed, t._failed_cases").result_set == [[True, ["b"]]]
    # it runs again by its id, not its test whole (not in `_cases` now; one removed names nothing)
    _edit(root, repo, "pkg/layers.py", "max(x, 0)", "max(x, 0) + 0")
    sel = _tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select"))
    assert sel["tests"][T + "test_forward[b]"] == ["failed last run"]


LATE = """\
SIZES = {"a": 1, "b": 2, "c": 9}
LIMIT = 5


def too_big(name):
    return SIZES[name] > LIMIT


def check(name):
    return name
"""


def _late_setup(graph, tmp_path, monkeypatch):
    """`test_forward[c]` runs its model, then skips (its size is over a limit); the code after the
    skip (`check`) only `[a]` and `[b]` reach."""
    root, repo = _project(tmp_path)
    (root / "pkg" / "limits.py").write_text(LATE)
    test = root / "tests" / "test_models.py"
    test.write_text(test.read_text().replace(
        "    assert run(name, 3) > 3\n",
        "    assert run(name, 3) > 3\n    from pkg.limits import check, too_big\n    if too_big(name):\n"
        "        pytest.skip('too big')\n    assert check(name)\n"))
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    out = _record(graph, root, monkeypatch)
    assert out.skipped_cases == [T + "test_forward[c]"]
    test_impact.set_coverage_commit(graph, base)
    return root, repo, base


def _forward(sel):
    return {t: why for t, why in sel["tests"].items() if t.startswith(T + "test_forward")}


def test_a_case_skipped_after_running_code_keeps_its_cases(graph, tmp_path, monkeypatch):
    """The skipped case is credited with what it ran, like any case, and runs on every selection
    (its skip may hang on the environment: what it tests never ran); the test's other cases keep
    their own selection (#1238)."""
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t._cases, t._skipped_cases, t.last_skipped"
                       ).result_set == [[["a", "b", "c"], ["c"], False]]
    only = dict(graph.query("MATCH ({name: 'test_forward'})-[c:COVERS]->(f) WHERE c._only IS NOT NULL "
                            "RETURN f.file_path + ':' + f.name, c._only").result_set)
    assert test_impact._decode_cases(only["pkg/models/m_c.py:forward"], 3) == {2}, only
    assert test_impact._decode_cases(only["pkg/limits.py:check"], 3) == {0, 1}, only
    late = [T + "test_forward[c]"]
    # another case's model: that case, and the skipped one -- not the third
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert _forward(sel) == {T + "test_forward[b]": sel["tests"][T + "test_forward[b]"],
                             late[0]: ["skipped when recorded"]}, sel
    assert T + "test_forward[b]" in ran and T + "test_forward[a]" not in ran, ran
    # the skipped case's own model (on the path it ran): it
    repo.git.reset("--hard", base)
    _edit(root, repo, "pkg/models/m_c.py", "act(x) + 3", "act(x) + 30")
    assert list(_forward(_tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select")))) == late
    # code past its skip, which it never reached: the cases that ran it, and the skipped one still
    repo.git.reset("--hard", base)
    _edit(root, repo, "pkg/limits.py", "    return name\n", "    return name or 'x'\n")
    assert sorted(_forward(_tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select")))
                  ) == [T + "test_forward[a]", T + "test_forward[b]", T + "test_forward[c]"]
    # a change none of the test's cases ran: the skipped case alone
    repo.git.reset("--hard", base)
    _edit(root, repo, "tests/test_models.py", 'assert run("a", 0) == 1', 'assert run("a", 0) == 1 + 0')
    sel = _tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select"))
    assert T + "test_plain" in sel["tests"] and _forward(sel) == {late[0]: ["skipped when recorded"]}, sel


def test_a_case_skipped_after_running_code_keeps_its_test_whole(graph, tmp_path, monkeypatch):
    """Without the selection plugin or the runner's list, nothing could run the skipped case alone:
    its test is selected whole, on every change, for it."""
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "tests/test_models.py", 'assert run("a", 0) == 1', 'assert run("a", 0) == 1 + 0')
    assert _tests_for(monkeypatch, graph, root, base)["tests"][T + "test_forward"] == ["skipped when recorded"]


def test_the_skip_condition_changing_selects_the_skipped_case(graph, tmp_path, monkeypatch):
    """The limit the skip check reads, raised: the case would now run past its skip."""
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "pkg/limits.py", "    return SIZES[name] > LIMIT\n", "    return SIZES[name] > LIMIT * 2\n")
    sel, ran = _select(monkeypatch, graph, root, base, tmp_path)
    assert T + "test_forward[c]" in ran, (sel, ran)


def test_a_rerecording_that_runs_the_skipped_case_clears_it(graph, tmp_path, monkeypatch):
    """A partial rerun of other cases keeps the mark; a run in which the case ran past its skip
    clears it, and it is then selected by what it ran."""
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    late = "MATCH (t {name: 'test_forward'}) RETURN t._skipped_cases"
    test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}})
    assert graph.query(late).result_set == [[["c"]]]
    _edit(root, repo, "pkg/limits.py", "LIMIT = 5\n", "LIMIT = 50\n")
    _record(graph, root, monkeypatch)
    assert graph.query(late).result_set == [[None]]
    test_impact.set_coverage_commit(graph, repo.head.commit.hexsha)
    head = repo.head.commit.hexsha
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    assert list(_forward(_tests_for(monkeypatch, graph, root, head, "--pytest-plugin", str(tmp_path / "select")))
                ) == [T + "test_forward[b]"]


def test_a_skipped_case_still_skipping_keeps_its_mark(graph, tmp_path, monkeypatch):
    """No run saw it run past its skip: a full rerecording that skips it at setup, a rerun of it
    alone, a report imported without cases, and the test listed under another id keep it selected."""
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    marks = "MATCH (t {name: 'test_forward'}) RETURN t._cases, t._skipped_cases, t.last_skipped"
    _record(graph, root, monkeypatch, skip_c=True)  # skipped at setup now: no longer measured, still marked
    assert graph.query(marks).result_set == [[["a", "b"], ["c"], False]]
    _edit(root, repo, "tests/test_models.py", 'assert run("a", 0) == 1', 'assert run("a", 0) == 1 + 0')
    sel = _tests_for(monkeypatch, graph, root, base, "--pytest-plugin", str(tmp_path / "select"))
    assert _forward(sel) == {T + "test_forward[c]": ["skipped when recorded"]}, sel
    # a rerun of another case keeps it
    test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}})
    assert graph.query(marks).result_set == [[["a", "b"], ["c"], False]]
    # a rerun of the skipped case alone (every case it ran skipped): marked by case, not whole
    test_impact.ingest_coverage(graph, {T + "test_forward[c]": {"pkg/models/m_c.py": {5}}},
                                unmeasured=[T + "test_forward"], skipped_cases=[T + "test_forward[c]"])
    assert graph.query(marks).result_set == [[["a", "b", "c"], ["c"], False]]
    # a report without cases: the test whole, its case still listed -- and so again
    for _ in range(2):
        test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}}, keep_cases=False)
        assert graph.query(marks).result_set == [[None, ["c"], True]]


def test_a_test_listed_under_another_id_keeps_its_skipped_case_whole(graph, tmp_path, monkeypatch):
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    out = _record(graph, root, monkeypatch)
    graph.query("MATCH (t {name: 'test_forward'}) SET t.test_ids = ['tests/test_models.py::Old::test_forward']")
    test_impact.mark_tests(graph, out.listed, str(root))
    marks = "MATCH (t {name: 'test_forward'}) RETURN t._cases, t._skipped_cases, t.last_skipped"
    assert graph.query(marks).result_set == [[None, ["c"], True]]
    # a partial recording of a sibling case measures that case again; the skipped one stays marked
    test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}})
    assert graph.query(marks).result_set == [[["a"], ["c"], False]]


def test_a_skipped_case_of_a_test_disabled_outright_loses_its_mark(graph, tmp_path, monkeypatch):
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)
    test = root / "tests" / "test_models.py"
    test.write_text(test.read_text().replace('@pytest.mark.parametrize("name", MODELS)',
                                             '@pytest.mark.skip("off")\n@pytest.mark.parametrize("name", MODELS)'))
    _commit(repo, "disable")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    test_impact.ingest_coverage(graph, {T + "test_forward[c]": {"pkg/models/m_c.py": {5}}},
                                unmeasured=[T + "test_forward"], skipped_cases=[T + "test_forward[c]"])
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t._skipped_cases, t.last_skipped").result_set == [[None, False]]


def test_a_skipped_case_survives_a_resync(graph, tmp_path, monkeypatch):
    """Incremental == full: the skipped case's mark comes back with the test's cases and edges."""
    root, repo, base = _late_setup(graph, tmp_path, monkeypatch)

    def state():
        return (sorted(graph.query("MATCH (t) WHERE t.is_test = true RETURN t.name, t._cases, t._skipped_cases"
                                   ).result_set),
                sorted(graph.query("MATCH (t)-[c:COVERS]->(f) RETURN t.name, f.name, f.file_path, c._only").result_set))
    before = state()
    assert ["test_forward", ["a", "b", "c"], ["c"]] in before[0]
    test = root / "tests" / "test_models.py"
    test.write_text("\n" + test.read_text())
    (root / "pkg" / "models" / "m_c.py").write_text("import os\n\n" + MODEL.format(n=3))
    _commit(repo, "move")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    assert state() == before
    cache = tmp_path / "cache"
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    test.write_text("\n" + test.read_text())
    (root / "pkg" / "limits.py").write_text("\n" + LATE)
    _commit(repo, "move again")
    ingest.ingest_repository(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off", cache_root=cache)
    assert state() == before


def test_a_failed_case_stays_failed_when_another_case_skips_after_running_code(graph, tmp_path, monkeypatch):
    """A rerun whose test is kept whole (a case ran code, then skipped) clears no failure of a
    case it did not run, nor of the case it skipped."""
    _setup(graph, tmp_path, monkeypatch)
    marks = "MATCH (t {name: 'test_forward'}) RETURN t.last_failed"
    test_impact.ingest_coverage(graph, {T + "test_forward[b]": {"pkg/models/m_b.py": {5}}}, failed=[T + "test_forward[b]"])
    run = {T + f"test_forward[{m}]": {f"pkg/models/m_{m}.py": {5}} for m in "ac"}
    test_impact.ingest_coverage(graph, run, skipped_cases=[T + "test_forward[c]"])  # [b] not rerun
    assert graph.query(marks).result_set == [[True]]
    test_impact.ingest_coverage(graph, {T + f"test_forward[{m}]": {f"pkg/models/m_{m}.py": {5}} for m in "ab"},
                                skipped_cases=[T + "test_forward[b]"])  # [b] skipped: it passed nothing
    assert graph.query(marks).result_set == [[True]]
    test_impact.ingest_coverage(graph, {T + "test_forward[b]": {"pkg/models/m_b.py": {5}}})
    assert graph.query(marks).result_set == [[False]]


def test_a_case_failing_in_a_run_that_keeps_its_test_whole_stays_failed(graph, tmp_path, monkeypatch):
    _setup(graph, tmp_path, monkeypatch)
    run = {T + f"test_forward[{m}]": {f"pkg/models/m_{m}.py": {5}} for m in "abc"}
    test_impact.ingest_coverage(graph, run, failed=[T + "test_forward[b]"], skipped_cases=[T + "test_forward[c]"])
    marks = "MATCH (t {name: 'test_forward'}) RETURN t.last_failed, t._failed_cases"
    assert graph.query(marks).result_set == [[True, ["b"]]]
    test_impact.ingest_coverage(graph, {T + "test_forward[a]": {"pkg/models/m_a.py": {5}}})  # [b] not rerun
    assert graph.query(marks).result_set == [[True, ["b"]]]


def test_a_report_imported_without_outcomes_keeps_no_cases(graph, tmp_path, monkeypatch):
    """`coverage ingest` reads coverage alone: a case skipped in a fixture would look measured."""
    _setup(graph, tmp_path, monkeypatch)
    run = {T + f"test_forward[{m}]": {f"pkg/models/m_{m}.py": {5}} for m in "abc"}
    test_impact.ingest_coverage(graph, run, complete=True, keep_cases=False)
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t._cases").result_set == [[None]]
    assert graph.query("MATCH ({name: 'test_forward'})-[c:COVERS]->() WHERE c._only IS NOT NULL RETURN count(c)").result_set == [[0]]


def test_a_test_listed_under_another_id_drops_its_cases(graph, tmp_path, monkeypatch):
    """The cases were measured under the runner id: another id (an inherited method listed under
    another class) is selected whole until a recording measures it."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    out = _record(graph, root, monkeypatch)
    graph.query("MATCH (t {name: 'test_forward'}) SET t.test_ids = ['tests/test_models.py::Old::test_forward']")
    test_impact.mark_tests(graph, out.listed, str(root))
    assert graph.query("MATCH (t {name: 'test_forward'}) RETURN t._cases").result_set == [[None]]


def test_a_list_naming_a_test_and_one_of_its_cases_keeps_every_case(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    listing = tmp_path / "ids.txt"
    listing.write_text("\n".join([c for c in ALL_CASES if "test_forward[" not in c]
                                + [T + "test_forward", T + "test_forward[a]"]) + "\n")
    sel = _tests_for(monkeypatch, graph, root, base, "--test-list", str(listing), "--test-list-format", "ids")
    assert T + "test_forward" in sel["tests"] or T + "test_forward[b]" in sel["tests"], sel


def _run_ids(root, ids):
    """The job's `pytest <ids>`, as a runner without the plugin runs a selection: it stops with
    "not found" (exit 4), running nothing, on an id the change deleted."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AURYN_", "COV_"))}
    res = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", *ids], cwd=root,
                         env={**env, "SKIP_C": "0"}, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr


def test_a_test_deleted_or_renamed_in_the_change_is_not_selected(graph, tmp_path, monkeypatch):
    """#1242: an id the change deleted is reported as removed, not passed on -- even one selected
    for another reason (it failed last run); the renamed test is selected as new."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "test_plain": {"pkg/models/m_a.py": {5}}}, failed=[T + "test_plain"])
    _edit(root, repo, "tests/test_models.py", "def test_plain():", "def test_plain_renamed():")
    sel = _tests_for(monkeypatch, graph, root, base)
    assert T + "test_plain" not in sel["tests"] and T + "test_plain" in sel["removed_tests"], sel
    assert sel["tests"].get("tests/test_models.py") == ["new test"], sel  # (its file: the graph knows no new name)
    _run_ids(root, sorted(sel["tests"]))
    # the graph synced to the new side (as the GitHub Action does): the new name, not the old
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    synced = _tests_for(monkeypatch, graph, root, base)
    assert T + "test_plain_renamed" in synced["tests"] and T + "test_plain" not in synced["tests"], synced
    _run_ids(root, sorted(synced["tests"]))
    # deleted outright, and a test class's method too
    repo.git.reset("--hard", base)
    test = root / "tests" / "test_models.py"
    test.write_text(test.read_text() + "\n\nclass TestK:\n    def test_m(self):\n        assert run('a', 0) == 1\n")
    base = _commit(repo, "class")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _record(graph, root, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "TestK::test_m": {"pkg/models/m_a.py": {5}}}, failed=[T + "TestK::test_m"])
    test_impact.set_coverage_commit(graph, base)
    text = test.read_text()
    test.write_text(text[:text.index("def test_plain():")] + text[text.index("class TestK:"):].replace(
        "    def test_m(self):\n        assert run('a', 0) == 1\n", "    def test_n(self):\n        assert run('a', 0) == 1\n"))
    _commit(repo, "delete")
    plain = _tests_for(monkeypatch, graph, root, base)
    assert not {T + "test_plain", T + "TestK::test_m"} & set(plain["tests"]), plain
    assert {T + "test_plain", T + "TestK::test_m"} <= set(plain["removed_tests"])
    _run_ids(root, sorted(plain["tests"]))
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    synced = _tests_for(monkeypatch, graph, root, base)
    assert not {T + "test_plain", T + "TestK::test_m"} & set(synced["tests"]), synced
    _run_ids(root, sorted(synced["tests"]))


def test_a_test_deleted_since_the_recording_is_never_selected_by_any_rule(graph, tmp_path, monkeypatch):
    """#1361: a test deleted after the recording is reported removed -- and no rule may select it
    anyway: not "starts processes whose coverage wasn't recorded", not an `always` pattern. Its
    file binds names in a way the deleted-test reader can't follow (`monkeypatch.setattr`), so only
    the final check stops it. Restored, it runs again."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact._update_project_tests(graph, None, "_unrecorded_children", [T + "test_plain"], [])
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text('[pytest]\nalways = ["tests/test_models.py::test_plain"]\n')
    _commit(repo, "always")
    text = (root / "tests" / "test_models.py").read_text()
    gone = _edit(root, repo, "tests/test_models.py", 'def test_plain():\n    assert run("a", 0) == 1\n',
                 'def test_env(monkeypatch):\n    monkeypatch.setattr("os.sep", "/")\n')
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    for since, extra in ((base, ()), (gone, ("--own-changes",))):  # from the recording; the PR's own
        sel = _tests_for(monkeypatch, graph, root, since, *extra)
        assert T + "test_plain" in sel["removed_tests"] and T + "test_plain" not in sel["tests"], (extra, sel)
        _run_ids(root, sorted(sel["tests"]))
    # restored: it runs (the graph still marks it removed until the next recording)
    (root / "tests" / "test_models.py").write_text(text)
    _commit(repo, "restore")
    assert T + "test_plain" in _tests_for(monkeypatch, graph, root, base)["tests"]


def test_the_removed_test_filter_drops_only_what_the_tree_plainly_lacks(tmp_path):
    """Reported removed, yet maybe there: inherited or imported, bound at run time, a Go package
    folder with a dot in its name, another language's file that's still there. Plainly gone: its file,
    or its class in a file whose only dynamic-looking call is `monkeypatch.setattr`."""
    files = {
        "tests/test_kid.py": "from tests.base import Base\n\n\nclass TestKid(Base):\n    pass\n",
        "tests/test_dyn.py": "for n in 'ab':\n    globals()[f'test_{n}'] = lambda: None\n",
        "tests/test_mp.py": "class TestNew:\n    def test_live(self, monkeypatch):\n"
                            "        monkeypatch.setattr('os.sep', '/')\n",
        "pkg/v1.2/x_test.go": "package v\n",
        "pkg/api.rs/y_test.go": "package api\n",
        "pkg/api.py/z_test.go": "package api\n",
        "root_test.go": "package main\n",
        "tests/test_broken.py": "def test_x(:\n",
        "tests/test_own_mp.py": "import sys\n\nimport pytest\n\nmp = pytest.MonkeyPatch()\n"
                                "mp.setattr(sys.modules[__name__], 'test_live', lambda: None, raising=False)\n",
        "tests/test_built.py": "import builtins\n\n\nclass TestLive:\n    pass\n\n\n"
                               "builtins.setattr(TestLive, 'test_x', lambda self: None)\n",
        "src/test/java/FooTest.java": "class FooTest {}\n",
        # code held as data (a string, a comment) binds nothing: its removed test is gone
        "tests/test_data.py": 'SRC = "def make(n):\\n    return globals()[n]()"\n# setattr(x, "test_old", f)\n\n\n'
                              "def test_new():\n    assert SRC\n",
        # a form feed inside a string is no line break to the tokenizer: the code after it still counts
        # code reaching a name by a string: its strings count ("__dict__", "globals()")
        "tests/test_by_str.py": 'import sys\n\ngetattr(sys.modules[__name__], "__dict__")["test_live"] = lambda: None\n',
        "tests/test_eval.py": 'eval("globals()")["test_live"] = lambda: None\n',
        "tests/test_exec_alias.py": 'run = exec\nrun("def test_live():\\n    pass")\n',
        "tests/test_getattribute.py": 'import sys\n\n'
                                      'sys.modules[__name__].__getattribute__("__dict__")["test_live"] = lambda: None\n',
        "tests/test_builtins.py": '__builtins__["exec"]("globals()[\'test_live\'] = lambda: None")\n',
        "tests/test_attrget.py": 'import operator\nimport sys\n\n'
                                 'operator.attrgetter("__dict__")(sys.modules[__name__])["test_live"] = lambda: None\n',
        "tests/test_ff.py": 'X = "a\f"\nglobals()["test_live"] = lambda: None\nY = "' + "b" * 40 + '"\n',
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    kept = ["tests/test_kid.py::TestKid::test_inherited", "tests/test_dyn.py::test_a", "tests/test_mp.py::TestNew::test_live",
            "pkg/v1.2::TestLive", "pkg/api.rs::TestLive", "pkg/api.py::TestLive", ".::TestLive",
            "tests/test_built.py::TestLive::test_x", "tests/test_own_mp.py::test_live", "tests/test_broken.py::test_y",
            "src/test/java/FooTest.java::FooTest::testGone", "tests/test_ff.py::test_live",
            "tests/test_by_str.py::test_live", "tests/test_eval.py::test_live", "tests/test_attrget.py::test_live",
            "tests/test_exec_alias.py::test_live", "tests/test_getattribute.py::test_live",
            "tests/test_builtins.py::test_live"]
    gone = ["tests/test_mp.py::TestOld::test_live", "tests/test_gone.py::test_x", "src/test/java/BarTest.java::BarTest::t",
            "tests/flow/check.sql", "tests/unit/a.dart", "tests/test_data.py::test_old"]
    sel = test_impact.Selection(tests={r: ["always runs"] for r in kept + gone},
                                removed_tests={r: [] for r in kept + gone})
    test_impact.drop_removed_tests(sel, str(tmp_path))
    assert sorted(sel.tests) == sorted(kept)
    # read from a commit (a reader listing its files), as tests-for --head reads the new side

    def at(path):
        f = tmp_path / path
        return f.read_text() if f.is_file() else None
    at.files = lambda: [p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()]
    sel = test_impact.Selection(tests={r: ["always runs"] for r in kept + gone},
                                removed_tests={r: [] for r in kept + gone})
    test_impact.drop_removed_tests(sel, at)
    assert sorted(sel.tests) == sorted(kept)
    # a reader that can't list its files can't tell a folder from a missing file: a missing path stays
    del at.files
    sel = test_impact.Selection(tests={r: ["always runs"] for r in gone}, removed_tests={r: [] for r in gone})
    test_impact.drop_removed_tests(sel, at)
    assert sorted(sel.tests) == sorted(gone[1:-1])  # (its class gone from a file that's there: still dropped)


def test_a_deleted_parameter_case_is_not_selected(graph, tmp_path, monkeypatch):
    """A case selected by its id (it failed last run) that the runner no longer has (removing a
    case from its parameter list edits what every case runs, which selects the test whole; a
    case list read from data needn't): the runner's list, naming the test by its other cases,
    leaves it out."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "test_generated[c]": {"pkg/models/m_c.py": {5}}},
                                failed=[T + "test_generated[c]"])
    _edit(root, repo, "pkg/models/m_b.py", "act(x) + 2", "act(x) + 20")
    listing = tmp_path / "list.txt"
    listing.write_text("\n".join(c for c in ALL_CASES if c != T + "test_generated[c]") + "\n")
    listed = _tests_for(monkeypatch, graph, root, base, "--test-list", str(listing), "--test-list-format", "ids")
    assert T + "test_generated[b]" in listed["tests"] and T + "test_generated[c]" not in listed["tests"], listed
    assert T + "test_generated[c]" in listed["not_listed"]


def test_the_selection_plugin_runs_a_selection_naming_tests_that_are_gone(tmp_path):
    """The plugin deselects by id: an id no test has (deleted, renamed, a case no longer generated)
    is never handed to pytest, which runs the rest."""
    root, _ = _project(tmp_path)
    plugin = tmp_path / "select"
    cli._write_pytest_plugin(str(plugin), [T + "test_plain", T + "test_gone", T + "test_forward[z]", T + "test_forward[a]"],
                             [T + f"test_forward[{m}]" for m in "abz"])
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AURYN_", "COV_"))}
    res = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "auryn_select", "-v"],
                         cwd=root, env={**env, "PYTHONPATH": str(plugin), "SKIP_C": "0"}, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    ran = sorted(line.split(" PASSED")[0] for line in res.stdout.splitlines() if " PASSED" in line)
    assert ran == [T + "test_forward[a]", T + "test_forward[c]", T + "test_plain"], res.stdout


def test_a_deleted_test_file_selects_none_of_its_tests(graph, tmp_path, monkeypatch):
    root, repo, base = _setup(graph, tmp_path, monkeypatch)
    test_impact.ingest_coverage(graph, {T + "test_plain": {"pkg/models/m_a.py": {5}}}, failed=[T + "test_plain"])
    (root / "tests" / "test_models.py").unlink()
    (root / "pkg" / "models" / "m_a.py").write_text(MODEL.format(n=10))
    _commit(repo, "drop the tests")
    sel = _tests_for(monkeypatch, graph, root, base)
    assert not [t for t in sel["tests"] if t.startswith("tests/test_models.py")], sel  # (it failed last run)
    assert "tests/test_models.py" in sel["removed_tests"], sel
    # synced to the new side too
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    sel = _tests_for(monkeypatch, graph, root, base)
    assert not [t for t in sel["tests"] if t.startswith("tests/test_models.py")], sel


def test_the_deleted_test_reader_keeps_what_it_cannot_rule_out():
    """Only a module, or a class with no base of its own, that plainly lacks the name drops it."""
    import ast

    src = textwrap.dedent('''
        import os
        import unittest
        from helpers import test_imported
        class TestA:
            def test_one(self): pass
            class TestInner:
                def test_deep(self): pass
        class TestB(Base):
            pass
        @decorate
        class TestC:
            pass
        class TestU(unittest.TestCase):
            def test_u(self): pass
        class TestCase(unittest.TestCase):
            def test_shared(self): pass
        class TestChild(TestCase):
            pass
        if os.name:
            class TestP:
                def test_linux(self): pass
            def test_cond(): pass
        else:
            class TestP:
                def test_windows(self): pass
        class TestD:
            pass
        TestD.test_attached = staticmethod(lambda: None)
        class TestE:
            class Inner:
                pass
        class TestF:
            pass
        def install():
            TestF.test_installed = staticmethod(lambda: None)
            TestE.Inner.test_deep = staticmethod(lambda: None)
        from .unittest import TestCase as LocalCase
        class TestL(LocalCase):
            pass
        test_made = make()
        match os.name:
            case test_matched:
                pass
        def test_plain(): pass
    ''')
    scope = test_impact._python_module_scope(ast.parse(src))
    # a class named `object` of the module's own is a base like any other
    rebound = ast.parse("class object:\n    def test_x(self): pass\nclass TestO(object):\n    pass\n")
    assert test_impact._python_test_exists(test_impact._python_module_scope(rebound), ["TestO", "test_x"])
    keep = [["TestA", "test_one"], ["TestA", "TestInner", "test_deep"], ["TestB", "test_inherited"],
            ["TestC", "test_added"], ["TestChild", "test_shared"], ["TestP", "test_linux"], ["TestP", "test_windows"],
            ["TestD", "test_attached"], ["TestF", "test_installed"], ["TestE", "Inner", "test_deep"],
            ["TestL", "test_inherited"], ["test_cond"], ["test_made"], ["test_matched"], ["test_imported"],
            ["test_plain"], ["TestA"], ["TestU", "test_u"]]
    drop = [["TestA", "test_gone"], ["TestA", "TestInner", "test_gone"], ["TestU", "test_gone"], ["test_gone"],
            ["TestGone", "test_x"]]
    sel = test_impact.Selection()
    sel.add([f"t.py::{'::'.join(p)}" for p in keep + drop], "x")
    test_impact.drop_deleted_tests(sel, ["t.py"], {"t.py": src}.get)
    assert sorted(sel.removed_tests) == sorted(f"t.py::{'::'.join(p)}" for p in drop), sel.removed_tests
    assert [p for p in keep if not test_impact._python_test_exists(scope, p)] == []
    assert [p for p in drop if test_impact._python_test_exists(scope, p)] == []
    assert test_impact._python_scope(ast.parse("from helpers import *\n").body, set()) is None
    sel = test_impact.Selection()
    sel.add(["t.py::test_gone", "t.py::mod.func", "u.py::test_x", "t.py::test_plain[1]", "d[x]/t.py::test_gone[1]"], "x")
    texts = {"t.py": "def test_plain(): pass\n\ndef test_new(): pass\n", "u.py": "globals()['test_x'] = 1\n",
             "d[x]/t.py": "def test_other(): pass\n"}
    test_impact.drop_deleted_tests(sel, list(texts), texts.get, known=lambda: ["t.py::test_gone", "t.py::test_plain",
                                                                                "d[x]/t.py::test_other"])
    # (a renamed test, on a graph that doesn't know it yet: its file, which pytest collects whatever it holds)
    assert sorted(sel.tests) == ["t.py", "t.py::mod.func", "t.py::test_plain[1]", "u.py::test_x"], sel.tests
    assert sorted(sel.removed_tests) == ["d[x]/t.py::test_gone[1]", "t.py::test_gone"] and sel.tests["t.py"] == ["new test"]
    # a class renamed, its method kept: a new id, by its class too
    sel = test_impact.Selection()
    sel.add(["v.py::TestOld::test_live"], "x")
    test_impact.drop_deleted_tests(sel, ["v.py"], {"v.py": "class TestNew:\n    def test_live(self): pass\n"}.get,
                                   known=lambda: ["v.py::TestOld::test_live", "w.py::TestNew::test_live"])
    assert sel.tests == {"v.py": ["new test"]}, sel.tests
