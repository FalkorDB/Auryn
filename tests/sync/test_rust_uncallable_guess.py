"""A method call on a receiver of unknown type is guessed only among the methods its caller can call."""

import pytest

from . import _helpers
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
        ("", {"below"}), ("pub(crate) ", {"below", "beside", "h"}), ("pub(super) ", {"below", "beside"}),
        ("pub (/* all */ crate) ", {"below", "beside", "h"}), ("pub(in crate::tree) ", {"below", "beside"}),
        ("pub(self) ", {"below"}), ("pub ( in tree ) ", {"below", "beside"}),  # 2015: from the crate root
        ("pub(in crate::r#tree) ", {"below", "beside"}),  # a raw identifier names the same module
        ("pub(in crate::/* why */tree) ", {"below", "beside"}),
    ):
        ref = repo.write({"src/lib.rs": _LIB, "src/caller.rs": _CALLER, "src/tree.rs": _tree(visibility)}).commit("next")
        refs[ref] = callers

    # `pub` comes last: a method that stops being `pub` keeps its linkage_key on a resync, a separate bug.
    public = repo.write({"src/tree.rs": _tree("pub ")}).commit("public")
    refs_and_public = {**refs, public: {"below", "beside", "h"}}

    def check(graph, ref):
        assert _callers(graph) == refs_and_public[ref]

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [*refs, *reversed(refs), public],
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


@pytest.mark.parametrize("wire", [
    # the method is on a type from another module, and is visible in wire's logical parent
    "impl crate::Header { pub(super) fn data(&self) {} }\n",
    "pub mod deep { impl crate::Header { pub(in super::super) fn data(&self) {} } }\n",
])
def test_a_method_in_a_path_module_is_not_ruled_out(tmp_path, falkordb_connection, wire):
    repo = GitRepo.init(tmp_path / "repo")
    plain = repo.write({
        "src/lib.rs": "pub struct Header;\npub mod tree;\n", "src/tree/mod.rs": "pub mod caller;\n",
        "src/tree/caller.rs": _CALLER, "src/physical/wire.rs": wire}).commit("not loaded")
    loaded = repo.write({"src/tree/mod.rs": 'pub mod caller;\n#[path = "../physical/wire.rs"] pub mod wire;\n'}).commit(
        "loaded as tree::wire")

    def check(graph, ref):
        assert _callers(graph) == ({"h"} if ref == loaded else set())

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [plain, loaded, plain, loaded],
                    project="visible", label="Rust path module method", check_hop=check)


@pytest.mark.parametrize(("declarer", "attribute", "path"), [
    ("src/lib.rs", "", "../wire.rs"),  # read from src/tree/, the inline module's directory
    ("src/host.rs", "", "../../wire.rs"),  # not a mod.rs: read from src/host/tree/
    ("src/lib.rs", '#[path = "a/b"] ', "../../wire.rs"),  # read from src/a/b/
])
def test_a_path_module_declared_in_an_inline_module(tmp_path, falkordb_connection, declarer, attribute, path):
    repo = GitRepo.init(tmp_path / "repo")
    head = "pub mod host;\n" if declarer == "src/lib.rs" else ""
    tree = (attribute + "pub mod tree {{\n    pub struct Header;\n    impl Header {{ fn data(&self) {{}} }}\n    {}\n}}\n")
    files = {"src/lib.rs": "pub mod host;\n", "src/host.rs": "", "src/wire.rs": _CALLER}
    plain = repo.write({**files, declarer: head + tree.format("")}).commit("not loaded")
    loaded = repo.write({declarer: head + tree.format(f'#[path = "{path}"] pub mod wire;')}).commit("loaded")

    def check(graph, ref):
        assert _callers(graph) == ({"h"} if ref == loaded else set())

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [plain, loaded, plain, loaded],
                    project="visible", label="Rust inline path module", check_hop=check)


@pytest.mark.parametrize(("home", "caller"), [
    ("src/main.rs", "src/worker.rs"),  # main.rs declares `mod worker;`, whose file reads as the library's
    ("tests/common/mod.rs", "tests/it.rs"),
])
def test_targets_of_one_package_are_not_ruled_out(tmp_path, falkordb_connection, home, caller):
    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write({"Cargo.toml": '[package]\nname = "visible"\nversion = "0.1.0"\n', caller: _CALLER,
                      home: "pub struct Header;\nimpl Header { pub(crate) fn data(&self) {} }\n"}).commit("one")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible",
                    check_hop=lambda graph, _ref: _assert_called(graph))


def test_another_package_is_ruled_out(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write({"a/src/lib.rs": "pub struct Header;\nimpl Header { pub(crate) fn data(&self) {} }\n",
                      "b/src/lib.rs": _CALLER}).commit("two packages")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible",
                    check_hop=lambda graph, _ref: _assert_no_callers(graph))


def _assert_no_callers(graph) -> None:
    assert _callers(graph) == set()


