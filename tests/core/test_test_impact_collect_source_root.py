"""A recording resolves its tests' coverage the way it marks them: with the checkout's source. Two
same-named Rust tests in different inline modules of one file are told apart only by reading it
(`src/lib.rs::a::tests::t`, `src/lib.rs::b::tests::t`); marked so but ingested without it, their
coverage was dropped, and a test marked and covering nothing is never selected (#1389)."""

from __future__ import annotations

import json

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest
from auryn.core.graph_client import GraphWriter

LIB = """\
pub mod a {
    pub fn fa(x: u32) -> u32 {
        let y = x + 1;
        y * 2
    }

    #[cfg(test)]
    mod tests {
        #[test]
        fn t() {
            assert_eq!(super::fa(1), 4);
        }
    }
}

pub mod b {
    pub fn fb(x: u32) -> u32 {
        let y = x + 2;
        y * 3
    }

    #[cfg(test)]
    mod tests {
        #[test]
        fn t() {
            assert_eq!(super::fb(1), 9);
        }
    }
}
"""
TESTS = ["src/lib.rs::a::tests::t", "src/lib.rs::b::tests::t"]
LCOV = {"a": {3: 1, 4: 1, 11: 1}, "b": {18: 1, 19: 1, 25: 1}}


def _commit(repo, msg):
    repo.git.add(A=True)
    who = git.Actor("T", "t@example.com")
    return repo.index.commit(msg, author=who, committer=who).hexsha


@pytest.fixture
def project(graph, tmp_path, monkeypatch):
    root, reports = tmp_path / "proj", tmp_path / "lcov"
    reports.mkdir()
    for mod, lines in LCOV.items():
        (reports / f"{mod}.info").write_text(
            "SF:src/lib.rs\n" + "".join(f"DA:{n},{c}\n" for n, c in lines.items()) + "end_of_record\n")
    (root / "src").mkdir(parents=True)
    (root / "Cargo.toml").write_text('[package]\nname = "proj"\nversion = "0.1.0"\nedition = "2021"\n')
    (root / "src" / "lib.rs").write_text(LIB)
    (root / ".auryn").mkdir()
    listing = "\\\\n".join(TESTS)
    (root / ".auryn" / "tests.toml").write_text(
        '[[runner]]\nname = "cargo"\nkind = "command"\n'
        f"list = \"printf '{listing}\\\\n'\"\n"
        # the module the test is in: src/lib.rs::<mod>::tests::t
        f'run = "cp {reports}/$(echo {{id}} | cut -d: -f3).info {{coverage_out}}"\nformat = "lcov"\n')
    repo = git.Repo.init(str(root), initial_branch="main")
    base = _commit(repo, "base")
    ingest.ingest_directory(GraphWriter(graph), str(root), project_name="proj", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    return root, repo, base


def _covers(graph):
    return sorted(graph.query("MATCH (t)-[:COVERS]->(f) RETURN t.test_ids, f.name").result_set)


def _tests_for(root, base, head):
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", base, "--head", head, "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _check(graph, project):
    root, repo, base = project
    covers = _covers(graph)
    assert any(f == "fa" and ids == [TESTS[0]] for ids, f in covers), covers
    assert any(f == "fb" and ids == [TESTS[1]] for ids, f in covers), covers
    (root / "src" / "lib.rs").write_text(LIB.replace("let y = x + 1;", "let y = x + 5;"))
    sel = _tests_for(root, base, _commit(repo, "change"))
    assert not sel["run_all"] and list(sel["tests"]) == [TESTS[0]], sel


def test_coverage_collect_keeps_the_coverage_of_tests_only_the_source_tells_apart(graph, project):
    res = CliRunner().invoke(cli.cli, ["coverage", "collect", "--path", str(project[0]), "--jobs", "1"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    _check(graph, project)


def test_coverage_ingest_keeps_the_coverage_of_tests_only_the_source_tells_apart(graph, project, tmp_path):
    root = project[0]
    (tmp_path / "list.txt").write_text("\n".join(TESTS) + "\n")
    lcov = "".join(f"TN:{t}\nSF:src/lib.rs\n" + "".join(f"DA:{n},{c}\n" for n, c in LCOV[t.split("::")[1]].items())
                   + "end_of_record\n" for t in TESTS)
    (tmp_path / "tests.info").write_text(lcov)
    res = CliRunner().invoke(cli.cli, ["coverage", "ingest", "--path", str(root), "--test-list", str(tmp_path / "list.txt"),
                                       "--lcov", str(tmp_path / "tests.info")])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    _check(graph, project)
