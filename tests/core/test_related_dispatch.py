"""`related(direction="in", edge_types=["CALLS"])` crosses interface / base-class dispatch: a call written
against `IFileService.readFile` runs `FileService.readFile`, so its caller is a caller of the concrete method."""

from __future__ import annotations

from auryn.core import graph_queries as gq


def _seed(graph) -> None:
    graph.query(
        "CREATE (i:Interface {id: 'I', name: 'IStore'}), "
        "(im:Method {id: 'I.read', name: 'read'}), (i)-[:HAS_METHOD]->(im), "
        "(c:Class {id: 'C', name: 'Store'}), (c)-[:IMPLEMENTS]->(i), "
        "(cm:Method {id: 'C.read', name: 'read'}), (c)-[:HAS_METHOD]->(cm), "
        "(other:Method {id: 'C.write', name: 'write'}), (c)-[:HAS_METHOD]->(other), "
        "(direct:Function {id: 'direct', name: 'direct'}), (direct)-[:CALLS]->(cm), "
        "(viaI:Function {id: 'viaI', name: 'viaI'}), (viaI)-[:CALLS]->(im), "
        "(top:Function {id: 'top', name: 'top'}), (top)-[:CALLS]->(viaI), "
        "(w:Function {id: 'w', name: 'w'}), (w)-[:CALLS]->(other)"
    )


def test_callers_include_calls_made_through_the_interface(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=1)
    got = {r["id"]: r.get("via_dispatch", False) for r in out["related"]}
    assert got == {"direct": False, "viaI": True}  # not `w`: it calls a different method


def test_the_interface_hop_does_not_use_up_a_level(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=2)
    assert {r["id"] for r in out["related"]} == {"direct", "viaI", "top"}


def test_a_base_class_method_counts_like_an_interface_method(graph):
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (bm:Method {id: 'B.run', name: 'run'}), (b)-[:HAS_METHOD]->(bm), "
        "(s:Class {id: 'S', name: 'Sub'}), (s)-[:EXTENDS]->(b), "
        "(sm:Method {id: 'S.run', name: 'run'}), (s)-[:HAS_METHOD]->(sm), "
        "(x:Function {id: 'x', name: 'x'}), (x)-[:CALLS]->(bm)"
    )
    out = gq.related(graph, "S.run", "in", ["CALLS"])
    assert [(r["id"], r.get("via_dispatch")) for r in out["related"]] == [("x", True)]


def test_a_constructor_is_not_dispatched(graph):
    # Every subclass constructor calls the base constructor (`super()`); a caller of the base constructor
    # does not reach a subclass constructor, so those callers must not leak in.
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (bc:Method {id: 'B.ctor', name: 'constructor', kind: 'CONSTRUCTOR'}), "
        "(b)-[:HAS_METHOD]->(bc), (s:Class {id: 'S', name: 'Sub'}), (s)-[:EXTENDS]->(b), "
        "(sc:Method {id: 'S.ctor', name: 'constructor', kind: 'CONSTRUCTOR'}), (s)-[:HAS_METHOD]->(sc), "
        "(sc)-[:CALLS]->(bc), (o:Class {id: 'O', name: 'Other'}), (o)-[:EXTENDS]->(b), "
        "(oc:Method {id: 'O.ctor', name: 'constructor', kind: 'CONSTRUCTOR'}), (o)-[:HAS_METHOD]->(oc), "
        "(oc)-[:CALLS]->(bc), (z:Function {id: 'z', name: 'z'}), (z)-[:CALLS]->(bc), "
        "(mk:Function {id: 'mk', name: 'mk'}), (mk)-[:CALLS]->(sc)"
    )
    out = gq.related(graph, "S.ctor", "in", ["CALLS"], max_depth=2)
    assert {r["id"] for r in out["related"]} == {"mk"}  # not O.ctor or z (they call Base's constructor)


def test_a_method_level_implements_edge_is_followed(graph):
    # The Go deep pass writes a concrete -> interface method IMPLEMENTS edge (no type-level one).
    graph.query(
        "CREATE (im:Method {id: 'I.m', name: 'M'}), (cm:Method {id: 'T.m', name: 'M'}), "
        "(cm)-[:IMPLEMENTS]->(im), (f:Function {id: 'f', name: 'f'}), (f)-[:CALLS]->(im)"
    )
    out = gq.related(graph, "T.m", "in", ["CALLS"])
    assert [r["id"] for r in out["related"]] == ["f"]


def test_other_traversals_are_unchanged(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS", "REFERENCES"])
    assert {r["id"] for r in out["related"]} == {"direct"}


def test_limit_truncates(graph):
    _seed(graph)
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=2, limit=1)
    assert out["total"] == 1 and out["truncated"] is True


