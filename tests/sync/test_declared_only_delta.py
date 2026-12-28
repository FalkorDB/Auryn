"""Resync of C and C++ symbols that are only DECLARED -- a prototype, a forward-declared type, a class's
method without a body. No file DEFINES them, so their declarations own the node, its Parameters and its
edges: when a declaration changes or goes, a resync must leave exactly what a full ingest builds."""

from __future__ import annotations

import pytest

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, dump, fresh_graph, ingest_repo, walk_and_assert

_OTHER = {"c": {"o.c": "int z(void) { return 1; }\n"}, "cpp": {"o.cpp": "int z() { return 1; }\n"}}


def _header(lang: str, body: str) -> str:
    return "#pragma once\n" + (f"namespace d {{ {body} }}\n" if lang == "cpp" else body + "\n")


# name -> commits; each maps a header stem to its declarations (`d` is a source file holding a definition).
_CASES = {
    "a prototype is removed": [{"a": "int f(int a);"}, {"a": "int g(int a);"}],
    "a prototype's file is deleted": [{"a": "int f(int a);"}, {}],
    "a parameter is renamed": [{"a": "int f(int a);"}, {"a": "int f(int b);"}],
    "a parameter gets a name": [{"a": "int f(int);"}, {"a": "int f(int b);"}],
    "a parameter is added": [{"a": "int f(int a);"}, {"a": "int f(int a, int b);"}],
    "a forward declaration is removed": [{"a": "struct S; void u(struct S *s);"}, {"a": "void u(int s);"}],
    "a forward declaration's file is deleted": [{"a": "struct S; void u(struct S *s);"}, {}],
    "one of two declarers is deleted": [{"a": "int f(int a);", "b": "int f(int b);"}, {"b": "int f(int b);"}],
    "one of two declarers drops it": [{"a": "int f(int a);", "b": "int f(int b);"},
                                      {"a": "int k(void);", "b": "int f(int b);"}],
    "the later declarer is edited": [{"a": "int f(int a);", "b": "int f(int b);"},
                                     {"a": "int f(int a);", "b": "int f(int c); int q(void);"}],
    "the later of two forward declarations moves": [{"a": "struct S;", "b": "struct S;"},
                                                    {"a": "struct S;", "b": "int q(void);\n\nstruct S;"}],
    "an earlier declarer is added": [{"b": "int f(int b);"}, {"a": "int f(int a);", "b": "int f(int b);"}],
    "a definition is added, then goes": [{"a": "int f(int a);"},
                                         {"a": "int f(int a);", "d": "int f(int x) { return x; }"},
                                         {"a": "int f(int a);"}],
    "a called prototype goes": [{"a": "int f(int a);", "d": "int k(void) { return f(1); }"},
                                {"d": "int k(void) { return f(1); }"}],
}


@pytest.mark.parametrize("lang", ["c", "cpp"])
@pytest.mark.parametrize("case", _CASES)
def test_resync_of_declared_only_symbols_matches_full(case, lang, tmp_path, falkordb_connection):
    repo, refs = GitRepo.init(tmp_path / "repo"), []
    for commit in _CASES[case]:
        repo.rm(*(f.name for f in repo.root.glob("[!.]*")))
        repo.write({**_OTHER[lang], **{
            stem + ((".c" if lang == "c" else ".cpp") if stem == "d" else (".h" if lang == "c" else ".hpp")):
            _header(lang, body) for stem, body in commit.items()}})
        refs.append(repo.commit(case))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", refs, project="decl", label=f"{lang}: {case}")


@pytest.mark.parametrize("before, after", [
    ("void load(int x);", "void load(int y);"),
    ("void load(int);", "void load(int y);"),
    ("void load(int x); int m;", "int m;"),
    ("struct I { void load(int x); };", "struct I { void load(int y); };"),
], ids=["renamed", "named", "method removed", "nested type"])
def test_resync_of_a_method_with_no_body_matches_full(before, after, tmp_path, falkordb_connection):
    repo, refs = GitRepo.init(tmp_path / "repo"), []
    for body in (before, after):
        repo.write({"k.hpp": f"class K {{ {body} }};\n"})
        refs.append(repo.commit(body))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", refs, project="decl", label=after)


@pytest.mark.parametrize("after", ["", "static int f(int y);\n"], ids=["removed", "renamed"])
def test_resync_of_a_static_prototype_leaves_a_file_named_like_its_children(tmp_path, falkordb_connection, after):
    """A static function's id nests under its file's (`foo.c.func.f`), and its Parameters' under that, where
    the ids of a file `foo.c.func.f.test.c` begin too: that file is not the prototype's."""
    repo = GitRepo.init(tmp_path / "repo")
    repo.write({"foo.c": "static int f(int x);\nint k(void) { return 1; }\n",
                "foo.c.func.f.test.c": "static int h(int z) { return z; }\nint t(void) { return h(1); }\n"})
    refs = [repo.commit("before")]
    repo.write({"foo.c": after + "int k(void) { return 1; }\n"})
    refs.append(repo.commit("after"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", refs, project="decl", label="static")


@pytest.mark.parametrize("ext", ["c", "cpp"])
@pytest.mark.parametrize("ours, theirs", [
    ("aaa", "bbb"), ("app", "app.copy"), ("app.copy", "app"), ("app", "app/lib"), ("app/lib", "app")])
def test_resync_leaves_another_repos_declaration_alone(tmp_path, falkordb_connection, ours, theirs, ext):
    """Repo A's prototype folds onto repo B's definition (ADR 0004). When B keeps only a prototype, its
    node is declared-only but B's: a resync of A must not take it for one of A's, also when one project's
    name begins with the other's."""
    a, b = GitRepo.init(tmp_path / "a"), GitRepo.init(tmp_path / "b")
    header = {"c": "a.h", "cpp": "a.hpp"}[ext]
    a.write({header: "#pragma once\nint f(int a);\n"})
    a1 = a.commit("a1")
    a.write({header: "#pragma once\nint q(void);\n"})
    a2 = a.commit("a2")
    b.write({f"b.{ext}": "int f(int b) { return b; }\nint g(void) { return f(1); }\n"})
    b1 = b.commit("b1")
    b.write({f"b.{ext}": "int f(int b);\nint g(void) { return f(1); }\n"})
    b2 = b.commit("b2")
    graph = fresh_graph(falkordb_connection, "decl_cross")
    for repo, ref, name in ((b, b1, theirs), (a, a1, ours), (b, b2, theirs)):
        ingest_repo(GraphWriter(graph), repo, ref, tmp_path / "cache", name)

    def of_b():  # file and callable ids: `c://app/func/f`, `cpp://app.func.f(int)`
        own = tuple(f"{ext}://{theirs}{rest}" for rest in ("/file/", "/func/", ".func."))
        return {k: v for k, v in dump(graph)[0].items() if k[1].startswith(own)}

    before = of_b()
    declares = "MATCH (:File {id: $file})-[:DECLARES]->(n) RETURN n.id"
    ((declared,),) = graph.ro_query(declares, {"file": f"{ext}://{ours}/file/{header}"}).result_set
    assert declared in {i for _, i in before}  # folded onto theirs
    ingest_repo(GraphWriter(graph), a, a2, tmp_path / "cache", ours)
    assert of_b() == before
    ((declared,),) = graph.ro_query(declares, {"file": f"{ext}://{ours}/file/{header}"}).result_set
    assert declared.startswith(f"{ext}://{ours}") and "func" in declared and "q" in declared  # the resync ran
    drop(graph)
