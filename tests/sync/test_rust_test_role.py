"""A Rust callable's `test_role` follows its attributes through a resync, and the readers use it."""
from auryn.core import compact
from auryn.core.impact import impact_of_diff

from ._helpers import GitRepo, lang_report, walk_and_assert

_LIB = "pub mod store;\n"
_STORE = "pub fn commit() -> u8 {{ 1 }}\n\n{cfg}mod checks {{\n    use super::*;\n    fn setup() {{ commit(); }}\n" \
         "    {attr}fn nothing_is_published() {{ setup(); }}\n}}\n"


def test_rust_test_role_resync(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")

    def store(cfg="#[cfg(test)]\n", attr="#[test] "):
        return repo.write({"src/lib.rs": _LIB, "src/store.rs": _STORE.format(cfg=cfg, attr=attr)})

    marked = store().commit("a test and its helper")
    no_test = store(attr="").commit("the test attribute goes")
    plain = store(cfg="", attr="").commit("the module is production code")
    expected = {marked: ("test", "support"), no_test: ("support", "support"), plain: (None, None)}

    def check(graph, ref):
        roles = dict(graph.ro_query(
            "MATCH (f:Function) WHERE f.name <> 'commit' RETURN f.name, f.test_role").result_set)
        assert (roles["nothing_is_published"], roles["setup"]) == expected[ref]
        report = impact_of_diff(graph, {"src/store.rs": [(1, 1)]})
        assert report["impact"]["tests_covering"] == (["nothing_is_published"] if ref == marked else [])
        assert ("no test coverage found on the blast radius" in report["flags"]) == (ref != marked)
        shown = compact.locate(graph, "setup")
        assert ("1 in tests hidden" in shown) == (ref != plain), shown

    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache",
                              [marked, no_test, plain, no_test, marked, plain, marked],
                              project="rust-test-role", label="Rust test role", check_hop=check)
    # Every hop after the first is incremental: it re-reads store.rs and leaves lib.rs alone.
    assert [lang_report(r, "rust").result.files_cached for r in reports] == [0, 1, 1, 1, 1, 1, 1]


def test_rust_test_role_of_a_function_with_a_production_twin(tmp_path, falkordb_connection):
    # `#[cfg(test)] fn now` beside `#[cfg(not(test))] fn now` is one node: the first one's role hid it.
    repo = GitRepo.init(tmp_path / "repo")
    fake, real = "#[cfg(test)]\nfn now() -> u8 { 0 }\n", "#[cfg(not(test))]\nfn now() -> u8 { 1 }\n"
    refs = {}
    for text, role in ((fake + real, None), (fake, "support"), (real + fake, None)):
        refs[repo.write({"src/lib.rs": _LIB, "src/store.rs": text}).commit("next")] = role

    def check(graph, ref):
        assert graph.ro_query("MATCH (f:Function {name: 'now'}) RETURN f.test_role").result_set == [[refs[ref]]]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *refs],
                    project="rust-twin", label="Rust test role of a twin", check_hop=check)
