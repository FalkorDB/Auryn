"""A file every test's coverage report measured -- an LCOV, Cobertura, Go or istanbul record of it --
with no line of it run in any, is code no test runs, whatever the runner: a change inside its
functions selects nothing and is flagged `uncovered`, not every test above its folder. So is a new
file, or one of declarations only (a Rust `mod.rs`), in a folder of such code that no test runs a
line under. A test that failed is left out of that (it runs on every change anyway); one that was
skipped or wrote no report without failing tells no file untested. A file no report has (not built
with coverage) runs everything, as before. A test naming another file of
the same name (`effects/mod.rs`) does not run for this one. Recorded by `coverage collect` with a
`command` runner whose "run" copies each test's LCOV, as FalkorDB's flow tests are recorded."""

from __future__ import annotations

import json
import shutil
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_collect, test_impact
from auryn.core.graph_client import GraphWriter

FILES = {
    "Cargo.toml": '[package]\nname = "proj"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub mod checks;\npub mod cold;\npub mod effects;\npub mod hot;\n",
    # a Rust test that reads a constant of code no test runs, and runs none of it
    "src/checks.rs": "#[test]\nfn depth_is_two() {\n    assert_eq!(crate::cold::search::DEPTH, 2);\n}\n",
    "src/hot.rs": textwrap.dedent("""\
        use crate::cold::insert::LIMIT;

        pub fn hot(x: usize) -> usize {
            let y = x + 1;
            y.min(LIMIT).min(crate::cold::LEVEL)
        }
        """),
    "src/effects/mod.rs": "pub fn effect() -> u32 {\n    let a = crate::cold::WIDE;\n    a + crate::cold::search::Mode::A as u32 + std::mem::size_of::<crate::cold::search::Slot>() as u32\n}\n",
    "src/cold/mod.rs": "//! Code no test runs yet.\n\npub mod insert;\n\npub mod search;\n\npub use search::DEPTH as LEVEL;\n\n"
                       "pub const WIDE: usize = search::DEPTH * 2;\n",
    "src/cold/insert.rs": textwrap.dedent("""\
        pub const LIMIT: usize = 3;

        pub fn insert(v: &mut Vec<u32>, x: u32) {
            let at = v.len();
            v.insert(at, x);
        }

        #[macro_export]
        macro_rules! spare {
            () => { 1 };
        }
        """),
    "src/cold/search.rs": ("pub const DEPTH: usize = 2;\n\n"
                           "pub fn search(v: &[u32], x: u32) -> bool {\n    let found = v.contains(&x);\n    found\n}\n\n"
                           "pub enum Mode {\n    A = 1,\n}\n\npub struct Slot {\n    pub at: u32,\n}\n"),
    "src/cold/native.rs": "pub fn native() -> u32 {\n    let n = 7;\n    n\n}\n",  # no report has it
    "tests/flow/test_a.py": "def test_a():\n    TABLE = \"src/cold/table.rs\"  # checked when it is there\n    MACRO = \"spare!()\"\n",
    # names another file called mod.rs: not one of src/cold/
    "tests/flow/test_b.py": "# see src/effects/mod.rs\ndef test_b():\n    assert DEPTH\n",
}


def _record(lines: dict[str, dict[int, int]]) -> str:
    return "".join(f"SF:{p}\n" + "".join(f"DA:{n},{c}\n" for n, c in sorted(ls.items())) + "end_of_record\n"
                   for p, ls in lines.items())


