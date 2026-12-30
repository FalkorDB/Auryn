"""A change outside every function, in a language whose code there runs nothing as a file loads
(`test_impact._DECLARATIVE`: Rust), is read by name: a type, a field, an enum's variant, an import,
an impl block's header change the code that names what they declare (and an impl's own functions).
Its tests are those running that code -- not every test running any function of the file, nor
(when no test ran the file: new since the coverage, or with no function) every test. Only what no
name stands for keeps the file's rules: an item a macro writes, code a linker runs by symbol, a
changed declaration of an existing module.

Recorded as FalkorDB's flow tests are: a `command` runner copying each test's LCOV. One table per
language (`CASES`): a project, the LCOV each test wrote, and per case an edit and the tests it
selects -- add a language's cases beside Rust's."""

from __future__ import annotations

import json
import re
import textwrap

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

RUST = {
    "Cargo.toml": '[package]\nname = "proj"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub mod error;\npub mod hot;\npub mod other;\npub mod pool;\npub mod user;\npub mod aliases;\npub mod typed;\n"
                 "pub mod consts;\npub mod consts2;\npub mod facade;\npub mod reader;\n",
    "src/pool.rs": textwrap.dedent("""\
        use std::io::Read;
        use std::sync::Mutex;

        /// What workers share.
        pub struct Workers {
            pub count: usize,
        }

        impl Workers {
            pub const MAX: usize = 4;

            pub fn none() -> Self {
                let count = 0;
                Self { count }
            }
        }

        /// What a worker holds, by its own count.
        pub trait Holds {
            fn held(
                &self,
                extra: usize,
            ) -> usize;
        }

        impl Holds for Workers {
            fn held(&self, extra: usize) -> usize { self.count + extra }
        }

        pub fn start(n: usize) -> usize {
            let w = Workers::none();
            w.held(n)
        }

        pub fn spare(n: usize) -> usize {
            let m = Mutex::new(n);
            *m.lock().unwrap() * 2
        }
        """),
    # declarations only: no function, so no report measures it
    "src/error.rs": textwrap.dedent("""\
        /// Why a write stops.
        #[derive(Debug)]
        pub enum WriteError {
            NoVector(u64), Spare,
            #[deprecated(
                note = "a held round ends"
            )]
            RoundHeld,
        }
        """),
    "src/hot.rs": textwrap.dedent("""\
        pub fn hot(x: usize) -> usize {
            let y = crate::pool::spare(x);
            y + 1
        }

        pub fn fails() -> String {
            let e = crate::error::WriteError::RoundHeld;
            format!("{e:?}")
        }

        pub fn wrapped(w: &crate::typed::Wrapped) -> usize {
            w.count
        }
        """),
    # a glob re-export: the code reading through it names nothing it declares
    "src/consts.rs": "pub const LIMIT: u8 = 3;\n",
    "src/consts2.rs": "pub const LIMIT: u8 = 4;\n",
    "src/facade.rs": "pub use crate::consts::*;\n",
    "src/reader.rs": "pub fn limit() -> u8 {\n    let l = crate::facade::LIMIT;\n    l + 1\n}\n",
    # a type alias over two lines: the code naming it names what it stands for
    "src/typed.rs": "pub type Wrapped =\n    crate::pool::Workers;\n",
    # a `Workers` of its own: a change to pool.rs's is not one to it
    "src/other.rs": textwrap.dedent("""\
        use std::num::Wrapping;

        pub struct Workers {
            pub n: Wrapping<u8>,
        }

        fn make() -> Workers {
            Workers { n: Wrapping(1) }
        }

        pub fn other() -> u8 {
            let w: Workers = make();
            w.n.0
        }
        """),
    # pool.rs's `Workers`, imported: a comment naming a struct of that name, or a `Workers` of a
    # block's own, is not one of the file's
    "src/user.rs": textwrap.dedent("""\
        use crate::pool::{Holds, Workers};

        // struct Workers is pool.rs's: this file declares none

        pub fn count(w: &Workers) -> usize {
            w.count + w.held(0)
        }

        #[cfg(test)]
        mod tests {
            struct Workers;
        }
        """),
}

