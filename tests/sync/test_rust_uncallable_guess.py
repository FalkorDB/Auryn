"""A method call on a receiver of unknown type is guessed only among the methods its caller can call."""

import pytest

from ._helpers import GitRepo, walk_and_assert

_CALLER = "pub fn h() { for n in all() { n.data(); } }\n"
_LIB = "pub mod tree;\npub mod caller;\n"


def _tree(visibility: str) -> str:
    return (f"pub mod leaf {{\n    pub struct Header;\n    impl Header {{ {visibility}fn data(&self) {{}} }}\n"
            "    pub mod inner { pub fn below() { for n in all() { n.data(); } } }\n}\n"
            "pub fn beside() { for n in all() { n.data(); } }\n")


def _callers(graph) -> set[str]:
    return {name for (name,) in graph.ro_query(
        "MATCH (c)-[:CALLS]->(:Method {name: 'data'}) RETURN c.name").result_set}


def test_a_changed_visibility_re_decides_untouched_callers(tmp_path, falkordb_connection):
    # Regression: `node.data()` on another crate's type was linked to a private `data` it can't reach.
    repo = GitRepo.init(tmp_path / "repo")
    refs = {}
    for visibility, callers in (
        ("", {"below"}), ("pub ", {"below", "beside", "h"}), ("pub(super) ", {"below", "beside"}),
        ("pub(crate) ", {"below", "beside", "h"}), ("pub(in crate::tree) ", {"below", "beside"}),
        ("pub(self) ", {"below"}),
    ):
        ref = repo.write({"src/lib.rs": _LIB, "src/caller.rs": _CALLER, "src/tree.rs": _tree(visibility)}).commit("next")
        refs[ref] = callers

    def check(graph, ref):
        assert _callers(graph) == refs[ref]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs)],
                    project="visible", label="Rust visibility", check_hop=check)


def test_a_private_namesake_does_not_make_a_call_ambiguous(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    two = "pub struct Doc; impl Doc { pub fn data(&self) {} }\n"
    ref = repo.write({"src/lib.rs": _LIB + "pub mod doc;\n", "src/caller.rs": _CALLER, "src/tree.rs": _tree(""),
                      "src/doc.rs": two}).commit("a private data and a pub one")

    def check(graph, _ref):
        assert graph.ro_query("MATCH ({name: 'h'})-[:CALLS]->(m:Method) RETURN m.qualified_name").result_set == [
            ["visible::doc::Doc::data"]]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible", check_hop=check)


@pytest.mark.parametrize("impl", ["impl Show for Header { fn data(&self) {} }", "impl Header { pub fn data(&self) {} }"])
def test_a_trait_method_is_not_private(tmp_path, falkordb_connection, impl):
    # `fn data` in a trait impl has no `pub`, yet it is as visible as the trait.
    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write({"src/lib.rs": _LIB, "src/caller.rs": _CALLER,
                      "src/tree.rs": f"pub struct Header;\n{impl}\n"}).commit("one")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible",
                    check_hop=lambda graph, _ref: _assert_called(graph))


def _assert_called(graph) -> None:
    assert _callers(graph) == {"h"}


def test_a_path_module_is_not_ruled_out(tmp_path, falkordb_connection):
    # `wire.rs` is loaded as `tree::wire`, so it may call tree's private method; its id doesn't say so.
    # Without the declaration it is a crate-root module, which may not.
    repo = GitRepo.init(tmp_path / "repo")
    tree = "pub struct Header;\nimpl Header { fn data(&self) {} }\n"
    base = {"src/lib.rs": "pub mod tree;\n", "src/wire.rs": _CALLER}
    loaded = repo.write({**base, "src/tree.rs": tree + '#[path = "wire.rs"] pub mod wire;\n'}).commit("loaded")
    plain = repo.write({**base, "src/tree.rs": tree}).commit("no longer loaded")

    def check(graph, ref):
        assert _callers(graph) == ({"h"} if ref == loaded else set())

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [loaded, plain, loaded],
                    project="visible", label="Rust path module", check_hop=check)


@pytest.mark.parametrize("item", ["{}fn f() {{}}\n", "pub struct S; impl S {{ {}fn f(&self) {{}} }}\n"])
def test_a_callable_made_private_loses_its_cross_repo_key(tmp_path, falkordb_connection, item):
    # Regression: the key stayed after a resync, so another repo's call could still land on it.
    repo = GitRepo.init(tmp_path / "repo")
    public = repo.write({"src/lib.rs": item.format("pub ")}).commit("public")
    private = repo.write({"src/lib.rs": item.format("")}).commit("private")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (f {name: 'f'}) RETURN f.linkage_key IS NOT NULL").result_set
        assert rows == [[ref == public]]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [public, private, public],
                    project="visible", check_hop=check)