def test_an_ordinary_child_of_an_inline_path_module(tmp_path, falkordb_connection):
    # `mod wire;` in `#[path = "physical"] mod tree { .. }` loads src/physical/wire.rs as `tree::wire`.
    repo = GitRepo.init(tmp_path / "repo")
    tree = ("{}pub mod tree {{\n    pub struct Header;\n    impl Header {{ fn data(&self) {{}} }}\n"
            "    pub mod wire;\n}}\n")
    files = {"src/physical/wire.rs": _CALLER, "src/tree/wire.rs": ""}
    plain = repo.write({**files, "src/lib.rs": tree.format("")}).commit("tree's wire is src/tree/wire.rs")
    loaded = repo.write({"src/lib.rs": tree.format('#[path = "physical"] ')}).commit("now src/physical/wire.rs")

    def check(graph, ref):
        assert _callers(graph) == ({"h"} if ref == loaded else set())

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [plain, loaded, plain, loaded],
                    project="visible", label="Rust child of an inline path module", check_hop=check)


def test_a_raw_named_inline_module(tmp_path, falkordb_connection):
    # `mod r#type` keeps `r#type` in its scope id; `pub(in crate::r#type)` must still name it.
    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write({"src/lib.rs": "pub mod r#type {\n    pub struct Header;\n"
                      "    impl Header { pub(in crate::r#type) fn data(&self) {} }\n"
                      "    pub fn h() { for n in all() { n.data(); } }\n}\n"}).commit("one")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible",
                    check_hop=lambda graph, _ref: _assert_called(graph))


def test_the_first_of_two_cfg_alternatives_decides_the_reach(tmp_path, falkordb_connection, monkeypatch):
    # Both modules' `Header::data` are one node, the first one's. Making only the first private leaves
    # `Doc::data` the one candidate the untouched caller can reach.
    # A method that stops being `pub` keeps its linkage_key on a resync (#1176, item 4): leave it out here.
    monkeypatch.setattr(_helpers, "NODE_CACHE_FIELDS", _helpers.NODE_CACHE_FIELDS | {"linkage_key"})
    repo = GitRepo.init(tmp_path / "repo")
    hdr = ("pub struct Header;\n#[cfg(unix)] mod a {{ impl crate::hdr::Header {{ {}fn data(&self) {{}} }} }}\n"
           "#[cfg(not(unix))] mod b {{ impl crate::hdr::Header {{ pub fn data(&self) {{}} }} }}\n")
    files = {"src/lib.rs": _LIB + "pub mod hdr;\npub mod doc;\n", "src/caller.rs": _CALLER, "src/tree.rs": "",
             "src/doc.rs": "pub struct Doc; impl Doc { pub fn data(&self) {} }\n"}
    public = repo.write({**files, "src/hdr.rs": hdr.format("pub ")}).commit("both public: ambiguous")
    private = repo.write({"src/hdr.rs": hdr.format("")}).commit("the first is private")

    def check(graph, ref):
        rows = graph.ro_query("MATCH ({name: 'h'})-[:CALLS]->(m:Method) RETURN m.qualified_name").result_set
        assert rows == ([["visible::doc::Doc::data"]] if ref == private else [])

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [public, private, public, private],
                    project="visible", label="Rust cfg alternatives", check_hop=check)


@pytest.mark.parametrize("files", [
    # `mod r#tree`'s directory is src/tree
    {"src/lib.rs": "pub mod r#tree {\n    pub struct Header;\n    impl Header { fn data(&self) {} }\n"
                   "    #[path = \"x.rs\"] pub mod inner;\n}\n", "src/tree/x.rs": _CALLER},
    # a raw string names a path like any other
    {"src/lib.rs": "pub mod tree;\n", "src/wire.rs": _CALLER,
     "src/tree.rs": "pub struct Header;\nimpl Header { fn data(&self) {} }\n#[path = r\"wire.rs\"] pub mod wire;\n"},
])
def test_a_raw_spelling_still_loads_its_path_module(tmp_path, falkordb_connection, files):
    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write(files).commit("one")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible",
                    check_hop=lambda graph, _ref: _assert_called(graph))


def test_an_empty_restricted_path_is_not_read_as_a_scope():
    # `pub(in ::)` doesn't parse as Rust, but the parser keeps the item: no reach, rather than an IndexError.
    from auryn.ingestors.rust import resolution
    assert resolution._reach("pub(in ::)", "rust://p/crate/lib.p") is None


def test_an_empty_inline_path_keeps_the_declaring_directory(tmp_path, falkordb_connection):
    # `#[path = ""] mod tree { mod wire; }` in src/lib.rs loads src/wire.rs as `tree::wire`.
    repo = GitRepo.init(tmp_path / "repo")
    ref = repo.write({"src/wire.rs": _CALLER, "src/lib.rs": '#[path = ""] pub mod tree {\n    pub struct Header;\n'
                      "    impl Header { fn data(&self) {} }\n    pub mod wire;\n}\n"}).commit("one")
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [ref], project="visible",
                    check_hop=lambda graph, _ref: _assert_called(graph))
