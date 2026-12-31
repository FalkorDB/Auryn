"""`tests-for` on a change adding many files to one folder (a codemod, vendored or generated code):
each new file asks for its folder's tests, which used to be looked up again for every one of them,
with the whole diff parsed again for each file's imports. 2,000 added files spent 22 minutes in a
CI run; the lookups are now made once per folder."""
from __future__ import annotations

import json

import git
import pytest
from click.testing import CliRunner

from auryn import cli
from auryn.core import ingest, test_impact
from auryn.core.graph_client import GraphWriter

ACTOR = git.Actor("T", "t@example.com")


def _commit(repo, root, files, msg):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    repo.git.add(A=True)
    return repo.index.commit(msg, author=ACTOR, committer=ACTOR).hexsha


@pytest.mark.parametrize("listed", [True, False], ids=["modules-listed", "loaded-by-nothing"])
def test_a_folders_tests_are_looked_up_once_however_many_files_it_gains(graph, tmp_path, monkeypatch, listed):
    """`listed`: code loads whatever module the folder holds (pkgutil), so each new one is any test's; else
    nothing loads them, and they are no test's."""
    root = tmp_path / "r"
    repo = git.Repo.init(str(root), initial_branch="main")
    c0 = _commit(repo, root, {"calc/__init__.py": "", "calc/ops.py": "def add(a, b):\n    return a + b\n",
                              "calc/found.py": "import pkgutil\n\nimport calc.gen\n\n\ndef names():\n"
                              "    return list(pkgutil.iter_modules(calc.gen.__path__))\n" if listed else "",
                              "tests/__init__.py": "",
                              "tests/test_ops.py": "from calc.ops import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"},
                 "c0")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=c0, project_name="r", deep="off", embed="off")
    cov = {"tests/test_ops.py::test_add": {"calc/ops.py": {2}, "tests/test_ops.py": {5}}}
    test_impact.mark_tests(graph, list(cov), str(root))
    test_impact.ingest_coverage(graph, cov, complete=True)
    test_impact.set_coverage_commit(graph, c0)
    n = 60
    c1 = _commit(repo, root, {f"calc/gen/m{i}.py": f"def f{i}(x):\n    return x + {i}\n" for i in range(n)}, "many")
    ingest.ingest_repository(GraphWriter(graph), str(root), ref=c1, project_name="r", deep="off", embed="off")
    monkeypatch.setattr(cli, "_repo_graph", lambda *a: (root, graph, None))
    calls = []
    real = test_impact._tests_in_files
    monkeypatch.setattr(test_impact, "_tests_in_files",
                        lambda graph, spans, files, *a, **k: calls.append(len(set(files))) or real(graph, spans, files, *a, **k))
    res = CliRunner().invoke(cli.cli, ["tests-for", "--path", str(root), "--base", c0, "--head", c1, "--json"])
    assert res.exit_code == 0, (res.output, repr(res.exception))
    doc = json.JSONDecoder().raw_decode(res.stdout[res.stdout.index("{"):])[0]
    assert len(doc["run_all"]) == (n if listed else 0), doc  # (each new file is outside what the coverage saw)
    assert not doc["tests"]
    # the files looked through: a few per new file, not its whole folder for each (n * n)
    assert sum(calls) < 5 * n, sum(calls)
