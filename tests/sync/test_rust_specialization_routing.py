"""Route Rust edits by their effect on specialized method candidates."""

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, assert_graphs_equal, drop, dump, fresh_graph, ingest_dir, lang_report, walk_and_assert


def test_rust_unrelated_edits_in_specialized_project_stay_incremental(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({
        "src/lib.rs": "pub struct Slot<T>(pub T); pub struct Other; mod specialized; mod separate;",
        "src/specialized.rs": "use crate::Slot; impl Slot<String> { pub fn read(&self) -> u8 { 1 } }",
        "src/separate.rs": "pub fn separate() -> u8 { 2 }",
        "src/ordinary.rs": "use crate::Other; impl Other { pub fn read(&self) -> u8 { 3 } }",
        "src/caller.rs": "use crate::Slot; pub fn call(slot: &Slot<String>) -> u8 { slot.read() }",
    }).commit("specialized and ordinary methods")
    separate = repo.write({"src/separate.rs": "pub fn separate() -> u8 { 4 }"}).commit("free function edit")
    ordinary = repo.write({
        "src/ordinary.rs": "use crate::Other; impl Other { pub fn read(&self) -> u8 { 5 } }",
    }).commit("same-name ordinary method body edit")

    reports = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", [first, separate, ordinary],
        project="rust-unrelated-specialization", label="unrelated edits in specialized graph",
    )
    assert [lang_report(report, "rust").result.files_parsed for report in reports] == [5, 1, 1]


def test_rust_ordinary_sibling_can_change_specialized_call_candidates(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({
        "src/lib.rs": "pub struct Slot<T>(pub T); pub trait Read { fn read(&self) -> u8; }",
        "src/specialized.rs": (
            "use crate::{Slot, Read}; impl Read for Slot<String> { fn read(&self) -> u8 { 1 } }"
        ),
        "src/ordinary.rs": "// No inherent method yet.",
        "src/caller.rs": "use crate::{Read, Slot}; pub fn call(slot: &Slot<String>) -> u8 { slot.read() }",
    }).commit("only a specialized candidate")
    second = repo.write({
        "src/ordinary.rs": "use crate::Slot; impl<T> Slot<T> { pub fn read(&self) -> u8 { 2 } }",
    }).commit("add an unspecialized sibling")

    reports = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", [first, second, first],
        project="rust-unspecialized-sibling", label="ordinary sibling of specialized method",
    )
    assert [lang_report(report, "rust").result.files_parsed for report in reports] == [4, 4, 4]


def test_rust_working_tree_recovers_caller_after_removing_dirty_specialization(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    repo.write({
        "src/lib.rs": "pub struct Slot<T>(pub T); pub trait Read { fn read(&self) -> u8; }",
        "src/ordinary.rs": "use crate::Slot; impl<T> Slot<T> { pub fn read(&self) -> u8 { 1 } }",
        "src/caller.rs": "use crate::Slot; pub fn call(slot: &Slot<u8>) -> u8 { slot.read() }",
    }).commit("one unspecialized method")
    graph = fresh_graph(falkordb_connection, "rust_dirty_impl")
    try:
        ingest_dir(GraphWriter(graph), repo.root, project="rust-dirty-impl")
        clean_graph = dump(graph)
        path = "src/specialized.rs"
        repo.write({path: "use crate::{Read, Slot}; impl Read for Slot<String> { fn read(&self) -> u8 { 2 } }"})
        ingest_dir(GraphWriter(graph), repo.root, project="rust-dirty-impl")
        assert graph.ro_query("MATCH (m:Method) WHERE m.id CONTAINS '#impl=' RETURN count(m)").result_set == [[1]]
        (repo.root / path).unlink()
        report = ingest_dir(GraphWriter(graph), repo.root, project="rust-dirty-impl")
        assert lang_report(report, "rust").result.files_parsed == 3
        assert_graphs_equal(clean_graph, dump(graph), "remove previously ingested, untracked specialization")
    finally:
        drop(graph)


def test_rust_reordered_cfg_alternatives_can_change_specialized_candidates(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    path = "src/byte.rs"
    active = "pub fn project_metric(&self) -> u8 { 2 }"
    inactive = "#[cfg(any())] pub fn project_metric() -> u8 { 8 }"
    first = repo.write({
        "src/lib.rs": "pub struct Slot<T>(pub T); mod byte; mod boolean; mod caller;",
        "src/boolean.rs": "use crate::Slot; impl Slot<bool> { pub fn project_metric(&self) -> u8 { 3 } }",
        "src/caller.rs": (
            "use crate::Slot; pub fn call(slot: Slot<bool>) -> u8 { let actual = slot; actual.project_metric() }"
        ),
        path: f"use crate::Slot; impl Slot<u8> {{ {inactive} {active} }}",
    }).commit("inactive associated function first")
    second = repo.write({
        path: f"use crate::Slot; impl Slot<u8> {{ {active} {inactive} }}",
    }).commit("active receiver method first")

    reports = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", [first, second, first],
        project="rust-reordered-specialization", label="same-ID specialized cfg alternatives",
    )
    assert [lang_report(report, "rust").result.files_parsed for report in reports] == [4, 4, 4]
