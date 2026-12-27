"""Delta-sync oracle for Java overloads picked by argument count.

Every hop changes which constructors or methods a type in ANOTHER file offers, never the callers', so
incremental == full only holds if the resync re-resolves the untouched callers, and if a type read back
from the graph offers the same overloads (varargs included) as a parsed one."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo, lang_report, walk_and_assert

_USE = """package app;
public class Use {
    void make() { new N("1"); }
    void one(N n) { n.f("1"); }
    void two(N n) { n.f("1", true); }
    void log(N n) { n.log("a", 1, 2); }
    void same(N n) { n.v("a", "b"); }
    void many() { new N("a", true, 1); }
    void rec() { new R(1); }
    void rec0() { new R(); }
}
"""
_N1, _N2 = "    public N(String v) {}\n", "    public N(String v, boolean b) {}\n"
_F1, _F2 = "    void f(String v) {}\n", "    void f(String v, boolean b) {}\n"
_LOG = "    void log(String m, Object... args) {}\n"
_ONE, _MANY = "    void v(String s) {}\n", "    void v(String... xs) {}\n"  # one method id: the first's node
_SAME = _MANY + _ONE
_NV = "    public N(String v, boolean b, int... rest) {}\n"
_NF = _NV.replace("...", "")


_R = "package app;\npublic record R(int a) {\n%s}\n"
_COMPACT, _R0 = "    public R {}\n", "    public R() { this(0); }\n"


def _n(*members: str) -> str:
    return "package app;\npublic class N {\n" + "".join(members) + "}\n"


# (N's members, {caller: the overload it calls}). R has a compact constructor in the first hops only.
_HOPS = [
    ((_N2, _F2), {"two(n)": "f(string,boolean)"}),
    ((_N2, _N1, _F2, _F1), {"make()": "n(string)", "one(n)": "f(string)", "two(n)": "f(string,boolean)"}),
    ((_N1, _N2, _F1, _LOG), {"make()": "n(string)", "one(n)": "f(string)", "log(n)": "log(string,object)"}),
    ((_N1, _LOG, _SAME), {"make()": "n(string)", "log(n)": "log(string,object)", "same(n)": "v(string)"}),
    ((_LOG,), {"log(n)": "log(string,object)"}),
    # reordered, or one `...` more or less: no id changes, only the calls that fit
    ((_ONE, _MANY, _NF), {"many()": "n(string,boolean,int)"}),
    ((_MANY, _ONE, _NV), {"same(n)": "v(string)", "many()": "n(string,boolean,int)"}),
    ((_LOG.replace("...", ""), _NF, _F1.replace("String v", "String... v")),
     {"one(n)": "f(string)", "two(n)": "f(string)", "many()": "n(string,boolean,int)"}),
    ((_LOG, _F1), {"one(n)": "f(string)", "log(n)": "log(string,object)"}),
]
# R's members at each hop, and which of its constructors `new R(1)` and `new R()` call
_RECORD = [(_COMPACT, "r(int)", None), (_COMPACT + _R0, "r(int)", "r()"), (_R0, None, "r()")]


def _record(hop: int) -> tuple[str, str | None, str | None]:
    return _RECORD[hop % len(_RECORD)]


def _build(repo: GitRepo) -> list[str]:
    shas = []
    repo.write({"app/Other.java": "package app;\npublic class Other {}\n"})  # never changes: a delta reuses it
    for i, (members, _) in enumerate(_HOPS):
        repo.write({"app/N.java": _n(*members), "app/R.java": _R % _record(i)[0], "app/Use.java": _USE})
        shas.append(repo.commit(f"c{i}"))
    # the callers change while N is only read back from the graph
    repo.write({"app/N.java": _n(_N1, _N2, _F1, _F2, _LOG, _ONE, _MANY), "app/R.java": _R % (_COMPACT + _R0)})
    shas.append(repo.commit("all overloads"))
    repo.write({"app/Use.java": _USE.replace("void make()", "// edited\n    void make()")})
    shas.append(repo.commit("only the callers change"))
    return shas


def test_overloads_bind_by_argument_count(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    for i, (sha, (_, want)) in enumerate(zip(_build(repo), _HOPS)):
        _, one, none = _record(i)
        want = {k: v for k, v in {**want, "rec()": one, "rec0()": none}.items() if v}
        g = fresh_graph(falkordb_connection, "joverload")
        try:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "demo")
            got = {a.split(".method.")[1]: b.split(".method.")[1]
                   for a, b in g.ro_query("MATCH (a)-[:CALLS]->(b) RETURN a.id, b.id").result_set
                   if ".class.use." in a}
        finally:
            drop(g)
        assert got == want


def test_java_overload_delta(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    for walk in (shas, shas[::-1]):
        reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", walk, project="demo")
        for report in reports[1:]:
            assert lang_report(report, "java").result.files_cached > 0  # the delta path, not a full rebuild
