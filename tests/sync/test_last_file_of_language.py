"""Removing a language's last file removes that language from the graph: incremental == full.

A language with no file left in the source has nothing to sync, so the resync has to notice that the
project still holds its subgraph and run its (now empty) sync once more. That used to happen for a few
listed languages only; every other language kept its whole old subgraph.
"""

from __future__ import annotations

import pytest
from redis.exceptions import ResponseError

from auryn.core import ingest
from auryn.core.graph_client import GraphWriter
from sync._helpers import (
    GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir, ingest_repo, lang_report,
)

_FILES = {
    "bash": {"z.sh": "f() { :; }\ng() { f; ls; }\n"},
    "c": {"z.c": "void f(void) {}\n"},
    "ci": {".github/workflows/a.yml": "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n"},
    "compose": {"docker-compose.yml": "services:\n  a:\n    image: redis:7\n"},
    "cpp": {"z.cpp": "void f() {}\n"},
    "csharp": {"Z.cs": "class Z { void F() { System.Console.Write(1); } }"},
    "cuda": {"z.cu": "__global__ void f(int *a) {}\n"},
    "docker": {"Dockerfile": "FROM python:3.12\nRUN echo hi\n"},
    "docs": {"z.md": "# Z\nCall `m.g`, later `m.missing`.\n"},  # a link into the code left, and a placeholder
    "go": {"go.mod": "module x.y/p\n", "z.go": "package a\nimport \"fmt\"\nfunc F() { fmt.Println() }\n"},
    "helm": {"chart/Chart.yaml": "apiVersion: v2\nname: a\nversion: 1.0.0\n"},
    "java": {"Z.java": "class Z { void f() { java.util.List.of(); } }"},
    "julia": {"z.jl": "f() = 1\n"},
    "k8s": {"k.yaml": "apiVersion: v1\nkind: Service\nmetadata:\n  name: a\nspec:\n  ports: [{port: 80}]\n"},
    "kotlin": {"z.kt": "fun f() {}\n"},
    "kustomize": {"kustomization.yaml": "resources: []\nnamePrefix: a-\n"},
    "lean": {"Z.lean": "theorem f : 1 = 1 := rfl\n"},
    "php": {"z.php": "<?php\nfunction f() {}\n"},
    "plsql": {"t.sql": "CREATE TABLE city (id INT, url TEXT);\n"},
    "python": {"z.py": "import os\ndef f():\n    os.getcwd()\n"},
    "ruby": {"z.rb": "def f\nend\n"},
    "rust": {"Cargo.toml": "[package]\nname = \"p\"\nversion = \"0.1.0\"\n", "src/lib.rs": "pub fn f() {}\n"},
    "swift": {"z.swift": "func f() {}\n"},
    "tcl": {"z.tcl": "proc f {} { return 1 }\n"},
    "terraform": {"z.tf": 'resource "aws_s3_bucket" "b" { bucket = "x" }\n'},
    "typescript": {"z.ts": "export function f() {}\n"},
}


def _other(language: str) -> dict[str, str]:
    """A file of some other language, so the source is never empty."""
    return {"m.rb": "def g\nend\n"} if language == "python" else {"m.py": "def g():\n    pass\n"}


def test_every_file_based_language_is_covered():
    assert set(_FILES) == set(ingest.discover_git_languages())


@pytest.mark.parametrize("language", sorted(_FILES))
def test_removing_the_last_file_removes_the_language(language, falkordb_connection, tmp_path):
    repo = GitRepo.init(tmp_path / "app").write({**_FILES[language], **_other(language)})
    both = repo.commit()
    one = repo.rm(*_FILES[language]).commit()
    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    try:
        report = ingest_repo(GraphWriter(synced), repo, both, tmp_path / "c", "app")
        assert lang_report(report, language).result is not None
        before = dump(synced)
        ingest_repo(GraphWriter(synced), repo, one, tmp_path / "c", "app")
        ingest_repo(GraphWriter(full), repo, one, tmp_path / "c", "app")
        assert_graphs_equal(dump(full), dump(synced), language)
        # ...and once it is gone, the next resync doesn't run that language again
        again = ingest_repo(GraphWriter(synced), repo, one, tmp_path / "c", "app")
        assert lang_report(again, language) is None
        # the files coming back bring it back
        ingest_repo(GraphWriter(synced), repo, both, tmp_path / "c", "app")
        assert_graphs_equal(before, dump(synced), language)
    finally:
        drop(synced, full)


