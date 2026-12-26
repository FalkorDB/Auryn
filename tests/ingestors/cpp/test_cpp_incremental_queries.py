"""Unit tests for C++ incremental query scoping and cross-project relinking (no FalkorDB)."""

from __future__ import annotations

from types import SimpleNamespace

from auryn.ingestors.cpp import incremental
from auryn.ingestors.cpp.file_parser import parse_source
from auryn.ingestors.cpp.ids import project_id


class _FakeWriter:
    """Minimal GraphWriter stub dispatching recorded query handlers and validating id ranges."""

    def __init__(self, handler):
        self.handler = handler
        self.queries: list[tuple[str, dict]] = []

    def ro_query(self, cypher: str, params: dict | None = None):
        p = dict(params or {})
        self.queries.append((cypher, p))
        return SimpleNamespace(result_set=self.handler(cypher, p))


def test_file_range_excludes_dotted_and_prefixed_siblings():
    lo, hi = incremental._file_range(project_id("app"))
    assert lo <= "cpp://app/file/a.cc" < hi
    assert lo <= "cpp://app/file/sub/b.hpp" < hi
    for other in (
        "cpp://app.copy/file/a.cc",
        "cpp://app.class/file/a.cc",
        "cpp://app2/file/a.cc",
        "cpp://app/namespace/ns",
        "cpp://app.class.foo",
    ):
        assert not (lo <= other < hi), f"{other} must not fall inside {lo}..{hi}"


def test_displaced_queries_never_read_dotted_sibling_project():
    app_id = project_id("app")
    app_file = "cpp://app/file/app.cc"
    copy_file = "cpp://app.copy/file/copy.cc"
    app_global_rival = "cpp://app.class.rival"
    copy_global_rival = "cpp://app.copy.class.rival"

    seen_rival_ids: list[str] = []

    def handle(cypher: str, params: dict):
        # No query may ever use the old `proj_id + "." .. proj_id + "/\uffff"` range.
        assert params.get("lo") != app_id + "."
        if "WHERE t.name IN $names" in cypher and cypher.endswith("RETURN DISTINCT t.id"):
            # Simulate BOTH `app` and `app.copy` having a class named Rival; the query's File range
            # must select only `app`'s Rival, never `app.copy`'s.
            candidates = [
                (app_file, app_global_rival),
                (copy_file, copy_global_rival),
            ]
            return [[tid] for fid, tid in candidates if params["flo"] <= fid < params["fhi"]]
        if "MATCH (t:Entity) WHERE t.id IN $ids MATCH (x)-[:DEPENDS_ON|EXTENDS]->(t)" in cypher:
            seen_rival_ids.extend(params["ids"])
            return []
        if "MATCH (f:File)-[:DEFINES|DECLARES]->(t)" in cypher and "RETURN DISTINCT f.id" in cypher:
            candidates = [
                (app_file, app_global_rival),
                (copy_file, copy_global_rival),
            ]
            return [[fid] for fid, tid in candidates if params["flo"] <= fid < params["fhi"]]
        if "MATCH (f:File)-[:DEFINES]->(m:Method), (t)-[:HAS_METHOD]->(m)" in cypher:
            candidates = [app_file, copy_file]
            return [[fid] for fid in candidates if params["flo"] <= fid < params["fhi"]]
        return []

    writer = _FakeWriter(handle)
    raws = [parse_source(b"namespace ns { class Rival {}; }\nvoid Rival::m() {}\n", "new.cc")]
    files = incremental._cpp_displaced_emit_files(writer, app_id, raws)

    assert app_file in files
    assert copy_file not in files
    assert seen_rival_ids == [app_global_rival]


def test_rebinding_pulls_callers_linked_to_another_project():
    proj_a = project_id("proj_a")
    caller_file = "cpp://proj_a/file/caller.cc"
    proto_file = "cpp://proj_a/file/proto.hpp"
    other_caller = "cpp://proj_b/file/b_caller.cc"

    def handle(cypher: str, params: dict):
        if "MATCH (g:Function) WHERE g.name IN $names" in cypher and "[:CALLS]" in cypher:
            # `f` in proj_b (already absorbed from extern://cpp/f) called by proj_a/caller.cc & proj_b
            rows = [
                ("cpp://proj_b.func.f()", caller_file),
                ("cpp://proj_b.func.f()", other_caller),
            ]
            return [[gid, fid] for gid, fid in rows if params["flo"] <= fid < params["fhi"]]
        if "MATCH (g:Function) WHERE g.name IN $names" in cypher and "[:DECLARES]" in cypher:
            # `proto_fn` declared in proj_a/proto.hpp, previously absorbed onto proj_b.func.proto_fn()
            rows = [
                ("cpp://proj_b.func.proto_fn()", proto_file),
                ("cpp://proj_b.func.proto_fn()", other_caller),
            ]
            return [[gid, fid] for gid, fid in rows if params["flo"] <= fid < params["fhi"]]
        return []

    writer = _FakeWriter(handle)
    raws = [parse_source(b"int f() { return 10; }\nvoid proto_fn() {}\n", "defs.cc")]
    pulled = incremental._rebinding_caller_files(writer, proj_a, raws)

    assert pulled == {caller_file, proto_file}


def test_type_placeholder_callers_include_cross_project_absorbed_functions():
    proj_a = project_id("proj_a")
    caller_file = "cpp://proj_a/file/caller.cc"
    other_caller = "cpp://proj_b/file/b_caller.cc"

    def handle(cypher: str, params: dict):
        if "WHERE p.linkage_key IN $keys" in cypher:
            return []
        if "WHERE p.linkage_key >= r[0] AND p.linkage_key < r[1]" in cypher:
            # `Foo::create` absorbed into proj_b's namespace Foo function (not resolved=false)
            for lo, hi in params["ranges"]:
                if lo <= "extern://cpp/Foo::create" < hi:
                    return [["cpp://proj_b/namespace/foo.func.create()"]]
            return []
        if "MATCH (p:Function) WHERE p.id IN $ids MATCH (x)-[:CALLS]->(p)" in cypher:
            rows = [
                ("cpp://proj_b/namespace/foo.func.create()", caller_file),
                ("cpp://proj_b/namespace/foo.func.create()", other_caller),
            ]
            return [[fid] for pid, fid in rows if pid in params["ids"] and params["flo"] <= fid < params["fhi"]]
        return []

    writer = _FakeWriter(handle)
    raws = [parse_source(b"class Foo { public: static int create(); };\n", "foo.hpp")]
    pulled = incremental._type_placeholder_caller_files(writer, proj_a, raws)

    assert pulled == {caller_file}