def test_a_recursive_function_is_its_own_caller(graph):
    # Review (#996): seeding `visited` with the center dropped f->f (and crashed on a cycle); main returns it.
    graph.query("CREATE (f:Function {id: 'f', name: 'f'}), (g:Function {id: 'g', name: 'g'}), "
                "(f)-[:CALLS]->(f), (g)-[:CALLS]->(f)")
    out = gq.related(graph, "f", "in", ["CALLS"])
    assert {r["id"]: r.get("via_dispatch", False) for r in out["related"]} == {"f": False, "g": False}


def test_a_sibling_overrides_super_call_is_not_a_caller(graph):
    # S1.dispose and S2.dispose both call Base.dispose (`super.dispose()`); that call cannot reach S1's
    # override, so S2.dispose is no caller of S1.dispose. A plain function calling Base.dispose is.
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (bm:Method {id: 'B.d', name: 'dispose'}), (b)-[:HAS_METHOD]->(bm), "
        "(s1:Class {id: 'S1', name: 'S1'}), (s1)-[:EXTENDS]->(b), (m1:Method {id: 'S1.d', name: 'dispose'}), "
        "(s1)-[:HAS_METHOD]->(m1), (m1)-[:CALLS]->(bm), "
        "(s2:Class {id: 'S2', name: 'S2'}), (s2)-[:EXTENDS]->(b), (m2:Method {id: 'S2.d', name: 'dispose'}), "
        "(s2)-[:HAS_METHOD]->(m2), (m2)-[:CALLS]->(bm), "
        "(u:Function {id: 'u', name: 'u'}), (u)-[:CALLS]->(bm)"
    )
    out = gq.related(graph, "S1.d", "in", ["CALLS"])
    assert {r["id"] for r in out["related"]} == {"u"}


def test_a_same_named_method_of_an_unrelated_type_is_a_caller(graph):
    # Helper.dispose / Composite.dispose(child: Base) calling `child.dispose()` delegate, they don't
    # `super`-call: their type does not extend Base, so they reach S1's override like any caller.
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (bm:Method {id: 'B.d', name: 'dispose'}), (b)-[:HAS_METHOD]->(bm), "
        "(s1:Class {id: 'S1', name: 'S1'}), (s1)-[:EXTENDS]->(b), (m1:Method {id: 'S1.d', name: 'dispose'}), "
        "(s1)-[:HAS_METHOD]->(m1), "
        "(h:Class {id: 'H', name: 'Helper'}), (hm:Method {id: 'H.d', name: 'dispose'}), (h)-[:HAS_METHOD]->(hm), "
        "(hm)-[:CALLS]->(bm), (top:Function {id: 'top', name: 'top'}), (top)-[:CALLS]->(hm)"
    )
    out = gq.related(graph, "S1.d", "in", ["CALLS"], max_depth=2)
    assert {r["id"]: r.get("via_dispatch") for r in out["related"]} == {"H.d": True, "top": True}


def test_sibling_super_calls_do_not_use_up_the_limit(graph):
    # Five sibling overrides super-call Base.dispose; with limit=2 they must not fill the capped read and
    # hide the one real caller.
    q = ["CREATE (b:Class {id: 'B', name: 'Base'}), (bm:Method {id: 'B.d', name: 'dispose'}), (b)-[:HAS_METHOD]->(bm), "
         "(s0:Class {id: 'S0', name: 'S0'}), (s0)-[:EXTENDS]->(b), (m0:Method {id: 'S0.d', name: 'dispose'}), "
         "(s0)-[:HAS_METHOD]->(m0), (u:Function {id: 'u', name: 'u'}), (u)-[:CALLS]->(bm)"]
    q += [f", (s{i}:Class {{id: 'S{i}', name: 'S{i}'}}), (s{i})-[:EXTENDS]->(b), "
          f"(m{i}:Method {{id: 'S{i}.d', name: 'dispose'}}), (s{i})-[:HAS_METHOD]->(m{i}), (m{i})-[:CALLS]->(bm)"
          for i in range(1, 6)]
    graph.query("".join(q))
    out = gq.related(graph, "S0.d", "in", ["CALLS"], limit=2)
    assert [r["id"] for r in out["related"]] == ["u"]
    assert out["truncated"] is False


