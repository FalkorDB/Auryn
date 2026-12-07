

def test_resolution_ref_caller_files_matches_keys_and_prefixes_through_the_id_index(graph):
    # The shared resync bookkeeping lookup: exact keys and `STARTS WITH` prefixes over a callable's
    # hidden refs, scoped by the DEFINING FILE's id range (a callable id may sit outside `proj/`), via the
    # Entity.id range index (not an all-node scan).
    from auryn.core.graph_client import GraphWriter
    from auryn.core.incremental_scoped import RESOLUTION_REFS, resolution_ref_caller_files

    writer = GraphWriter(graph)
    writer._ensure_shared_node_index()
    graph.query(
        f"CREATE (:File:Entity {{id:'p/file/a'}})-[:DEFINES]->(:Function:Entity {{id:'p.class.a', {RESOLUTION_REFS}:['Foo#m']}}), "
        f"(:File:Entity {{id:'p/file/b'}})-[:DEFINES]->(:Method:Entity {{id:'p/m/b', {RESOLUTION_REFS}:['Bar#x']}}), "
        f"(:File:Entity {{id:'q/file/c'}})-[:DEFINES]->(:Function:Entity {{id:'q/fn/c', {RESOLUTION_REFS}:['Foo#m']}})")
    assert resolution_ref_caller_files(writer, "p", keys=["Foo#m"]) == {"p/file/a"}
    assert resolution_ref_caller_files(writer, "p", prefixes=["Bar#"]) == {"p/file/b"}
    assert resolution_ref_caller_files(writer, "p", prefixes=["Bar#"], labels=("Function",)) == set()
    assert resolution_ref_caller_files(writer, "p", keys=["Foo#m"], labels=()) == set()
    assert resolution_ref_caller_files(writer, "p") == set()
    plan = "\n".join(graph.explain(
        "MATCH (f:Entity) WHERE f.id >= 'p/file/' AND f.id < 'p/file0' AND f:File RETURN f"))
    assert "Index Scan" in plan, plan
