"""Delta-sync oracle for C++ overloads picked by argument count.

Every hop changes what a header or a .cpp offers -- an overload more or less, a default argument, a `...` --
never the callers, so incremental == full only holds if the resync re-resolves the untouched callers, and if a
function read back from the graph takes the same arguments as a parsed one. A default stands on the header's
declaration only; the .cpp that defines the function doesn't change with it. The callers include that header
through another one: a resync re-reads the files that include a changed header directly anyway."""

from __future__ import annotations

import pytest

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo, lang_report, walk_and_assert

_USE = """#include "all.hpp"
void f1() { app::f(1); }
void f2() { app::f(1, 2); }
void f3() { app::f(1, 2, 3); }
"""
_USE_N = """#include "all.hpp"
void m1(app::N& n) { n.m(1); }
void m2(app::N& n) { n.m(1, 2); }
void new0() { new app::N(); }
void new1() { app::N n(1); }
"""
_CPP = """#include "n.hpp"
namespace app {
void f(int a, int b) {}
void N::m(int a, int b) {}
N::N(int a) {}
}
"""


def _header(functions: str = "void f(int a, int b);", members: str = "void m(int a, int b); N(int a);") -> str:
    return "#pragma once\nnamespace app {\n%s\nclass N { public: %s };\n}\n" % (functions, members)


_BASE = {"f2()": "f(int,int)", "m2(n&)": "m(int,int)", "new1()": "n(int)"}
# (the header, another file's text, {caller: the overload it calls})
_HOPS = [
    (_header(), "", _BASE),
    (_header("void f(int a, int b = 2);"), "", {**_BASE, "f1()": "f(int,int)"}),
    (_header(members="void m(int a, int b = 2); N(int a = 1);"), "",
     {**_BASE, "m1(n&)": "m(int,int)", "new0()": "n(int)"}),
    (_header("void f(int a, int b, ...);"), "", {**_BASE, "f3()": "f(int,int)"}),
    (_header(), "namespace app { void f(int a) {} }\n", {**_BASE, "f1()": "f(int)"}),
    (_header("void f(int a, int b); void f(int a, int b, int c = 3);", "void m(int a, int b); void m(int a); N(int a);"),
     "namespace app { void f(int a, int b, int c) {} }\n", {**_BASE, "f3()": "f(int,int,int)", "m1(n&)": "m(int)"}),
]


def _build(repo: GitRepo) -> list[str]:
    shas = []
    repo.write({"use.cpp": _USE, "use_n.cpp": _USE_N, "n.cpp": _CPP, "all.hpp": '#include "n.hpp"\nclass Other;\n'})
    for i, (header, extra, _) in enumerate(_HOPS):
        repo.write({"n.hpp": header, "extra.cpp": extra + "void extra() {}\n"})
        shas.append(repo.commit(f"c{i}"))
    # the header holds the defaults and is only read back from the graph
    repo.write({"n.hpp": _HOPS[1][0]})
    shas.append(repo.commit("defaults"))
    repo.write({"n.cpp": _CPP + "void more() { app::f(1); }\n"})
    shas.append(repo.commit("only the definitions' file changes"))
    repo.write({"use.cpp": _USE + "void again() { app::f(1); }\n", "use_n.cpp": _USE_N + "void n() {}\n"})
    shas.append(repo.commit("only the callers change"))
    return shas


def test_overloads_bind_by_argument_count(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    for sha, (_, _, want) in zip(_build(repo), _HOPS):
        g = fresh_graph(falkordb_connection, "cppoverload")
        try:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "demo")
            got = {a.rsplit(".func.", 1)[1].replace("app::", ""): b.replace(".method.", ".func.").rsplit(".func.", 1)[1]
                   for a, b in g.ro_query("MATCH (a)-[:CALLS]->(b) RETURN a.id, b.id").result_set}
        finally:
            drop(g)
        assert got == want


def test_cpp_overload_delta(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    for walk in (shas, shas[::-1]):
        reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="demo")
        for report in reports:
            assert lang_report(report, "cpp").error is None


@pytest.mark.parametrize("last", ["void f() {}\n", "namespace app { void f() {} }\n"])
def test_a_call_no_overload_takes_follows_the_last_one_leaving(tmp_path, falkordb_connection, last):
    """`f(1)` names no placeholder while the project has an f it doesn't fit, and one once it is gone."""
    repo = GitRepo.init(tmp_path / "repo")
    repo.write({"go.cpp": "void go() { f(1); }\n", "a.cpp": last, "b.cpp": "void b() {}\n"})
    shas = [repo.commit("an f() that doesn't fit")]
    repo.write({"a.cpp": "void a() {}\n"})
    shas.append(repo.commit("no f"))
    repo.write({"a.cpp": last})
    shas.append(repo.commit("again"))
    repo.write({"b.cpp": "void f(int a) {}\n"})
    shas.append(repo.commit("and one that fits"))
    for walk in (shas, shas[::-1]):
        walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="demo")


def test_a_declaration_folded_into_its_definition_keeps_its_own_arguments(tmp_path, falkordb_connection):
    """`f(int, bool)` and `f(int, const bool)` are one function with two ids: the linker folds the declaration into
    the definition, and its edge with it. Read back, both still take what they take when parsed."""
    repo = GitRepo.init(tmp_path / "repo")
    go = "void none() { f(); }\nvoid one() { f(1); }\nvoid three() { f(1, 2, 3); }\n"
    repo.write({"f.cpp": "class K;\nvoid f(int a, bool b = true);\nvoid f(int a, const bool b) {}\n",
                "go.cpp": go})
    shas = [repo.commit("callers")]
    # (Both calls in one caller: the edge of an `f(1)` alone goes to the same function, but its `resolution` is
    # "resolved" after a full ingest, where the linker moved it there, and "name" after a resync.)
    repo.write({"go.cpp": go + "void again() { f(1); f(); }\n"})
    shas.append(repo.commit("only the callers change"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas, project="demo")


@pytest.mark.parametrize("call, scope", [("Box(1)", ""), ("ns::Box(1)", "ns")])
def test_a_class_arriving_takes_over_a_call_no_function_takes(tmp_path, falkordb_connection, call, scope):
    """`Box(1)` names a function `Box()` that can't take it, so it has no edge. A class `Box` added in another file
    takes it over (its constructor), though the caller's file doesn't change."""
    def wrap(code: str) -> str:
        return f"namespace {scope} {{ {code} }}\n" if scope else code + "\n"

    repo = GitRepo.init(tmp_path / "repo")
    repo.write({"go.cpp": f"void go() {{ {call}; }}\n", "fn.cpp": "namespace ns { void Box() {} }\n",
                "box.cpp": "void unrelated() {}\n"})
    before = repo.commit("a function Box")
    repo.write({"box.cpp": wrap("struct Box { Box(int v) {} };")})
    after = repo.commit("a class Box")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [before, after, before, after], project="demo")
