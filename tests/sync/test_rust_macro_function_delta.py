"""A function written inside a macro call stays the same after a resync as after a full ingest: added,
edited, removed, and next to a same-named function other files call."""

from ._helpers import GitRepo, lang_report, walk_and_assert

_ID = '    reg!(funcs, "id", fn id(rt, args) { %s });\n'


def _register(*bodies):
    return "use crate::util::helper;\npub fn register() {\n" + "".join(bodies) + "}\n"


def test_functions_inside_macro_calls_resync_as_a_full_ingest(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    none = repo.write({
        "src/lib.rs": "pub mod reg; pub mod util; pub mod user; pub mod late;\n", "src/reg.rs": _register(),
        "src/util.rs": "pub fn helper() {}\n", "src/user.rs": "pub fn h() { id(1, 2); }\n",
        "src/late.rs": "",
    }).commit("no inner function")
    added = repo.write({"src/reg.rs": _register(_ID % "1")}).commit("add it")
    calling = repo.write({"src/reg.rs": _register("\n", _ID % "helper()")}).commit("it calls helper")
    real = repo.write({"src/late.rs": "pub fn id(a: u8, b: u8) {}\n"}).commit("a function `id` that h() does name")
    user = repo.write({"src/user.rs": "pub fn h() { id(3, 4); }\n"}).commit("only the caller's file changes")
    moved = repo.write({"src/util.rs": "", "src/late.rs": "pub fn id(a: u8, b: u8) {}\npub fn helper() {}\n"}
                       ).commit("move helper")

    def check(graph, ref):
        nested = graph.ro_query("MATCH ({name: 'register'})-[:HAS_NESTED_FUNCTION]->(f) RETURN f.name").result_set
        assert nested == ([] if ref == none else [["id"]])
        callers = graph.ro_query("MATCH (x)-[:CALLS]->({name: 'helper'}) RETURN x.name").result_set
        assert callers == ([] if ref in (none, added) else [["id"]])
        # never the one inside `register`
        called = graph.ro_query("MATCH (f:File)-[:DEFINES]->(t)<-[:CALLS]-({name: 'h'}) RETURN f.path").result_set
        assert called == ([["src/late.rs"]] if ref in (real, user, moved) else [])

    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache",
                              [none, added, calling, real, user, moved, calling, none], project="macro-fn",
                              label="Rust macro functions", check_hop=check)
    assert all(lang_report(r, "rust").result.files_cached for r in reports[1:])  # every later hop is incremental