COLD = {"src/cold/insert.rs": {4: 0, 5: 0, 6: 0}, "src/cold/search.rs": {4: 0, 5: 0}}
LCOV = {
    "test_a": {"src/hot.rs": {4: 2, 5: 2}, **COLD},
    "test_b": {"src/effects/mod.rs": {2: 1, 3: 1}, **COLD},
    "checks.rs::depth_is_two": {"src/checks.rs": {3: 1}, **COLD},
}


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _setup(graph, tmp_path, monkeypatch, lcov=LCOV, runner_args=(), files=FILES, failing=()):
    """`failing`: the tests that fail after writing their report (one with no report fails too)."""
    root, reports = tmp_path / "proj", tmp_path / "lcov"
    reports.mkdir()
    for name, lines in lcov.items():
        (reports / f"{name}.info").write_text(_record(lines))
    for name in failing:
        (reports / f"{name}.fail").write_text("")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text(
        '[[runner]]\nname = "flow"\nkind = "command"\n'
        "list = \"printf 'tests/flow/test_a.py\\\\ntests/flow/test_b.py\\\\nsrc/checks.rs::depth_is_two\\\\n'\"\n"
        f'run = "cp {reports}/$(basename {{id}} .py).info {{coverage_out}} '
        f'&& test ! -e {reports}/$(basename {{id}} .py).fail"\nformat = "lcov"\n')
    repo = git.Repo.init(str(root), initial_branch="main")
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "1", *runner_args])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return root, repo, base


@pytest.fixture
def project(graph, tmp_path, monkeypatch):
    return _setup(graph, tmp_path, monkeypatch, runner_args=("--runner", "flow"))


def _widened(sel) -> bool:
    """Selected as before this fix: the folders above it, up to the nearest holding tests (src/)."""
    return bool(sel["run_all"]) or "src/checks.rs::depth_is_two" in sel["tests"]


def _tests_for(root, base, head):
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _change(root, repo, edits: dict[str, tuple[str, str] | str]):
    for rel, edit in edits.items():
        path = root / rel
        if isinstance(edit, str):  # a new file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(edit)
            continue
        old, new = edit
        text = path.read_text()
        assert text.count(old) == 1, old
        path.write_text(text.replace(old, new))
    return _commit(repo, "change")


def test_files_every_report_measured_and_none_ran_are_untested(graph, project):
    """`--runner` naming every runner is the whole suite: what it measured is kept."""
    assert test_impact.untested_files(graph) == {"src/cold/insert.rs", "src/cold/search.rs"}


def test_a_change_inside_a_function_no_test_ran_selects_nothing(graph, project):
    root, repo, base = project
    head = _change(root, repo, {"src/cold/insert.rs": ("let at = v.len();", "let at = 0;")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and not sel["tests"], sel
    assert any("insert" in u for u in sel["uncovered"]), sel


def test_a_struct_field_of_a_file_no_test_ran_selects_nothing(graph, project):
    """A field is read through code of its type, which runs where it is used."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": ("pub fn search(", "pub struct Hit {\n    pub at: u32,\n}\n\npub fn search(")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and not sel["tests"], sel


def test_a_new_file_and_its_mod_line_in_a_folder_no_test_runs_select_nothing(graph, project):
    """And the test naming `src/effects/mod.rs` is not one naming `src/cold/mod.rs`."""
    root, repo, base = project
    head = _change(root, repo, {
        "src/cold/fold.rs": "pub fn fold() -> u32 {\n    1\n}\n",
        "src/cold/mod.rs": ("pub mod insert;\n", "pub mod fold;\n\npub mod insert;\n"),
        "src/cold/search.rs": ("let found = v.contains(&x);", "let found = v.contains(&x) || x == 0;")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and not sel["tests"], sel
    assert {"src/cold/fold.rs"} <= set(sel["uncovered"]), sel


def test_a_new_file_selects_nothing_with_the_graph_synced_to_it(graph, project):
    """The graph then has its functions, which no recording measured: new, not unmeasured."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/fold.rs": "pub fn fold() -> u32 {\n    let a = 1;\n    a\n}\n",
                                "src/cold/mod.rs": ("pub mod insert;\n", "pub mod fold;\n\npub mod insert;\n")})
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and not sel["tests"], sel
    assert sel["uncovered"], sel


