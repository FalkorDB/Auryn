"""A #[path] declaration can change the parent of an unchanged Rust file."""
from ._helpers import GitRepo, lang_report, walk_and_assert


def test_rust_path_parent_resync(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    owner = "pub struct Request; impl Request { pub fn read(&self) {} }\n"
    load = '#[path = "wire.rs"] pub mod logical;\n'
    child = "use super::Request; pub fn load(q: &Request) { q.read(); }\n"
    first = repo.write({
        "src/lib.rs": "pub mod a; pub mod z;",
        "src/a.rs": owner, "src/z.rs": owner + load, "src/wire.rs": child,
    }).commit("z loads wire")
    edit = repo.write({"src/wire.rs": child + "\n"}).commit("edit only the loaded file")
    both = repo.write({"src/a.rs": owner + load}).commit("two possible parents")
    moved = repo.write({"src/z.rs": owner}).commit("only a loads wire")
    empty = "fn unrelated() -> u8 { 1 }\n" + load
    gone = repo.write({"src/a.rs": empty}).commit("remove the parent type")
    body = repo.write({"src/a.rs": empty.replace("{ 1 }", "{ 2 }")}).commit("edit an unrelated body")
    back = repo.write({"src/a.rs": owner + load}).commit("restore the parent type")
    absent = repo.write({"src/a.rs": "pub struct Request;\n" + load}).commit("remove only read")
    expected = {first: "src/z.rs", edit: "src/z.rs", moved: "src/a.rs", back: "src/a.rs"}

    def check(graph, ref):
        for rel in ("CALLS", "DEPENDS_ON"):
            rows = graph.ro_query(
                f"MATCH (:Function {{name:'load'}})-[:{rel}]->(target) "
                "MATCH (f:File)-[:DEFINES]->(target) RETURN f.path"
            ).result_set
            if ref == absent and rel == "DEPENDS_ON":
                assert rows == [["src/a.rs"]]
            else:
                assert rows == ([[expected[ref]]] if ref in expected else [])

    reports = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", [first, edit, both, moved, gone, body, back, absent, back, both, first],
        project="path-parent", label="Rust path parent", check_hop=check,
    )
    assert lang_report(reports[5], "rust").result.files_parsed == 1
