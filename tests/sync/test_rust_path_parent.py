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
    variants = "#[cfg(any())] pub enum Request {}\n#[cfg(all())] " + owner
    ambiguous = repo.write({"src/a.rs": variants + load}).commit("two parent type candidates")
    absent = repo.write({"src/a.rs": "pub struct Request;\n" + load}).commit("remove only read")
    # With no Request of its own, a's `super::Request` reads as `crate::a::Request` would: name-globally.
    expected = {first: "src/z.rs", edit: "src/z.rs", moved: "src/a.rs", gone: "src/z.rs", body: "src/z.rs",
                back: "src/a.rs"}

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

    # On ambiguous -> back the caller has no previous dependency to follow. Removing
    # the enum must restore both the type and the method edges to the surviving struct.
    refs = [first, edit, both, moved, gone, body, back, ambiguous, back, absent, back, both, first]
    reports = walk_and_assert(
        falkordb_connection, repo, tmp_path / "cache", refs,
        project="path-parent", label="Rust path parent", check_hop=check,
    )
    assert lang_report(reports[5], "rust").result.files_parsed == 1


def test_rust_path_parent_renamed_import_binds_an_added_type(tmp_path, falkordb_connection):
    # No Request exists yet: the call is a placeholder named by the type the import means
    # (`Request::read`, not `Input::read`), so adding Request elsewhere re-decides it.
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({
        "src/lib.rs": "pub mod a; pub mod z;", "src/a.rs": "pub fn other() {}\n",
        "src/z.rs": '#[path = "wire.rs"] pub mod logical;\n',
        "src/wire.rs": "use super::Request as Input; pub fn load(q: &Input) { q.read(); }\n",
    }).commit("unresolved renamed import")
    added = repo.write({
        "src/a.rs": "pub struct Request; impl Request { pub fn read(&self) {} }\n",
    }).commit("add Request in an unrelated file")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (:Function {name:'load'})-[:CALLS]->(t) RETURN t.id").result_set
        assert [r[0].rsplit("/", 1)[-1] for r in rows] == (
            ["Request::read"] if ref == first else ["a.struct.request.method.read()"])

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, added, first],
                    project="path-parent-renamed", label="Rust renamed parent import", check_hop=check)


def test_rust_path_parent_alias_gains_the_missing_method(tmp_path, falkordb_connection):
    # `Input` reaches the declaring parent's Request through an alias. Adding the methods its
    # callers miss changes no type id or edge they hold, so the misses must be recorded.
    repo = GitRepo.init(tmp_path / "repo")
    child = ("pub type Input = super::Request;\n"
             "pub fn load(q: &Input) { q.read(); }\npub fn make() { Input::new(); }\n")
    load = '#[path = "wire.rs"] pub mod logical;\n'
    first = repo.write({
        "src/lib.rs": "pub mod z;", "src/z.rs": "pub struct Request;\n" + load, "src/wire.rs": child,
    }).commit("Request has neither method")
    added = repo.write({
        "src/z.rs": "pub struct Request;\nimpl Request { pub fn read(&self) {} pub fn new() {} }\n" + load,
    }).commit("add the methods")

    def check(graph, ref):
        rows = graph.ro_query(
            "MATCH (c:Function)-[:CALLS]->(m) WHERE c.name IN ['load', 'make'] RETURN c.name, m.name "
            "ORDER BY c.name").result_set
        assert rows == ([] if ref == first else [["load", "read"], ["make", "new"]])

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, added, first],
                    project="path-parent-alias", label="Rust path parent alias", check_hop=check)


def test_path_loaded_impl_resync_moves_method_to_declaring_parent(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    owner = "pub struct T; impl T { fn read(&self) {} }\n"
    load = '#[path = "wire.rs"] mod child;\n'
    child = "use super::*; impl T { fn audit(&self) { self.read(); } }\n"
    first = repo.write({
        "src/lib.rs": "mod a; mod z;", "src/a.rs": owner, "src/z.rs": owner + load, "src/wire.rs": child,
    }).commit("z loads the impl")
    edit = repo.write({"src/wire.rs": child + "\n"}).commit("only the impl changes")
    moved = repo.write({"src/a.rs": owner + load, "src/z.rs": owner}).commit("a loads the impl")

    def check(graph, ref):
        prefix = "a" if ref == moved else "z"
        rows = graph.ro_query(
            "MATCH (src:Method {name:'audit'})-[:CALLS]->(dst:Method {name:'read'}) RETURN src.id, dst.id"
        ).result_set
        assert len(rows) == 1
        assert all(f"/module/{prefix}.struct.t.method." in item for item in rows[0])

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, edit, moved, first],
                    project="impl-parent", label="Rust impl parent", check_hop=check)