# pool.rs's `Workers` and error.rs's variants under other names: a module's alias, an import's,
# a path past a `Workers` of the file's own, a glob of the enum's variants
FILES_ALIASES = textwrap.dedent("""\
    use crate::error::WriteError::*;
    use crate::pool as p;
    use crate::pool::{Workers as Renamed};

    pub struct Workers {
        pub own: u8,
    }

    pub fn via_module() -> usize {
        let w: p::Workers = p::Workers::none();
        w.count
    }

    pub fn via_alias(w: &Renamed) -> usize {
        w.count + 1
    }

    pub fn via_path() -> usize {
        std::mem::size_of::<crate::pool::Workers>()
    }

    pub fn via_glob() -> bool {
        let e = Spare;
        matches!(e, Spare)
    }
    """)
RUST["src/aliases.rs"] = FILES_ALIASES

# each test's report: the lines it ran, of the functions named (their bodies)
RUST_RUNS = {
    "test_start": {"src/pool.rs": ["none", "start"]},
    "test_spare": {"src/pool.rs": ["spare"], "src/hot.rs": ["hot"]},
    "test_err": {"src/hot.rs": ["fails"]},
    "test_other": {"src/other.rs": ["other"]},
    "test_user": {"src/user.rs": ["count"]},
    "test_mod": {"src/aliases.rs": ["via_module"]},
    "test_alias": {"src/aliases.rs": ["via_alias"]},
    "test_path": {"src/aliases.rs": ["via_path"]},
    "test_glob": {"src/aliases.rs": ["via_glob"]},
    "test_wrapped": {"src/hot.rs": ["wrapped"]},
    "test_limit": {"src/reader.rs": ["limit"]},
}

# (edits: path -> (old, new) or a new file's text; the tests selected; whether main ran every test)
RUST_CASES = {
    "a struct's field: the code naming the struct": (
        {"src/pool.rs": ("pub count: usize,", "pub count: u64,")},
        {"test_start", "test_user", "test_mod", "test_alias", "test_path", "test_wrapped"}),
    # (a variant changed, added or removed: those after it number anew -- the code naming any, by a glob too)
    "an enum's new variant, in a file no report measured": (
        {"src/error.rs": ("    RoundHeld,\n", "    RoundHeld,\n    NotWanted,\n")}, {"test_err", "test_glob"}),
    "a literal in a variant's attribute, on a line of its own: the code naming it": (
        {"src/error.rs": ('"a held round ends"', '"a held round stops"')}, {"test_err", "test_glob"}),
    "a variant with fields of its own, added: every variant's code": (
        {"src/error.rs": ("    NoVector(u64), Spare,\n", "    Big { a: u8 },\n    NoVector(u64), Spare,\n")},
        {"test_err", "test_glob"}),
    "an associated constant: the code naming its type": (
        {"src/pool.rs": ("pub const MAX: usize = 4;", "pub const MAX: usize = 8;")},
        {"test_start", "test_user", "test_mod", "test_alias", "test_path", "test_wrapped"}),
    # (beside a changed function: that function's tests -- a glob import runs nothing as the file
    # loads, and no test reads it through the module, so neither every test nor the folder's)
    "a test module appended, importing its parent's names by a glob": (
        {"src/hot.rs": ("    y + 1\n}\n", "    y + 2\n}\n\n#[cfg(test)]\nmod tests {\n    use super::*;\n}\n")},
        {"test_spare"}),
    "an attribute of an enum: the code naming it": (
        {"src/error.rs": ("#[derive(Debug)]", "#[derive(Debug, Clone)]")}, {"test_err", "test_glob"}),
    "a parameter of a trait's function, on a line of its own: the code calling it": (
        {"src/pool.rs": ("        extra: usize,\n", "        extra: u64,\n")}, {"test_start", "test_user"}),
    "the end of a trait function's signature: the code calling it": (
        {"src/pool.rs": ("    ) -> usize;", "    ) -> u64;")}, {"test_start", "test_user"}),
    "an impl block's header: its functions": (
        {"src/pool.rs": ("impl Workers {", "impl Workers where Self: Sized {")},
        {"test_start", "test_user", "test_mod", "test_alias", "test_path", "test_wrapped"}),
    "an import nothing reads differently": (
        {"src/pool.rs": ("use std::sync::Mutex;", "use std::sync::{Mutex, RwLock};")}, set()),
    "an import rebinding a name: the functions reading it": (
        # (every function of the file: a name the project doesn't declare as a type may be a trait,
        # whose methods code calls without naming it)
        {"src/pool.rs": ("use std::sync::Mutex;", "use parking_lot::Mutex;")}, {"test_spare", "test_start"}),
    "an import of a trait no code names (its methods'): every function of its scope": (
        {"src/pool.rs": ("use std::io::Read;", "use std::io::BufRead;")}, {"test_start", "test_spare"}),
    "an import a declaration reads: the code naming what it declares": (
        # (and user.rs, whose `use` binds a `Workers`: an import's path isn't followed through
        # re-exports, so any binding of the name may mean it)
        {"src/other.rs": ("use std::num::Wrapping;", "use core::num::Wrapping;")}, {"test_other", "test_user"}),
    "a new file and its module declaration": (
        {"src/fresh.rs": "pub struct Fresh;\n", "src/lib.rs": ("pub mod error;\n", "pub mod error;\npub mod fresh;\n")},
        set()),
    # what no name stands for: the file's own rules (every test running a function of it)
    "an item a macro writes": (
        {"src/pool.rs": ("/// What workers share.", "thread_local! {\n    static SEEN: u8 = 1;\n}\n\n/// What workers share.")},
        {"test_start", "test_spare"}),
    "code run by symbol": (
        {"src/pool.rs": ("/// What workers share.", "#[no_mangle]\npub static SEEN: u8 = 1;\n\n/// What workers share.")},
        {"test_start", "test_spare"}),
}

