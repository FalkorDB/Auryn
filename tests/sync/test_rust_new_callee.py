"""An untouched Rust caller is re-resolved when what it calls first appears in another file.

Such a call left no edge and no placeholder, so nothing pointed the resync back at its caller: the
caller has to record the name it looked for (core RESOLUTION_REFS)."""

import pytest

from ._helpers import GitRepo, lang_report, walk_and_assert

_OTHER = """pub struct Bag;
impl Bag { pub fn items(&self) -> Vec<u8> { todo!() } pub fn known(&self) {} }
pub struct Far;
impl Far { pub fn put(&self) {} }
"""
_BAG = "use crate::other::Bag;\n"
_CASES = {
    "unknown receiver": ("pub fn h(b: &crate::other::Bag) { for x in b.items() { x.frob(); } }\n",
                         "pub struct S; impl S { pub fn frob(&self) {} }\n", "frob"),
    # `put` exists, on another type: the ref has to name the owner too
    "typed receiver": (_BAG + "pub fn h(b: &Bag) { b.put(); }\n", _BAG + "impl Bag { pub fn put(&self) {} }\n", "put"),
    "type path": (_BAG + "pub fn h() { Bag::frob(); }\n", _BAG + "impl Bag { pub fn frob() {} }\n", "frob"),
    "self": (_BAG + "impl Bag { pub fn h(&self) { self.frob(); } }\n", _BAG + "impl Bag { pub fn frob(&self) {} }\n", "frob"),
    "Self path": (_BAG + "impl Bag { pub fn h() { Self::frob(); } }\n", _BAG + "impl Bag { pub fn frob() {} }\n", "frob"),
    "bare function": ("use crate::late::fresh;\npub fn h() { fresh(); }\n", "pub fn fresh() {}\n", "fresh"),
}


@pytest.mark.parametrize("case", _CASES)
def test_an_untouched_caller_binds_a_callee_added_elsewhere(case, tmp_path, falkordb_connection):
    caller, late, name = _CASES[case]
    repo = GitRepo.init(tmp_path / "repo")
    without = repo.write({
        "src/lib.rs": "pub mod caller; pub mod other; pub mod late;\n", "src/caller.rs": caller,
        "src/other.rs": _OTHER, "src/late.rs": "pub fn unrelated() {}\n",
    }).commit("the callee doesn't exist")
    added = repo.write({"src/late.rs": "pub fn unrelated() {}\n" + late}).commit("add it in another file")

    def check(graph, ref):
        rows = graph.ro_query(
            "MATCH ({name: 'h'})-[:CALLS]->(t) MATCH (f:File)-[:DEFINES]->(t) WHERE t.name = $name RETURN f.path",
            {"name": name}).result_set
        assert rows == ([["src/late.rs"]] if ref == added else [])

    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [without, added, without, added],
                              project="new-callee", label=f"Rust {case}", check_hop=check)
    assert all(lang_report(r, "rust").result.files_cached for r in reports[1:])  # every later hop is incremental


def test_a_std_named_call_records_no_ref(tmp_path, falkordb_connection):
    # `x.len()` on an unknown receiver may be std's, so it stays unresolved whatever the project defines:
    # a ref for it would only differ between a caller read before and after the project's own `len` came.
    repo = GitRepo.init(tmp_path / "repo")
    without = repo.write({
        "src/lib.rs": "pub mod bag;\npub fn h() { for x in all() { x.len(); x.trim().frob(); } }\n",
        "src/bag.rs": "pub struct Bag;\n"}).commit("only std has len")
    added = repo.write({"src/bag.rs": "pub struct Bag;\nimpl Bag { pub fn len(&self) {} }\n"}).commit("Bag::len")

    def check(graph, _ref):
        refs = graph.ro_query("MATCH (f:Function {name: 'h'}) RETURN f._resolution_refs").result_set[0][0]
        assert "*::frob" in refs and not {"*::len", "*::trim"} & set(refs)

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [without, added, without], project="std",
                    check_hop=check)


def test_an_untouched_caller_binds_a_method_added_to_a_trait(tmp_path, falkordb_connection):
    # The first `frob` is a default method of an existing trait, in a file the caller doesn't touch.
    repo = GitRepo.init(tmp_path / "repo")
    trait = "pub trait Bag {{ fn known(&self) {{}}{} }}\n"
    without = repo.write({
        "src/lib.rs": "pub mod caller; pub mod late;\n",
        "src/caller.rs": "use crate::late::Bag;\npub fn h(b: &dyn Bag) { b.frob(); }\n",
        "src/late.rs": trait.format(""),
    }).commit("Bag has no frob")
    added = repo.write({"src/late.rs": trait.format(" fn frob(&self) {}")}).commit("Bag::frob")

    def check(graph, ref):
        rows = graph.ro_query("MATCH ({name: 'h'})-[:CALLS]->(t {name: 'frob'}) RETURN count(t)").result_set
        assert rows == [[1 if ref == added else 0]]

    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [without, added, without, added],
                              project="trait-callee", label="Rust trait method", check_hop=check)
    assert all(lang_report(r, "rust").result.files_cached for r in reports[1:])