def test_path_loaded_impl_rechecks_a_shared_loaders_import(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    loader = 'use crate::t::T; #[path = "wire.rs"] mod child;'
    wire = "use super::T; impl T { fn read(&self) {} }"
    first = repo.write({
        "src/lib.rs": "mod t { pub struct T; } mod u { pub struct T; } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/a.rs": loader, "src/z.rs": loader, "src/wire.rs": wire,
    }).commit("same import")
    edit = repo.write({"src/wire.rs": wire + "\n"}).commit("both loaders seeded")
    split = repo.write({"src/z.rs": loader.replace("::t::", "::u::")}).commit("change only one import")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (m:Method {name:'read'}) RETURN m.id").result_set
        if ref == split:
            assert not rows
        else:
            assert len(rows) == 1 and rows[0][0].endswith("/module/t.struct.t.method.read()")

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, edit, split, edit, first],
                    project="impl-shared", label="Rust shared loader imports", check_hop=check)


def test_shared_impl_restored_when_only_the_imported_module_changes(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    load = 'use crate::t::T; #[path = "wire.rs"] mod child;'
    first = repo.write({
        "src/lib.rs": "mod t; #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/t.rs": "#[cfg(unix)] pub struct T; #[cfg(not(unix))] pub enum T {}",
        "src/a.rs": load, "src/z.rs": load,
        "src/wire.rs": "impl super::T { fn read(&self) {} }",
    }).commit("ambiguous type")
    unique = repo.write({"src/t.rs": "pub struct T;"}).commit("only the struct remains")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (m:Method {name:'read'}) RETURN m.id").result_set
        if ref == first:
            assert not rows
        else:
            assert len(rows) == 1 and rows[0][0].endswith("/module/t.struct.t.method.read()")

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, unique, first],
                    project="impl-recover", label="Rust shared imported type", check_hop=check)


def test_shared_impl_rechecks_ordinary_and_retargeted_loaders(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    root = "struct T; mod m { pub struct T; } mod a; mod z;"
    load = '#[path = "types.rs"] mod m; use m::T; #[path = "wire.rs"] mod child;'
    wire = "use super::*; impl T { fn read(&self) {} }"
    first = repo.write({
        "src/lib.rs": root, "src/a.rs": load, "src/z.rs": load,
        "src/types.rs": "pub struct T;", "src/other.rs": "pub struct T;", "src/wire.rs": wire,
    }).commit("two paths to the same type")
    split = repo.write({"src/z.rs": load.replace("types.rs", "other.rs")}).commit("retarget only m")
    ordinary = repo.write({"src/z.rs": load, "src/lib.rs": root + "mod wire;"}).commit("add ordinary loader")
    edit = repo.write({"src/wire.rs": wire + "\n"}).commit("seed all three declarations")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (m:Method {name:'read'}) RETURN m.id").result_set
        if ref == first:
            assert len(rows) == 1 and rows[0][0].endswith("/module/types.struct.t.method.read()")
        else:
            assert not rows

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache",
                    [first, split, first, ordinary, edit, ordinary, first],
                    project="impl-retarget", label="Rust shared loader declarations", check_hop=check)


def test_shared_impl_revisits_untouched_callers(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    load = 'use crate::t::T; #[path = "wire.rs"] mod child;'
    first = repo.write({
        "src/lib.rs": "mod t { pub struct T; } mod alt { pub struct T; } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z; mod caller;",
        "src/a.rs": load, "src/z.rs": load, "src/wire.rs": "impl super::T { pub fn read(&self) {} }",
        "src/caller.rs": "pub fn check(t: &crate::t::T) { t.read(); }",
    }).commit("caller reaches shared impl")
    split = repo.write({"src/z.rs": load.replace("::t::", "::alt::")}).commit("change only a loader import")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (:Function {name:'check'})-[:CALLS]->(m:Method) RETURN m.id").result_set
        if ref == first:
            assert len(rows) == 1 and rows[0][0].endswith("/module/t.struct.t.method.read()")
        else:
            # No stale project edge. The differential also checks the full
            # pass's unresolved placeholder and the caller's metadata.
            assert len(rows) == 1 and rows[0][0].startswith("extern://")

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, split, first],
                    project="shared-call", label="Rust shared impl caller", check_hop=check)