def test_a_declaration_code_a_test_runs_imports_selects_those_tests(graph, project):
    """A constant (no line coverage measures it; inlined where it is used) of a file no test ran
    a line of changes the code using it."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/insert.rs": ("LIMIT: usize = 3", "LIMIT: usize = 4")})
    sel = _tests_for(root, base, head)
    assert sel["run_all"] or "tests/flow/test_a.py" in {t.split("::")[0] for t in sel["tests"]}, sel


def test_a_constant_a_test_names_selects_that_test(graph, project):
    """A Python test naming it, and a Rust test reading it (no coverage edge to its own code)."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": ("DEPTH: usize = 2", "DEPTH: usize = 3")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    # (and test_a's hot.rs, which names LEVEL: `pub use search::DEPTH as LEVEL`)
    assert {t.split("::")[0] for t in sel["tests"]} == {"tests/flow/test_a.py", "tests/flow/test_b.py", "src/checks.rs"}, sel


def test_a_constant_changed_with_a_function_beside_it_selects_the_tests_naming_it(graph, project):
    """One hunk: the function's tests (none) do not stand in for the constant's."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": (  # (lines 1-3: the constant to the function's header)
        "DEPTH: usize = 2;\n\npub fn search(v: &[u32], x: u32) -> bool {",
        "DEPTH: usize = 3;\n// searched to DEPTH\npub fn search(v: &[u32], x: u32) -> bool  {")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    # (and test_a's hot.rs, which names LEVEL: `pub use search::DEPTH as LEVEL`)
    assert {t.split("::")[0] for t in sel["tests"]} == {"tests/flow/test_a.py", "tests/flow/test_b.py", "src/checks.rs"}, sel


def test_a_macro_of_a_file_no_test_ran_selects_the_tests_naming_it(graph, project):
    """A Rust `macro_rules!` (no graph node): expanded where it is used, as a constant is."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/insert.rs": ("() => { 1 };", "() => { 2 };")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and {t.split("::")[0] for t in sel["tests"]} == {"tests/flow/test_a.py"}, sel