_MANIFESTS = {
    "csharp": {"Z.csproj": "<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n"},
    "go": {"go.mod": "module x.y/p\n\nrequire a.b/c v1.0.0\n"},
    "java": {"pom.xml": "<project><groupId>a</groupId><artifactId>b</artifactId></project>\n"},
    "php": {"composer.json": '{"autoload": {"psr-4": {"A\\\\": "src/"}}}\n'},
    "rust": {"Cargo.toml": "[package]\nname = \"p\"\nversion = \"0.1.0\"\n"},
    "typescript": {"package.json": '{"name": "p"}\n', "tsconfig.json": "{}\n"},
}


@pytest.mark.parametrize("language", sorted(_MANIFESTS))
def test_a_manifest_left_behind_keeps_nothing(language, falkordb_connection, tmp_path):
    """A first ingest skips a language that has a manifest but no source file."""
    source = {p: t for p, t in _FILES[language].items() if p not in _MANIFESTS[language]}
    _removed_equals_full(language, {**source, **_MANIFESTS[language]}, list(source), falkordb_connection, tmp_path)


def test_a_header_with_only_a_prototype_leaves_nothing(falkordb_connection, tmp_path):
    _removed_equals_full("c", {"z.h": "int f(void);\n"}, ["z.h"], falkordb_connection, tmp_path)


def _removed_equals_full(language, files, gone, conn, tmp_path):
    repo = GitRepo.init(tmp_path / "app").write({**files, **_other(language)})
    refs = [repo.commit(), repo.rm(*gone).commit()]
    synced, full = fresh_graph(conn), fresh_graph(conn)
    try:
        for ref in refs:
            ingest_repo(GraphWriter(synced), repo, ref, tmp_path / "c", "app")
        ingest_repo(GraphWriter(full), repo, refs[1], tmp_path / "c", "app")
        assert_graphs_equal(dump(full), dump(synced), language)
    finally:
        drop(synced, full)


_NOTHING = {"other.yaml": "x: 1\n", "empty.tf": "# nothing\n"}  # read for k8s and Terraform, but empty of them


@pytest.mark.parametrize("language, left", [
    # one language for each way of syncing: by id prefix, by provenance, by full recompute (and a Solution),
    # and those that leave the Project out of an empty target
    *(pytest.param(lang, {}, id=lang) for lang in ("python", "c", "plsql", "ci", "helm", "kustomize", "k8s", "terraform")),
    pytest.param("k8s", _NOTHING, id="k8s-others-stay"), pytest.param("terraform", _NOTHING, id="terraform-others-stay"),
    pytest.param("go", {"go.mod": "module x.y/p\n"}, id="go-manifest-stays"),
])
@pytest.mark.parametrize("then", [1, 0], ids=["forward", "back"])
def test_a_cleanup_that_fails_is_done_by_the_next_resync(language, left, then, falkordb_connection, tmp_path,
                                                         monkeypatch):
    """Whichever delete fails: the Project goes last, so the next resync still knows there is work left --
    also one back to the commit that still had the files, which must write and stamp the Project again."""
    repo = GitRepo.init(tmp_path / "app").write({**_FILES[language], **_other(language), **left})
    refs = [repo.commit(), repo.rm(*(_FILES[language].keys() - left.keys())).commit()]
    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    real, allowed, failed = type(synced).query, [0], []
    kw = {"solution_name": "Sln", "enrichment_only": ("none",)}  # no framework hooks: they have deletes of their own

    def query(self, cypher, *a, **k):
        if "DELETE" in cypher and "MERGE" not in cypher and self.name == synced.name and not failed:
            if not allowed[0]:
                failed.append(cypher)
                raise ResponseError("injected")
            allowed[0] -= 1
        return real(self, cypher, *a, **k)

    try:
        ingest_repo(GraphWriter(full), repo, refs[then], tmp_path / "c", "app", **kw)
        for n in range(60):  # let n deletes through, fail the next one, and resync
            ingest_repo(GraphWriter(synced), repo, refs[0], tmp_path / "c", "app", **kw)
            allowed[0], failed[:] = n, []
            with monkeypatch.context() as m:
                m.setattr(type(synced), "query", query)
                try:
                    ingest_repo(GraphWriter(synced), repo, refs[1], tmp_path / "c", "app", **kw)
                except ResponseError:
                    pass
            if not failed:
                break
            ingest_repo(GraphWriter(synced), repo, refs[then], tmp_path / "c", "app", **kw)
            # A sync that fails between dropping the last edge to a shared placeholder and the placeholder
            # itself leaves it, whatever the sync was for: not what this is about.
            synced.query("MATCH (n) WHERE n.id STARTS WITH 'extern://' AND NOT (n)--() DELETE n")
            assert_graphs_equal(dump(full), dump(synced), f"{language}, delete {n} failed: {failed[0][:120]}")
        assert n and not failed
    finally:
        drop(synced, full)