def test_an_interface_caller_of_the_same_name_is_kept(graph):
    # A composite's `dispose` calling `child.dispose()` through the interface does reach the override.
    _seed(graph)
    graph.query("CREATE (k:Class {id: 'K', name: 'Composite'}), (km:Method {id: 'K.read', name: 'read'}), "
                "(k)-[:HAS_METHOD]->(km) WITH km MATCH (im:Method {id: 'I.read'}) CREATE (km)-[:CALLS]->(im)")
    out = gq.related(graph, "C.read", "in", ["CALLS"])
    assert {r["id"] for r in out["related"]} == {"direct", "viaI", "K.read"}


def test_an_overloaded_base_method_dispatches_by_parameter_count(graph):
    graph.query(
        "CREATE (i:Interface {id: 'I', name: 'I'}), "
        "(r1:Method {id: 'I.read1', name: 'read'}), (i)-[:HAS_METHOD]->(r1), (r1)-[:HAS_PARAMETER]->(:Parameter {id: 'p1'}), "
        "(r2:Method {id: 'I.read2', name: 'read'}), (i)-[:HAS_METHOD]->(r2), "
        "(r2)-[:HAS_PARAMETER]->(:Parameter {id: 'p2'}), (r2)-[:HAS_PARAMETER]->(:Parameter {id: 'p3'}), "
        "(c:Class {id: 'C', name: 'C'}), (c)-[:IMPLEMENTS]->(i), "
        "(cm:Method {id: 'C.read1', name: 'read'}), (c)-[:HAS_METHOD]->(cm), (cm)-[:HAS_PARAMETER]->(:Parameter {id: 'p4'}), "
        "(a:Function {id: 'a', name: 'a'}), (a)-[:CALLS]->(r1), (b:Function {id: 'b', name: 'b'}), (b)-[:CALLS]->(r2)"
    )
    out = gq.related(graph, "C.read1", "in", ["CALLS"])
    assert {r["id"] for r in out["related"]} == {"a"}  # not b: it calls the two-parameter overload


def test_php_swift_and_ruby_constructors_are_not_dispatched(graph):
    # As their ingestors write them: PHP `__construct` kind CONSTRUCTOR, Swift `init` kind INITIALIZER,
    # Ruby `initialize` with no constructor kind (matched by name, on Ruby ids only).
    for ctor, kind, scheme in (("__construct", "CONSTRUCTOR", "php://p/"), ("init", "INITIALIZER", "swift://p/"),
                               ("initialize", "METHOD", "ruby://p/")):
        graph.query(
            f"CREATE (b:Class {{id: '{scheme}B', name: 'Base'}}), "
            f"(bc:Method {{id: '{scheme}B.{ctor}', name: '{ctor}', kind: '{kind}'}}), "
            f"(b)-[:HAS_METHOD]->(bc), (s:Class {{id: '{scheme}S', name: 'Sub'}}), (s)-[:EXTENDS]->(b), "
            f"(sc:Method {{id: '{scheme}S.{ctor}', name: '{ctor}', kind: '{kind}'}}), (s)-[:HAS_METHOD]->(sc), "
            f"(x:Function {{id: '{scheme}x', name: 'x'}}), (x)-[:CALLS]->(bc)"
        )
        assert gq.related(graph, f"{scheme}S.{ctor}", "in", ["CALLS"])["related"] == []


def test_ordinary_init_and_initialize_methods_dispatch(graph):
    # A TS `initialize()` / `init()` override is an ordinary METHOD: a call through the base reaches it.
    for name in ("init", "initialize"):
        graph.query(
            f"CREATE (b:Class {{id: 'ts://p/B{name}', name: 'Base'}}), "
            f"(bm:Method {{id: 'ts://p/B.{name}', name: '{name}', kind: 'METHOD'}}), (b)-[:HAS_METHOD]->(bm), "
            f"(s:Class {{id: 'ts://p/S{name}', name: 'Sub'}}), (s)-[:EXTENDS]->(b), "
            f"(sm:Method {{id: 'ts://p/S.{name}', name: '{name}', kind: 'METHOD'}}), (s)-[:HAS_METHOD]->(sm), "
            f"(x:Function {{id: 'ts://p/x{name}', name: 'x'}}), (x)-[:CALLS]->(bm)"
        )
        out = gq.related(graph, f"ts://p/S.{name}", "in", ["CALLS"])
        assert [(r["id"], r.get("via_dispatch")) for r in out["related"]] == [(f"ts://p/x{name}", True)]


def test_direct_callers_win_the_limit(graph):
    # One direct caller and many interface callers: a small limit keeps the direct one.
    _seed(graph)
    graph.query("MATCH (im:Method {id: 'I.read'}) UNWIND range(1, 50) AS i "
                "CREATE (:Function {id: 'v' + toString(i), name: 'a' + toString(i)})-[:CALLS]->(im)")
    out = gq.related(graph, "C.read", "in", ["CALLS"], limit=3)
    assert out["truncated"] is True and len(out["related"]) == 3
    assert {r["id"]: r.get("via_dispatch", False) for r in out["related"]}["direct"] is False


