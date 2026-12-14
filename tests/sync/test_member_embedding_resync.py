"""A type's search vector covers its members' signatures, so a resync that only adds or removes a
member -- leaving the type's own text unchanged -- must still send the type back to the embed worker
(#1007). Languages that declare members outside the type's body (Go methods, Rust `impl` blocks,
Swift extensions) are where this shows: there the type's fingerprint never moves. Each scenario
runs the real git-commit resync; types that are not touched keep their vectors.
"""

from __future__ import annotations

import pytest

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo
from auryn.core.embeddings.worker import embed_graph
from auryn.core.graph_client import GraphWriter


class FakeEmbedder:
    model_id = "fake-test-model"
    dim = 3

    def embed(self, texts):
        return [[float(len(t)), 1.0, 2.0] for t in texts]

    def embed_query(self, text):
        return [float(len(text)), 1.0, 2.0]


GO_MOD = "module example.com/w\n\ngo 1.21\n"
GO_TYPES = "package w\n\ntype Widget struct{}\n\ntype Other struct{}\n"
GO_METHOD = "package w\n\nfunc (w *Widget) Length() int { return 1 }\n"
RUST_TYPES = "pub struct Widget;\n\npub struct Other;\n"
RUST_IMPL = "use crate::types::Widget;\n\nimpl Widget {\n    pub fn length(&self) -> i32 { 1 }\n}\n"
RUST_LIB = "pub mod types;\npub mod widget_impl;\n"
SWIFT_TYPES = "struct Widget {}\n\nstruct Other {}\n"
SWIFT_EXT = "extension Widget {\n    func length() -> Int { return 1 }\n}\n"

# (base files, member file, contents of the type's file when the member moves into it)
CASES = {
    "go": ({"go.mod": GO_MOD, "types.go": GO_TYPES}, "method.go", GO_METHOD),
    "rust": ({"Cargo.toml": '[package]\nname = "w"\nversion = "0.1.0"\n', "src/lib.rs": RUST_LIB,
              "src/types.rs": RUST_TYPES}, "src/widget_impl.rs", RUST_IMPL),
    "swift": ({"Types.swift": SWIFT_TYPES}, "WidgetExt.swift", SWIFT_EXT),
}


def _vectors(writer):
    rows = writer.ro_query(
        "MATCH (t) WHERE t.name IN ['Widget', 'Other'] AND (t:Struct OR t:Class) "
        "RETURN t.name, t.embedding"
    ).result_set
    return dict(rows)


def _members(writer):
    return writer.ro_query(
        "MATCH (t {name: 'Widget'})-[:HAS_METHOD]->(m) RETURN count(m)"
    ).result_set[0][0]


@pytest.mark.parametrize("lang", sorted(CASES))
def test_member_add_and_remove_refresh_only_the_owner(lang, tmp_path, falkordb_connection):
    base, member_path, member_src = CASES[lang]
    if lang == "rust":  # the lib.rs declares the impl module from the start; start it empty
        base = {**base, member_path: ""}
    repo = GitRepo.init(tmp_path / "repo").write(base)
    cache = tmp_path / "cache"
    g = fresh_graph(falkordb_connection, f"member_{lang}")
    writer = GraphWriter(g)
    try:
        ingest_repo(writer, repo, repo.commit("types"), cache, project="members")
        embed_graph(writer, FakeEmbedder())
        before = _vectors(writer)
        assert before["Widget"] is not None and before["Other"] is not None
        assert _members(writer) == 0

        # Add a member from another file: Widget's own text is unchanged, its member list is not.
        repo.write({member_path: member_src})
        ingest_repo(writer, repo, repo.commit("add member"), cache, project="members")
        assert _members(writer) == 1
        after_add = _vectors(writer)
        assert after_add["Widget"] is None, "owner kept the vector built without the new member"
        assert after_add["Other"] == before["Other"]
        assert embed_graph(writer, FakeEmbedder()).embedded >= 1
        with_member = _vectors(writer)["Widget"]
        assert with_member is not None and with_member != before["Widget"]

        # Remove the member again (the member's file is emptied or deleted).
        if lang == "rust":
            repo.write({member_path: ""})
        else:
            repo.rm(member_path)
        ingest_repo(writer, repo, repo.commit("remove member"), cache, project="members")
        assert _members(writer) == 0
        after_remove = _vectors(writer)
        assert after_remove["Widget"] is None, "owner kept the vector listing the removed member"
        assert after_remove["Other"] == before["Other"]
        embed_graph(writer, FakeEmbedder())
        assert _vectors(writer)["Widget"] == before["Widget"]
    finally:
        drop(g)


def test_go_member_removed_from_the_types_file(tmp_path, falkordb_connection):
    """The member leaves the same file that declares the type: Widget's own source is unchanged,
    the Method node is removed by the file-local delta."""
    repo = GitRepo.init(tmp_path / "repo").write({"go.mod": GO_MOD, "types.go": GO_TYPES + GO_METHOD[10:]})
    cache = tmp_path / "cache"
    g = fresh_graph(falkordb_connection, "member_go_local")
    writer = GraphWriter(g)
    try:
        ingest_repo(writer, repo, repo.commit("v1"), cache, project="members")
        assert _members(writer) == 1
        embed_graph(writer, FakeEmbedder())
        before = _vectors(writer)

        repo.write({"types.go": GO_TYPES})
        ingest_repo(writer, repo, repo.commit("v2"), cache, project="members")
        assert _members(writer) == 0
        after = _vectors(writer)
        assert after["Widget"] is None
        assert after["Other"] == before["Other"]
    finally:
        drop(g)