def test_a_macro_changed_with_a_function_beside_it_selects_the_tests_naming_it(graph, project):
    root, repo, base = project
    head = _change(root, repo, {"src/cold/insert.rs": (  # (one range: the function's end to the macro)
        "    v.insert(at, x);\n}\n\n#[macro_export]\nmacro_rules! spare {\n    () => { 1 };",
        "    v.insert(at, x + 1);\n} // insert\n// spare\n#[macro_export] // exported\nmacro_rules! spare { // one\n    () => { 2 };")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and {t.split("::")[0] for t in sel["tests"]} == {"tests/flow/test_a.py"}, sel


def _why(sel, test: str) -> list[str]:
    return [w for t, why in sel["tests"].items() if t.split("::")[0] == test for w in why]


def test_a_constant_renamed_or_derived_on_its_way_selects_the_tests_running_code_naming_the_new_name(graph, project):
    """In a module no test runs: `pub use search::DEPTH as LEVEL` (hot.rs, test_a's, uses LEVEL), and
    `pub const WIDE: usize = search::DEPTH * 2` (effects/mod.rs, test_b's, uses WIDE)."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": ("DEPTH: usize = 2", "DEPTH: usize = 3")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    assert any("runs code using src/cold/search.rs" in w for w in _why(sel, "tests/flow/test_a.py")), sel
    assert any("runs code using src/cold/search.rs" in w for w in _why(sel, "tests/flow/test_b.py")), sel


def test_a_derived_constant_its_users_name_without_the_changed_module_selects_their_tests(graph, tmp_path, monkeypatch):
    """`pub const WIDE = search::DEPTH * 2` in cold/mod.rs: code naming only `crate::cold::WIDE` (not
    `search`) still uses DEPTH's value. WIDE is declared in another file than search.rs, so it isn't a
    collision to disambiguate by search.rs's module."""
    files = {**FILES, "src/effects/mod.rs": "pub fn effect() -> u32 {\n    let a = crate::cold::WIDE;\n    a as u32\n}\n"}
    root, repo, base = _setup(graph, tmp_path, monkeypatch, runner_args=("--runner", "flow"), files=files)
    head = _change(root, repo, {"src/cold/search.rs": ("DEPTH: usize = 2", "DEPTH: usize = 3")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    assert any("runs code using src/cold/search.rs" in w for w in _why(sel, "tests/flow/test_b.py")), sel


def test_an_enum_discriminant_selects_the_tests_running_code_naming_the_enum(graph, project):
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": ("    A = 1,", "    A = 2,")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    assert any("runs code using src/cold/search.rs" in w for w in _why(sel, "tests/flow/test_b.py")), sel


def test_a_struct_field_selects_the_tests_running_code_naming_the_struct(graph, project):
    """`size_of::<Slot>()` in code a test runs, though no line of Slot's file runs."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": ("    pub at: u32,", "    pub at: u64,")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    assert any("runs code using src/cold/search.rs" in w for w in _why(sel, "tests/flow/test_b.py")), sel


def test_a_discriminant_below_lines_the_change_added_selects_the_tests_naming_the_enum(graph, project):
    """The graph is at the base commit: its line numbers for Mode are the old side's, not the new."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": (
        "pub const DEPTH", "// one\n// two\n// three\n// four\n// five\n// six\npub const DEPTH")})
    (root / "src/cold/search.rs").write_text((root / "src/cold/search.rs").read_text().replace("    A = 1,", "    A = 2,"))
    head = _commit(repo, "discriminant")
    sel = _tests_for(root, base, head)
    assert not sel["run_all"], sel
    assert any("runs code using src/cold/search.rs" in w for w in _why(sel, "tests/flow/test_b.py")), sel


def test_a_removed_constant_selects_the_tests_naming_it(graph, project):
    root, repo, base = project
    head = _change(root, repo, {"src/cold/search.rs": ("pub const DEPTH: usize = 2;\n\n", "")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and "src/checks.rs::depth_is_two" in sel["tests"], sel


def test_a_changed_reexport_selects_the_tests_running_code_naming_it(graph, project):
    """`pub use search::DEPTH as LEVEL` turned `pub use insert::LIMIT as LEVEL`, in a mod.rs of declarations."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/mod.rs": ("search::DEPTH as LEVEL", "insert::LIMIT as LEVEL")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and "tests/flow/test_a.py" in {t.split("::")[0] for t in sel["tests"]}, sel


def test_a_removed_macro_selects_the_tests_naming_it(graph, project):
    root, repo, base = project
    head = _change(root, repo, {"src/cold/insert.rs": ("#[macro_export]\nmacro_rules! spare {\n    () => { 1 };\n}\n", "")})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and {t.split("::")[0] for t in sel["tests"]} == {"tests/flow/test_a.py"}, sel


def test_a_new_file_a_test_names_selects_that_test(graph, project):
    """It may read the file (no module node yet): named by its path."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/table.rs": "pub fn table() -> u32 {\n    1\n}\n"})
    sel = _tests_for(root, base, head)
    assert not sel["run_all"] and {t.split("::")[0] for t in sel["tests"]} == {"tests/flow/test_a.py"}, sel


def test_a_file_no_report_has_still_runs_everything(graph, project):
    """Not instrumented (built without coverage): what runs it is unknown, folder or not."""
    root, repo, base = project
    head = _change(root, repo, {"src/cold/native.rs": ("let n = 7;", "let n = 8;")})
    sel = _tests_for(root, base, head)
    assert _widened(sel), sel


def test_a_new_file_beside_no_untested_code_still_runs_everything(graph, project):
    root, repo, base = project
    head = _change(root, repo, {"src/fresh/x.rs": "pub fn x() -> u32 {\n    1\n}\n"})
    sel = _tests_for(root, base, head)
    assert _widened(sel), sel


def _only_failed(sel, test: str) -> bool:
    """Nothing run-all, and one test selected whatever the change: the one that failed."""
    return (not sel["run_all"] and {t.split("::")[0] for t in sel["tests"]} == {test}
            and all(set(why) <= test_impact.UNCONDITIONAL for why in sel["tests"].values()))


def test_a_failed_test_with_no_report_leaves_the_others_untested_files(graph, tmp_path, monkeypatch):
    """test_b failed with no report: a change test_b would have run is still selected, by its failure
    (every change selects it), so the files the other reports measured and none ran stay untested."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch, lcov={k: v for k, v in LCOV.items() if k != "test_b"},
                              failing=("test_b",))
    assert test_impact.untested_files(graph) == {"src/cold/insert.rs", "src/cold/search.rs"}
    head = _change(root, repo, {"src/cold/insert.rs": ("let at = v.len();", "let at = 0;")})
    sel = _tests_for(root, base, head)
    assert _only_failed(sel, "tests/flow/test_b.py"), sel
    assert any("insert" in u for u in sel["uncovered"]), sel


def test_a_failed_test_with_a_report_does_not_turn_off_the_untested_files(graph, tmp_path, monkeypatch):
    """The same, for a test that wrote its report and then failed."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch, failing=("test_b",))
    assert test_impact.untested_files(graph) == {"src/cold/insert.rs", "src/cold/search.rs"}
    head = _change(root, repo, {"src/cold/insert.rs": ("let at = v.len();", "let at = 0;")})
    sel = _tests_for(root, base, head)
    assert _only_failed(sel, "tests/flow/test_b.py"), sel
    assert any("insert" in u for u in sel["uncovered"]), sel


@pytest.mark.parametrize("test_b, want", [
    # stopped before it measured search.rs: not taken off the untested ones for lacking from that report
    ({"src/effects/mod.rs": {2: 1}, "src/cold/insert.rs": {4: 0}}, {"src/cold/insert.rs", "src/cold/search.rs"}),
    # ...but a line of insert.rs it ran is a line some test ran
    ({"src/effects/mod.rs": {2: 1}, "src/cold/insert.rs": {4: 3}, "src/cold/search.rs": {4: 0}}, {"src/cold/search.rs"}),
])
def test_a_failed_test_with_a_partial_report_only_adds_the_lines_it_ran(graph, tmp_path, monkeypatch, test_b, want):
    _setup(graph, tmp_path, monkeypatch, lcov={**LCOV, "test_b": test_b}, failing=("test_b",))
    assert test_impact.untested_files(graph) == want


def test_a_file_one_report_lacks_is_not_untested(graph, tmp_path, monkeypatch):
    """test_b's binary didn't build search.rs in: it may run it there, unmeasured."""
    lcov = {**LCOV, "test_b": {"src/effects/mod.rs": {2: 1}, "src/cold/insert.rs": {4: 0}}}
    _setup(graph, tmp_path, monkeypatch, lcov=lcov)
    assert test_impact.untested_files(graph) == {"src/cold/insert.rs"}


def test_the_untested_accumulator():
    u = test_collect._Untested()
    u.add({"a.rs": False, "b.rs": True, "c.rs": False})
    u.add({"a.rs": False, "b.rs": False, "d.rs": False})
    assert u.files() == {"a.rs"} and u.ran == {"b.rs"}
    u.add({"a.rs": False}, ok=False)  # skipped, or pending: it stopped part way, and nothing selects it
    assert u.files() == set()
    v = test_collect._Untested()
    v.add({"a.rs": False})
    v.add(None)  # no report
    assert v.files() == set()
    assert test_collect._Untested().files() == set()


def test_a_failed_test_does_not_turn_the_untested_accumulator_off():
    """`tests-for` selects a failed test on every change ("failed last run"): what it would have
    run can't slip past it, so only the other tests' reports tell the untested files."""
    u = test_collect._Untested()
    u.add({"a.rs": False, "b.rs": True})
    u.add({"a.rs": False, "b.rs": False})
    u.add(None, ok=False, failed=True)  # no report
    assert u.files() == {"a.rs"}
    u.add({"c.rs": False}, ok=False, failed=True)  # a partial report: what it lacks, it may have run
    assert u.files() == {"a.rs"}
    u.add({"a.rs": True}, ok=False, failed=True)  # ...and a line of a file it ran is run
    assert u.files() == set() and u.ran == {"a.rs", "b.rs"}
    # but a test that failed and left a skipped one beside it still leaves the set off
    w = test_collect._Untested()
    w.add({"a.rs": False})
    w.add(None, ok=False, failed=True)
    w.add({"a.rs": False}, ok=False)
    assert w.files() == set()
    w = test_collect._Untested()
    w.add({"a.rs": False})
    w.add(None, failed=True)
    w.add(None)  # no report, and not failed
    assert w.files() == set()


def test_every_test_failed_leaves_no_file_untested():
    u = test_collect._Untested()
    u.add({"a.rs": False}, ok=False, failed=True)
    u.add(None, ok=False, failed=True)
    assert u.files() == set()


@pytest.mark.parametrize("name, text, want", [
    ("t.info", "SF:{r}/a.c\nDA:1,0\nDA:2,0\nend_of_record\nSF:{r}/b.c\nDA:1,0\nDA:2,3\nend_of_record\n"
               "SF:{r}/c.c\nDA:1,-\nend_of_record\nSF:/elsewhere/d.c\nDA:1,0\nend_of_record\n",
     {"a.c": False, "b.c": True}),
    ("t.cov", "mode: set\nexample.com/m/a.go:3.1,4.2 1 0\nexample.com/m/b.go:3.1,4.2 1 1\n",
     {"a.go": False, "b.go": True}),
    ("t.xml", '<?xml version="1.0"?><coverage><sources><source>{r}</source></sources><packages><package><classes>'
              '<class filename="a.py"><lines><line number="1" hits="0"/></lines></class>'
              '<class filename="b.py"><lines><line number="1" hits="2"/></lines></class>'
              '<class filename="c.py"><lines/></class></classes></package></packages></coverage>',
     {"a.py": False, "b.py": True}),
    ("t.json", None,  # istanbul, built with json.dumps below (a Windows path holds backslashes)
     {"a.js": False, "b.js": True}),
    ("m.xml", '<?xml version="1.0"?><results><modules><module name="m"><functions><function>'
              '<ranges><range source_id="0" covered="no" start_line="1" end_line="1"/>'
              '<range source_id="1" covered="yes" start_line="1" end_line="1"/></ranges></function></functions>'
              '<source_files><source_file id="0" path="{r}/A.cs"/><source_file id="1" path="{r}/B.cs"/>'
              '</source_files></module></modules></results>',
     {"A.cs": False, "B.cs": True}),
])
def test_every_report_format_tells_the_files_it_measured(tmp_path, name, text, want):
    root = tmp_path / "r"
    root.mkdir()
    (root / "go.mod").write_text("module example.com/m\n")
    for f in want:
        (root / f).write_text("x\n")
    report = tmp_path / name
    if text is None:
        stmt = {"0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 5}}}
        text = json.dumps({str(root / f): {"path": str(root / f), "statementMap": stmt, "s": {"0": n},
                                           "fnMap": {}, "f": {}} for f, n in (("a.js", 0), ("b.js", 1))})
    else:
        text = text.format(r=root)
    report.write_text(text)
    files: dict[str, bool] = {}
    test_impact.read_coverage_file(str(report), test_impact._RepoPaths(str(root)), files)
    assert files == want


@pytest.mark.parametrize("text, named", [
    ("see src/effects/mod.rs", False),
    ("src/cold/mod.rs", True),
    ('open("mod.rs")', True),
    ("../cold/mod.rs", True),
    ("cold/mod.rs.", True),
    ("xmod.rs", False),
    ("mod.rsx", False),
    ("/elsewhere/mod.rs", False),
    ("/checkout/src/cold/mod.rs", True),
])
def test_a_file_is_named_by_its_path_or_its_name_alone(text, named):
    assert test_impact.names_file(text, "src/cold/mod.rs") is named


def test_a_runner_list_naming_every_runner_is_the_whole_suite(graph, tmp_path, monkeypatch):
    """Without --runner too."""
    _setup(graph, tmp_path, monkeypatch)
    assert test_impact.untested_files(graph) == {"src/cold/insert.rs", "src/cold/search.rs"}
    shutil.rmtree(tmp_path / "proj")


@pytest.mark.parametrize("path, text, want", [
    ("a.rs", '//! `mod.rs` <-- the registry\nfn f<\'a>(x: &\'a str) { let q = \'"\'; open("src/x.rs"); } /* "no.rs" */',
     ['"src/x.rs"']),
    ("a.ts", 'const r = /"/; const t = `${d}/src/a.js`; x = a / b; y = "c.js" // "no.js"\nz = \'b.js\'',
     ["`${d}/src/a.js`", '"c.js"', "\'b.js\'"]),
    ("a.py", '# "no.py"\nDOC = """\nopen(\'in_doc.py\')\n"""\nopen(\'schema.py\')  # x',
     ['"""\nopen(\'in_doc.py\')\n"""', "\'schema.py\'"]),
    ("a.go", 'p := `raw/path.go` // `no.go`\nc := \'"\'; s := "x.go"', ["`raw/path.go`", '"x.go"']),
    ("a.cs", 'var p = @"C:\\tools\\"; var q = "tools/schema.py"; var r = """\n  src/s.cs\n  """;',
     ['@"C:\\tools\\"', '"tools/schema.py"', '"""\n  src/s.cs\n  """']),
    ("a.rs", 'let a = r#"x\\"#; let b = "src/x.rs"; let c = r"y\\"; let d = "z.rs";',
     ['r#"x\\"#', '"src/x.rs"', 'r"y\\"', '"z.rs"']),
])
def test_string_literals_by_language(path, text, want):
    """A path in a string counts, by the language's syntax; one in a comment doesn't."""
    assert test_impact._string_literals(text, path) == want


@pytest.mark.parametrize("text, named", [
    (r"src\effects\mod.rs", False), (r"src\cold\mod.rs", True), ("src\\\\cold\\\\mod.rs", True),
])
def test_a_windows_path_names_a_file_by_its_whole_path(text, named):
    assert test_impact.names_file(text, "src/cold/mod.rs") is named


@pytest.mark.parametrize("line, names", [
    ("pub use search::{DEPTH as LEVEL, Hit};", {"DEPTH", "LEVEL", "Hit"}),
    ("pub const WIDE: usize = search::DEPTH * 2;", {"WIDE"}),
    ("use std::sync::Arc;", set()),  # (an import: nothing for other files)
    ("let x = foo as u8;", set()),
    ("public const int LIMIT = 3;", {"LIMIT"}),  # C#: the declarator, not the type
    ("pub struct Slot<T>", {"Slot"}),
    ("static int helper(void) {", set()),  # a C function: its callers run its lines
    ("pub struct Slot(pub u32);", {"Slot"}),  # a tuple struct
    ("var Limit = 3", {"Limit"}),  # Go
    ('static const char *NAME = "x";', {"NAME"}),  # C: a pointer
    ("static const int SIZES[] = {1, 2};", {"SIZES"}),
    ("type Slot struct {", {"Slot"}),
    ("pub const LIMIT: usize = 3;", {"LIMIT"}),
])
def test_the_names_a_line_declares(line, names):
    assert test_impact._declared_names(line) == names


def test_a_declaring_line_v8_counts_is_a_file_some_test_ran(tmp_path):
    """V8 counts the line declaring a function never run as run: not an executed line of the test, but
    the file was loaded -- not one no test ran."""
    p = tmp_path / "r.info"
    p.write_text("SF:src/a.js\nFN:1,f\nFNDA:0,f\nDA:1,1\nDA:2,0\nend_of_record\n")
    files: dict[str, bool] = {}
    lines = test_impact.read_coverage_file(str(p), test_impact._RepoPaths(str(tmp_path)), files)
    assert lines == {} and files == {"src/a.js": True}


def test_declarations_spanning_lines_derive_names():
    """A wrapped initializer, and renames in a re-export or an import that spans lines."""
    texts = ["pub const WIDE: usize =\n    search::DEPTH * 2;\npub use search::{\n    DEPTH as LEVEL,\n    Hit,\n};\n",
             "from search import (\n    DEPTH as LV,\n)\n"]
    assert test_impact._derivations(texts)["DEPTH"] == {"WIDE", "LEVEL", "LV"}


def test_an_unclosed_raw_string_reads_in_linear_time():
    import time
    start = time.monotonic()
    test_impact._string_literals('x = """' + "a\n" * 5000, "a.cs")
    test_impact._string_literals('x = r#"' + "a\n" * 5000, "a.rs")
    assert time.monotonic() - start < 2


def test_a_word_in_a_comment_is_not_a_use():
    text = '/// Written as a copy\nlet w = Written::default(); // Written\nlet s = "# Written";'
    assert test_impact._without_comments(text, "a.rs") == ' \nlet w = Written::default();  \nlet s = "# Written";'


@pytest.mark.parametrize("text, line, names", [
    ("pub enum Mode {\n    A = 1,\n}\n", 2, {"Mode"}),
    ("pub struct Slot\n{\n    pub at: u32,\n}\n", 3, {"Slot"}),  # the brace on a line of its own
    ("pub struct S<T>\nwhere\n    T: Copy,\n{\n    pub at: T,\n}\n", 5, {"S"}),
    ("pub enum Mode {\n    A {\n        at: u32,\n    },\n}\n", 3, {"Mode"}),  # a variant's fields
    ("impl S {\n    fn f(&self) -> u32 {\n        let x = 1;\n    }\n}\n", 3, set()),  # a function's body
    ("pub struct Slot(\n    pub u32,\n);\n", 2, {"Slot"}),  # a wrapped tuple struct
    ("fn f(\n    a: u32,\n) {\n}\n", 2, set()),  # a function's parameters
    ("type Slot struct {\n\tAt uint32\n}\n", 2, {"Slot"}),  # Go
    ("var (\n\tLimit = 3\n\tOther = 4\n)\n", 2, {"Limit"}),  # a Go block of values
])
def test_the_enum_or_struct_a_line_is_in(text, line, names):
    assert test_impact._enclosing_types(text, [(line, line)]) == names


def test_a_changed_line_inside_a_wrapped_reexport_and_a_renamed_struct_name_what_they_declare():
    old, new = "pub use search::{\n    DEPTH as LEVEL,\n    Hit,\n};\n", "pub use search::{\n    LIMIT as LEVEL,\n    Hit,\n};\n"
    assert {"DEPTH", "LEVEL"} <= test_impact._removed_declarations(old, new)
    assert {"LIMIT", "LEVEL"} <= test_impact._declared_in(new, [(2, 2)])
    assert test_impact._removed_declarations("pub struct Slot {\n    pub at: u32,\n}\n",
                                             "pub struct RenamedSlot {\n    pub at: u32,\n}\n") == {"Slot"}
    assert test_impact._derivations(["const int WIDE = (int)Mode.A * 2;"])["Mode"] == {"WIDE"}


def test_a_changed_attribute_names_the_declaration_it_is_on():
    assert test_impact._declared_in("#[derive(Clone)]\n#[repr(packed)]\npub struct Slot {\n    pub at: u32,\n}\n",
                                    [(2, 2)]) == {"Slot"}