@pytest.mark.parametrize("language", ["ci", "compose", "helm", "k8s", "kustomize", "terraform"])
def test_a_file_with_nothing_of_the_language_may_stay(language, falkordb_connection, tmp_path):
    """Files it reads by suffix are left, but none of them holds anything: `other.yaml` is no manifest."""
    _removed_equals_full(language, {**_FILES[language], **_NOTHING}, list(_FILES[language]), falkordb_connection, tmp_path)


@pytest.mark.parametrize("language", ["csharp", "plsql"])
def test_a_solution_left_without_projects_goes_too(language, falkordb_connection, tmp_path):
    """C# and PL/SQL nest a project under its solution: both its id and a Solution node."""
    repo = GitRepo.init(tmp_path / "app").write({**_FILES[language], **_other(language)})
    both = repo.commit()
    one = repo.rm(*_FILES[language]).commit()

    def sync(graph, ref, project="app"):
        ingest.ingest_repository(GraphWriter(graph), str(repo.root), ref=ref, project_name=project, solution_name="Sol",
                                 cache_root=tmp_path / "c", deep="off", auto_install=False)

    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    try:
        sync(synced, both)
        sync(synced, both, "other")
        sync(synced, one)
        solutions = f"MATCH (s:Solution)-[:HAS_PROJECT]->(p) WHERE p.id STARTS WITH '{language}://' RETURN p.name"
        assert synced.query(solutions).result_set == [["other"]]  # the solution's other project is untouched
        sync(synced, one, "other")
        sync(full, one)
        sync(full, one, "other")
        assert_graphs_equal(dump(full), dump(synced), language)
    finally:
        drop(synced, full)


def test_only_this_projects_nodes_go(falkordb_connection, tmp_path):
    """Two repos in one graph, one named beneath the other: losing `app`'s last Kotlin, Java and Go file
    leaves `app/lib`'s alone, and a placeholder both call."""
    files = {**_FILES["kotlin"], **_FILES["java"], **_FILES["go"]}
    repos = {name: GitRepo.init(tmp_path / str(i)).write({**files, "m.py": "x = 1\n"})
             for i, name in enumerate(("app", "app/lib"))}
    g = fresh_graph(falkordb_connection)
    try:
        for name, repo in repos.items():
            repo.commit()
            ingest_repo(GraphWriter(g), repo, repo.head(), tmp_path / "c", name)
        kept = {s: dump(g, f"{s}://app/lib") for s in ("kotlin", "java", "go")}
        repos["app"].rm(*files).commit()
        ingest_repo(GraphWriter(g), repos["app"], repos["app"].head(), tmp_path / "c", "app")
        for scheme, before in kept.items():
            assert before[0] and dump(g, f"{scheme}://app/lib") == before
            assert g.query("MATCH (p:Project {id: $i}) RETURN p", {"i": f"{scheme}://app"}).result_set == []
        externs = "MATCH (n) WHERE n.id STARTS WITH 'extern://go/' RETURN count(n)"
        assert g.query(externs).result_set == [[1]]
    finally:
        drop(g)


