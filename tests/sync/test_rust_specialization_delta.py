"""Parity when impl specialization makes an unchanged Rust call ambiguous."""
import pytest

from ._helpers import GitRepo, lang_report, walk_and_assert


@pytest.mark.parametrize("target", ["Slot<String>", "TextSlot"])
def test_rust_specialization_add_remove_and_docs_match_full(tmp_path, falkordb_connection, target):
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({
        "src/lib.rs": (
            "pub struct Slot<T>(pub T); "
            "pub trait Read { fn read(&self) -> u8; } "
            "mod left; mod right; mod caller;"
        ) + (" pub type TextSlot = Slot<String>;" if target == "TextSlot" else ""),
        "src/left.rs": "use crate::Slot; impl<T> Slot<T> { pub fn read(&self) -> u8 { 1 } }",
        "src/right.rs": "// The new specialization is introduced here.",
        "src/caller.rs": "use crate::Slot; pub fn call(slot: &Slot<u8>) -> u8 { slot.read() }",
    }).commit("one unspecialized method")
    second = repo.write({
        "src/right.rs": f"use crate::Read; impl Read for crate::{target} {{ fn read(&self) -> u8 {{ 2 }} }}",
    }).commit("a second, specialized method in another file")
    docs = repo.write({"README.md": "# Docs only"}).commit("no Rust source changes")
    third = repo.write({"src/right.rs": "// The specialization was removed."}).commit("one method again")

    def check_read_targets(graph, ref):
        methods = graph.ro_query(
            "MATCH (f:File)-[:DEFINES]->(m:Method {name:'read'}) "
            "WHERE f.path IN ['src/left.rs', 'src/right.rs'] RETURN f.path, m.id"
        ).result_set
        calls = graph.ro_query(
            "MATCH (:Function {name:'call'})-[:CALLS]->(m:Method {name:'read'}) "
            "MATCH (f:File)-[:DEFINES]->(m) RETURN f.path, m.id"
        ).result_set
        if ref in (second, docs):
            assert sorted(path for path, _ in methods) == ["src/left.rs", "src/right.rs"]
            assert len({method_id for _, method_id in methods}) == 2
            assert calls == []  # fast resolution abstains while both candidates exist
        else:
            assert [path for path, _ in methods] == ["src/left.rs"]
            assert calls == methods

    reports = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", [first, second, docs, third],
        project="rust-specialization", label="rust specialization", check_hop=check_read_targets,
    )
    files_parsed = [lang_report(report, "rust").result.files_parsed for report in reports]
    assert files_parsed == [4, 2, 0, 2]  # right.rs and the caller it re-decides


def test_rust_impl_edit_with_unspecialized_alias_stays_incremental(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({
        "src/lib.rs": "pub struct Slot; pub type OrdinarySlot = Slot; mod measure; mod unrelated;",
        "src/measure.rs": "use crate::Slot; impl Slot { pub fn measure(&self) -> u8 { 1 } }",
        "src/unrelated.rs": "pub fn separate() {}",
    }).commit("plain impl and alias")
    second = repo.write({
        "src/measure.rs": "use crate::Slot; impl Slot { pub fn measure(&self) -> u8 { 2 } }",
    }).commit("edit the impl body")

    _, updated = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", [first, second],
        project="rust-ordinary-impl", label="ordinary impl",
    )
    assert lang_report(updated, "rust").result.files_parsed == 1