def test_loader_use_edition_and_manifest_only_edit(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    pkg = '[package]\nname = "editions"\nversion = "0.1.0"\n'
    load = 'mod m { pub struct T; } use m::T; #[path = "wire.rs"] mod child;'
    first = repo.write({
        "Cargo.toml": pkg + 'edition = "2015"\n',
        "src/lib.rs": "mod m { pub struct T; } #[cfg(unix)] mod a; #[cfg(not(unix))] mod z;",
        "src/a.rs": load, "src/z.rs": load, "src/wire.rs": "impl super::T { pub fn read(&self) {} }",
    }).commit("2015 root")
    edit = repo.write({"src/wire.rs": "impl super::T { pub fn read(&self) { } }"}).commit("seed the loaders")
    modern = repo.write({"Cargo.toml": pkg + 'edition = "2021"\n\n'}).commit("local modules now disagree")
    implicit = repo.write({"Cargo.toml": pkg}).commit("omitted edition defaults to 2015")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (m:Method {name:'read'}) RETURN m.id").result_set
        if ref == modern:
            assert not rows
        else:
            assert len(rows) == 1 and rows[0][0].endswith("/module/m.struct.t.method.read()")

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, edit, modern, implicit, modern, first],
                    project="shared-edition", label="Rust loader edition", check_hop=check)


def test_shared_reexport_only_change(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    load = '#[path = "shared.rs"] mod m; use m::T; #[path = "wire.rs"] mod child;'
    wire = "use super::T; impl T { pub fn read(&self) {} } pub fn check(t: &T) { t.read(); }"
    first = repo.write({
        "src/lib.rs": "mod m { pub struct T; } mod t { pub struct Real; } mod alt { pub struct Real; } mod a; mod z;",
        "src/a.rs": load, "src/z.rs": load, "src/shared.rs": "pub use crate::t::Real as T;",
        "src/wire.rs": wire, "src/unrelated.rs": "pub fn unrelated() {}",
    }).commit("shared re-export")
    edit = repo.write({"src/wire.rs": wire + "\n"}).commit("read the export from the seed")
    other = repo.write({"src/shared.rs": "pub use crate::alt::Real as T;"}).commit("retarget export only")
    gone = repo.write({"src/shared.rs": ""}).commit("remove the re-export")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (:Function {name:'check'})-[:CALLS]->(m:Method) RETURN m.id").result_set
        if ref == gone:
            assert not rows
        else:
            expected = "alt" if ref == other else "t"
            assert len(rows) == 1 and rows[0][0].endswith(f"/module/{expected}.struct.real.method.read()")

    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, edit, other, gone, first],
                              project="shared-export", label="Rust shared re-export", check_hop=check)
    assert lang_report(reports[1], "rust").result.files_parsed == 1


def test_shared_alias_retarget_without_id_change(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    load = 'type T = crate::common::Real<u8>; #[path = "wire.rs"] mod child;'
    first = repo.write({
        "src/lib.rs": "mod common { pub struct Real<P>(P); } mod a; mod z;",
        "src/a.rs": load, "src/z.rs": load,
        "src/wire.rs": "use super::T; impl T { pub fn read(&self) {} } pub fn check(t: &T) { t.read(); }",
    }).commit("alias agreement")
    split = repo.write({"src/z.rs": load.replace("u8", "u16")}).commit("change one specialization")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (:Function {name:'check'})-[:CALLS]->(m:Method) RETURN m.id").result_set
        if ref == first:
            assert len(rows) == 1 and "#impl=" in rows[0][0]
        else:
            assert not rows

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, split, first],
                    project="shared-alias", label="Rust shared alias", check_hop=check)


def test_new_package_uses_its_own_edition_on_resync(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    first = repo.write({"src/lib.rs": "fn existing() {}"}).commit("no manifest at root")
    load = 'mod m { pub struct T; } use m::T; #[path = "wire.rs"] mod child;'
    added = repo.write({
        "old/Cargo.toml": '[package]\nname = "old"\nversion = "0.1.0"\nedition = "2015"\n',
        "old/src/lib.rs": "mod m { pub struct T; } mod a; mod z;",
        "old/src/a.rs": load, "old/src/z.rs": load,
        "old/src/wire.rs": "impl super::T { pub fn read(&self) {} }",
    }).commit("add a Rust 2015 package")

    def check(graph, ref):
        rows = graph.ro_query("MATCH (m:Method {name:'read'}) RETURN m.id").result_set
        if ref == added:
            assert len(rows) == 1 and rows[0][0].endswith("/module/m.struct.t.method.read()")
        else:
            assert not rows

    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [first, added, first],
                    project="new-package", label="Rust new package edition", check_hop=check)