def test_a_project_not_read_from_the_repo_is_kept(falkordb_connection, tmp_path):
    """`auryn run plsql` and `run csharp` write a Project of the same id without a `repo_uri`; a repo sync
    never had its files, so it doesn't take their absence for a removal."""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "m.py").write_text("x = 1\n")
    g = fresh_graph(falkordb_connection)
    try:
        ingest_dir(GraphWriter(g), tmp_path / "app", "app")
        g.query("CREATE (p:Project {id: 'plsql://app', name: 'app', provenance: 'source'})"
                "-[:HAS_TABLE]->(:Table {id: 'plsql://app.table.city', name: 'city'})")
        ingest_dir(GraphWriter(g), tmp_path / "app", "app")
        assert g.query("MATCH (t:Table) RETURN t.id").result_set == [["plsql://app.table.city"]]
    finally:
        drop(g)


def test_a_language_whose_plugin_is_gone_keeps_its_nodes(falkordb_connection, tmp_path, monkeypatch):
    root = (repo := GitRepo.init(tmp_path / "app").write({**_FILES["kotlin"], "m.py": "x = 1\n"})).root
    repo.commit()
    g = fresh_graph(falkordb_connection)
    try:
        ingest_dir(GraphWriter(g), root, "app")
        before = dump(g, "kotlin://app")
        installed = {k: v for k, v in ingest.discover_git_languages().items() if k != "kotlin"}
        monkeypatch.setattr(ingest, "discover_git_languages", lambda *a, **k: installed)
        (root / "z.kt").unlink()
        ingest_dir(GraphWriter(g), root, "app")
        assert before[0] and dump(g, "kotlin://app") == before
    finally:
        drop(g)


def test_the_cleanup_pass_runs_no_deep_engine(falkordb_connection, tmp_path):
    """There is nothing left to analyze: the deep pass (scip-java, rust-analyzer, Roslyn...) isn't started."""
    root = (repo := GitRepo.init(tmp_path / "app").write({**_FILES["java"], "m.rb": "def g\nend\n"})).root
    repo.commit()
    g = fresh_graph(falkordb_connection)
    try:
        ingest_dir(GraphWriter(g), root, "app")
        (root / "Z.java").unlink()
        report = ingest.ingest_directory(GraphWriter(g), str(root), project_name="app", deep="inline",
                                         auto_install=False)
        assert lang_report(report, "java").deep_status is None
        assert dump(g, "java://app") == ({}, {})
    finally:
        drop(g)


def test_a_failed_project_removal_is_that_languages_error(falkordb_connection, tmp_path, monkeypatch):
    """Like a failed phase: reported for its language, the others still removed, the next resync finishes it."""
    from auryn.core import ingest

    gone = ("python", "c")
    repo = GitRepo.init(tmp_path / "app").write({**_FILES["python"], **_FILES["c"], **_other("python")})
    both = repo.commit()
    one = repo.rm(*_FILES["python"], *_FILES["c"]).commit()
    synced, full = fresh_graph(falkordb_connection), fresh_graph(falkordb_connection)
    real = ingest._remove_project
    try:
        ingest_repo(GraphWriter(synced), repo, both, tmp_path / "c", "app")
        with monkeypatch.context() as m:
            m.setattr(ingest, "_remove_project",
                      lambda w, pid: (_ for _ in ()).throw(ResponseError("injected")) if pid.startswith("python://")
                      else real(w, pid))
            report = ingest_repo(GraphWriter(synced), repo, one, tmp_path / "c", "app")
        assert "injected" in lang_report(report, "python").error
        assert lang_report(report, "c").error is None
        assert not synced.ro_query("MATCH (p:Project {id: 'c://app'}) RETURN p").result_set
        ingest_repo(GraphWriter(synced), repo, one, tmp_path / "c", "app")
        ingest_repo(GraphWriter(full), repo, one, tmp_path / "c", "app")
        assert_graphs_equal(dump(full), dump(synced), ", ".join(gone))
    finally:
        drop(synced, full)