def test_dispatch_only_reach_is_flagged_at_every_level_and_a_direct_path_clears_it(graph):
    # top -> viaI -> I.read (dispatch only): top is flagged too. both -> I.read and both -> direct -> C.read:
    # `both` has a direct path (at depth 2), so it is not flagged.
    _seed(graph)
    graph.query("MATCH (im:Method {id: 'I.read'}), (d:Function {id: 'direct'}) "
                "CREATE (b:Function {id: 'both', name: 'both'}), (b)-[:CALLS]->(im), (b)-[:CALLS]->(d)")
    out = gq.related(graph, "C.read", "in", ["CALLS"], max_depth=2)
    got = {r["id"]: r.get("via_dispatch", False) for r in out["related"]}
    assert got == {"direct": False, "viaI": True, "top": True, "both": False}


def test_a_constructor_marked_by_kind_is_not_dispatched_whatever_its_name(graph):
    # Java/C++: `Derived`'s constructor is named `Derived`; a base may hold an ordinary method of that
    # name. Neither side of that pair dispatches to the other.
    graph.query(
        "CREATE (b:Class {id: 'B', name: 'Base'}), (s:Class {id: 'S', name: 'Derived'}), (s)-[:EXTENDS]->(b), "
        "(bm:Method {id: 'B.Derived', name: 'Derived', kind: 'METHOD'}), (b)-[:HAS_METHOD]->(bm), "
        "(sc:Method {id: 'S.Derived', name: 'Derived', kind: 'CONSTRUCTOR'}), (s)-[:HAS_METHOD]->(sc), "
        "(bc:Method {id: 'B.Base', name: 'Base', kind: 'CONSTRUCTOR'}), (b)-[:HAS_METHOD]->(bc), "
        "(sm:Method {id: 'S.Base', name: 'Base', kind: 'METHOD'}), (s)-[:HAS_METHOD]->(sm), "
        "(x:Function {id: 'x', name: 'x'}), (x)-[:CALLS]->(bm), "
        "(y:Function {id: 'y', name: 'y'}), (y)-[:CALLS]->(bc)"
    )
    assert gq.related(graph, "S.Derived", "in", ["CALLS"])["related"] == []  # not x: Base.Derived is a method
    assert gq.related(graph, "S.Base", "in", ["CALLS"])["related"] == []  # not y: Base.Base is the constructor


def _seed_lone_base_of_other_arity(graph, scheme: str) -> None:
    # Base has one `read(int)`; the subclass declares `read(String, int)`.
    graph.query(
        f"CREATE (b:Class {{id: '{scheme}B', name: 'Base'}}), (s:Class {{id: '{scheme}S', name: 'Sub'}}), "
        f"(s)-[:EXTENDS]->(b), "
        f"(bm:Method {{id: '{scheme}B.read', name: 'read'}}), (b)-[:HAS_METHOD]->(bm), "
        f"(bm)-[:HAS_PARAMETER]->(:Parameter {{id: '{scheme}p1'}}), "
        f"(sm:Method {{id: '{scheme}S.read', name: 'read'}}), (s)-[:HAS_METHOD]->(sm), "
        f"(sm)-[:HAS_PARAMETER]->(:Parameter {{id: '{scheme}p2'}}), (sm)-[:HAS_PARAMETER]->(:Parameter {{id: '{scheme}p3'}}), "
        f"(x:Function {{id: '{scheme}x', name: 'x'}}), (x)-[:CALLS]->(bm)"
    )


def test_a_lone_base_method_of_another_arity_is_an_overload_in_java_csharp_kotlin(graph):
    # Their overrides repeat the base's parameter list, so `Sub.read(String, int)` overloads, not overrides.
    for scheme in ("java://p/", "csharp://p/", "kotlin://p/"):
        _seed_lone_base_of_other_arity(graph, scheme)
        assert gq.related(graph, f"{scheme}S.read", "in", ["CALLS"])["related"] == []


def test_a_lone_base_method_of_another_arity_still_dispatches_in_typescript(graph):
    # A TS override may add optional parameters: `read(a, b?)` overrides `read(a)`.
    _seed_lone_base_of_other_arity(graph, "ts://p/")
    out = gq.related(graph, "ts://p/S.read", "in", ["CALLS"])
    assert [(r["id"], r.get("via_dispatch")) for r in out["related"]] == [("ts://p/x", True)]