CASES = {"rust": (RUST, RUST_RUNS, RUST_CASES)}


def _body_lines(text: str, name: str) -> list[int]:
    """The lines of function `name`'s body (by its braces), 1-based."""
    lines = text.split("\n")
    start = next(i for i, ln in enumerate(lines) if re.search(rf"\bfn {name}\b", ln))
    depth, out = 0, []
    for i in range(start, len(lines)):
        if depth > 0 and lines[i].strip() not in ("}", ""):
            out.append(i + 1)
        depth += lines[i].count("{") - lines[i].count("}")
        if depth == 0 and i > start:
            break
    return out


def _lcov(files: dict[str, str], runs: dict[str, list[str]]) -> str:
    return "".join(f"SF:{path}\n" + "".join(f"DA:{n},1\n" for fn in fns for n in _body_lines(files[path], fn))
                   + "end_of_record\n" for path, fns in runs.items())


def _commit(repo, msg):
    repo.git.add(A=True)
    repo.index.commit(msg, author=git.Actor("T", "t@example.com"), committer=git.Actor("T", "t@example.com"))
    return repo.head.commit.hexsha


def _setup(graph, tmp_path, monkeypatch, files, runs):
    root, reports = tmp_path / "proj", tmp_path / "lcov"
    reports.mkdir()
    for test, ran in runs.items():
        (reports / f"{test}.info").write_text(_lcov(files, ran))
        files = {**files, f"tests/flow/{test}.py": f"def {test}():\n    pass\n"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    listing = "\\\\n".join(f"tests/flow/{t}.py" for t in runs)
    (root / ".auryn").mkdir()
    (root / ".auryn" / "tests.toml").write_text(
        f'[[runner]]\nname = "flow"\nkind = "command"\nlist = "printf \'{listing}\\\\n\'"\n'
        f'run = "cp {reports}/$(basename {{id}} .py).info {{coverage_out}}"\nformat = "lcov"\n')
    repo = git.Repo.init(str(root), initial_branch="main")
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(root), "--jobs", "1", "--runner", "flow"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    return root, repo, base


def _change(root, repo, edits):
    for rel, edit in edits.items():
        path = root / rel
        if isinstance(edit, str):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(edit)
            continue
        old, new = edit
        text = path.read_text()
        assert text.count(old) == 1, old
        path.write_text(text.replace(old, new))
    return _commit(repo, "change")


@pytest.mark.parametrize("language, case", [(lang, case) for lang, (_f, _r, cases) in CASES.items() for case in cases])
def test_a_declaration_change_selects_the_tests_running_code_naming_it(graph, tmp_path, monkeypatch, language, case):
    files, runs, cases = CASES[language]
    edits, expected = cases[case]
    root, repo, base = _setup(graph, tmp_path, monkeypatch, files, runs)
    head = _change(root, repo, edits)
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    sel = json.loads(res.stdout)
    assert not sel["run_all"], sel["run_all"]
    assert {t.split("::")[0].rsplit("/", 1)[-1].removesuffix(".py") for t in sel["tests"]} == expected, sel["tests"]


G = "pub use crate::consts::*;\n"
G2 = "pub use crate::consts2::*;\n"


@pytest.mark.parametrize("path, before, after", [
    ("src/facade.rs", G, G2),  # a declaration-only file
    ("src/reader.rs", RUST["src/reader.rs"], G2 + RUST["src/reader.rs"]),  # a measured one
    # in a group, both sides
    ("src/facade.rs", "pub use crate::{consts::*, pool::Workers};\n", "pub use crate::{consts2::*, pool::Workers};\n"),
    # after an attribute on its line, one line and grouped over lines
    ("src/facade.rs", "#[allow(unused)] " + G, "#[allow(unused)] " + G2),
    ("src/facade.rs", "#[allow(unused)] pub use crate::{\n    consts::*,\n};\n",
     "#[allow(unused)] pub use crate::{\n    consts2::*,\n};\n"),
    # two inline modules swapping theirs: the file's set is the same, `facade::a::LIMIT` isn't
    ("src/facade.rs", G + "pub mod a {\n    " + G + "}\npub mod b {\n    " + G2 + "}\n",
     G + "pub mod a {\n    " + G2 + "}\npub mod b {\n    " + G + "}\n"),
])
def test_a_changed_glob_re_export_runs_every_test(graph, tmp_path, monkeypatch, path, before, after):
    """What a glob re-export passes on (`pub use crate::consts::*;`) no name says, nor any edge:
    code reads it through the module (`crate::facade::LIMIT`) with no import. An existing file
    changing one runs every test (a new file's had no reader)."""
    root, repo, base = _setup(graph, tmp_path, monkeypatch, {**RUST, path: before}, RUST_RUNS)
    head = _change(root, repo, {path: after})
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["run_all"] == [f"{path} (a changed glob re-export passes on what no name says)"]


def test_a_comment_beside_a_glob_re_export_runs_no_extra_test(graph, tmp_path, monkeypatch):
    """A comment's change, or a re-export written in one, is no re-export changed."""
    files = {**RUST, "src/reader.rs": "pub use crate::consts::*; // the old limit\n// pub use crate::consts::*;\n"
             + RUST["src/reader.rs"]}
    root, repo, base = _setup(graph, tmp_path, monkeypatch, files, RUST_RUNS)
    head = _change(root, repo, {"src/reader.rs": ("// the old limit\n// pub use crate::consts::*;",
                                                  "// the new limit\n// pub use crate::consts2::*;")})
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["run_all"] == []


def test_a_renamed_files_changed_glob_re_export_runs_every_test(graph, tmp_path, monkeypatch):
    """A renamed file's old text is under its old path: a glob re-export it changed is one an
    existing reader may read through, not a new file's."""
    notes = "".join(f"// what the facade passes on, note {k}\n" for k in range(12))  # (git sees a rename)
    root, repo, base = _setup(graph, tmp_path, monkeypatch, {**RUST, "src/facade.rs": notes + G}, RUST_RUNS)
    repo.git.mv("src/facade.rs", "src/front.rs")
    (root / "src/front.rs").write_text(notes + G2)
    (root / "src/lib.rs").write_text((root / "src/lib.rs").read_text().replace("pub mod facade;", "pub mod front;"))
    head = _commit(repo, "rename")
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["run_all"] == ["src/front.rs (a changed glob re-export passes on what no name says)"]
