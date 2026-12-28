"""Compact, budgeted answers (core/compact.py), name resolution, and `ask` (core/ask.py).

Seeds a small hand-built graph shaped like the Python ingestor's output: callables carry
`qualified_name`/`signature`/`line_start` but no file; their Module carries `file_path`.
"""

from __future__ import annotations

import pytest

from auryn.core import ask as ask_mod
from auryn.core import compact
from auryn.core import graph_queries as gq


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (m1:Module {id:'m1', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'m2', name:'svc', file_path:'pkg/svc.py'}),
               (mt:Module {id:'mt', name:'test_util', file_path:'tests/test_util.py'}),
               (t:Function {id:'t', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7,
                            source:'def sanitize(label: str) -> str: return label.strip()'}),
               (c:Class {id:'c', name:'Store', qualified_name:'pkg.svc.Store', line_start:15}),
               (a:Method {id:'a', name:'save', qualified_name:'pkg.svc.Store.save',
                          signature:'save(self, x: int) -> None', line_start:20}),
               (b:Function {id:'b', name:'helper', qualified_name:'pkg.svc.helper',
                            signature:'helper() -> str', line_start:40}),
               (r:Function {id:'r', name:'route', qualified_name:'pkg.svc.route',
                            signature:'route()', line_start:60}),
               (tt:Function {id:'tt', name:'test_sanitize', qualified_name:'tests.test_util.test_sanitize',
                             signature:'test_sanitize()', line_start:3}),
               (p:Parameter {id:'p', name:'sanitize'}),
               (x:Function {id:'extern://python/json::dumps', name:'dumps', qualified_name:'json.dumps',
                            resolved:false}),
               (e:APIEndpoint {id:'ep', name:'POST /save', route:'/save', http_method:'POST', handler:'route'})
        CREATE (m1)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_CLASS]->(c), (c)-[:HAS_METHOD]->(a),
               (m2)-[:HAS_FUNCTION]->(b), (m2)-[:HAS_FUNCTION]->(r), (mt)-[:HAS_FUNCTION]->(tt),
               (a)-[:CALLS {resolution:'resolved'}]->(t),
               (b)-[:CALLS {resolution:'inferred'}]->(t),
               (tt)-[:CALLS {resolution:'resolved'}]->(t),
               (r)-[:CALLS {resolution:'resolved'}]->(a),
               (t)-[:CALLS {resolution:'external'}]->(x),
               (r)-[:EXPOSES_ENDPOINT]->(e)
        """
    )


# -- the compact format --------------------------------------------------------------------------


def test_who_calls_is_one_line_per_caller_grouped_by_file(graph):
    _seed(graph)
    text = compact.calls(graph, "sanitize", "callers", 1)
    lines = text.splitlines()

    assert lines[0] == "callers of pkg.util.sanitize(label: str) -> str  pkg/util.py:7"
    assert "2 callers in 1 file" in lines[1] and "1 in tests hidden" in lines[1]
    # grouped under the file; name relative to the module; `self` dropped; inferred flagged
    assert lines[2:] == [
        "pkg/svc.py",
        "  L20  Store.save(x: int) -> None",
        "  L40  helper() -> str [inferred]",
    ]
    # none of the bulk the JSON view carries
    assert "def sanitize" not in text and "linkage_key" not in text and "'id'" not in text


def test_tests_are_hidden_by_default_and_shown_on_request(graph):
    _seed(graph)
    assert "test_sanitize" not in compact.calls(graph, "sanitize", "callers", 1)

    shown = compact.calls(graph, "sanitize", "callers", 1, include_tests=True)
    assert "tests/test_util.py" in shown
    assert "  L3  test_sanitize() [test]" in shown


def test_edges_only_when_the_walk_goes_beyond_one_hop(graph):
    _seed(graph)
    assert "edges:" not in compact.calls(graph, "sanitize", "callers", 1)

    deep = compact.calls(graph, "sanitize", "callers", 2)
    assert "  L60  route() (hop 2)" in deep
    assert "edges:" in deep
    assert "  route -> Store.save" in deep.splitlines()
    # edges into the target itself are implied by the direct callers, so they're left out
    assert "-> sanitize" not in deep


def test_callees_collapse_external_symbols_onto_one_line(graph):
    _seed(graph)
    text = compact.calls(graph, "sanitize", "callees", 1)
    assert "external (1): json.dumps" in text
    assert "extern://" not in text


def _seed_many(graph, direct: int = 5, deep: int = 60) -> None:
    sig = "(a_fairly_long_parameter_name: int, another_long_parameter: str) -> dict[str, list[int]]"
    graph.query(
        "CREATE (m:Module {id:'m', file_path:'pkg/core.py'})-[:HAS_FUNCTION]->"
        "(:Function {id:'t', name:'target', qualified_name:'pkg.core.target', signature:'target()', line_start:1})"
    )
    graph.query(
        "UNWIND range(1, $n) AS i MATCH (t:Function {id:'t'}) "
        "CREATE (:Function {id:'d' + toString(i), name:'direct_' + toString(i), "
        " qualified_name:'pkg.mod' + toString(i) + '.direct_' + toString(i), "
        " signature:'direct_' + toString(i) + $sig, line_start:i * 10, "
        " file_path:'pkg/mod' + toString(i) + '.py'})-[:CALLS {resolution:'resolved'}]->(t)",
        {"n": direct, "sig": sig},
    )
    graph.query(
        "UNWIND range(1, $n) AS i MATCH (d:Function {id:'d' + toString(i % $direct + 1)}) "
        "CREATE (:Function {id:'h' + toString(i), name:'hop_' + toString(i), "
        " qualified_name:'pkg.deep' + toString(i % 8) + '.hop_' + toString(i), "
        " signature:'hop_' + toString(i) + $sig, line_start:i, "
        " file_path:'pkg/deep' + toString(i % 8) + '.py'})-[:CALLS {resolution:'resolved'}]->(d)",
        {"n": deep, "direct": direct, "sig": sig},
    )


def test_budget_cuts_the_answer_and_says_what_was_left_out(graph):
    _seed_many(graph)
    full = compact.calls(graph, "target", "callers", 2, budget=50_000)
    assert "+" not in full.splitlines()[-1]  # nothing cut at a large budget
    assert sum(1 for line in full.splitlines() if line.startswith("  L")) == 65

    cut = compact.calls(graph, "target", "callers", 2, budget=compact.MIN_BUDGET)
    assert len(cut) <= compact.MIN_BUDGET * compact.CHARS_PER_TOKEN
    tail = cut.splitlines()[-1]
    assert tail.startswith("+") and "narrow with max_depth=1" in tail
    shown = sum(1 for line in cut.splitlines() if line.startswith("  L"))
    assert shown + int(tail[1:].split()[0]) == 65  # shown + "+N more" accounts for every caller
    # ranked: direct callers come before anything two hops away, so a cut answer holds only
    # direct callers and the tail counts the direct ones it had to leave out
    assert all("(hop 2)" not in line for line in cut.splitlines() if line.startswith("  L"))
    assert f"({5 - shown} direct;" in tail


def test_default_budget_is_about_2000_tokens(graph):
    _seed_many(graph, direct=5, deep=300)
    text = compact.calls(graph, "target", "callers", 2)
    assert len(text) <= compact.DEFAULT_BUDGET * compact.CHARS_PER_TOKEN
    assert text.splitlines()[-1].startswith("+")


# -- names instead of ids ----------------------------------------------------------------------


def test_names_resolve_server_side_exact_match_first(graph):
    _seed(graph)
    # exact name: the Function wins over a Parameter of the same name and over test code
    assert compact.resolve(graph, "sanitize")[0].id == "t"
    assert compact.resolve(graph, "sanitize()")[0].id == "t"
    assert compact.resolve(graph, "pkg.svc.helper")[0].id == "b"  # qualified name
    assert compact.resolve(graph, "Store.save")[0].id == "a"  # qualified-name suffix
    assert compact.resolve(graph, "t")[0].id == "t"  # ids still work
    with pytest.raises(compact.SymbolNotFound):
        compact.resolve(graph, "no_such_symbol")


def test_an_id_ending_in_parentheses_resolves_exactly(graph):
    # Go function ids end in "()": stripping it before the id lookup made every such id unfindable.
    graph.query("CREATE (:Function {id:'go://p/mux/go.func.Handler()', name:'Handler', "
                "qualified_name:'mux.Handler'})")
    assert compact.resolve(graph, "go://p/mux/go.func.Handler()")[0].id == "go://p/mux/go.func.Handler()"
    assert compact.resolve(graph, "Handler()")[0].id == "go://p/mux/go.func.Handler()"  # call syntax still works
    with pytest.raises(compact.SymbolNotFound):
        compact.resolve(graph, "()")


def test_ambiguous_name_returns_a_short_candidate_list(graph):
    _seed(graph)
    graph.query(
        "CREATE (:Module {id:'m3', file_path:'pkg/other.py'})-[:HAS_FUNCTION]->"
        "(:Function {id:'b2', name:'helper', qualified_name:'pkg.other.helper', line_start:5})"
    )
    hit, text = compact.resolve(graph, "helper")
    assert hit is None
    assert text.splitlines() == [
        "'helper' matches 2 symbols; call again with one qualified name (or id):",
        "  pkg.other.helper  Function  pkg/other.py:5",
        "  pkg.svc.helper  Function  pkg/svc.py:40",
    ]
    # the tools answer with the list instead of guessing
    assert compact.calls(graph, "helper", "callers", 1) == text
    # ...and a qualified name settles it
    assert compact.calls(graph, "pkg.svc.helper", "callers", 1).startswith("callers of pkg.svc.helper()")


def _seed_capped_name(graph) -> int:
    """One `save` function plus cap-1 non-callable `save` rows: the lookup fills its row cap and
    callable preference leaves exactly the function. A full reply is indistinguishable from a
    truncated one, so another `save` function may be past the cap."""
    cap = gq.SYMBOL_LOOKUP_LIMIT
    graph.query(
        "CREATE (:Function {id:'fn', name:'save', qualified_name:'pkg.a.save', "
        "signature:'save()', line_start:1})"
    )
    graph.query(
        "UNWIND range(1, $n) AS i "
        "CREATE (:Module {id:'m' + toString(i), name:'save', qualified_name:'pkg' + toString(i) + '.save'})",
        {"n": cap - 1},
    )
    # the case under test: the function is among the capped rows (LIMIT has no ORDER BY)
    assert "fn" in {n.properties["id"] for n in gq.find_symbol(graph, "save")}
    return cap


def test_a_lookup_that_hit_its_cap_with_one_survivor_is_not_unique(graph):
    cap = _seed_capped_name(graph)
    pool, total = compact.resolve_hits(graph, "save")
    assert total >= cap
    assert [h.id for h in pool] == ["fn"]  # preferring callables leaves one, but the search was cut
    hit, text = compact.resolve(graph, "save")
    assert hit is None, "one row out of a capped fifty is not the only candidate"
    assert f"'save' matches at least {cap} symbols" in text


def test_a_lookup_below_the_cap_with_one_survivor_is_unique(graph):
    graph.query(
        "CREATE (:Function {id:'fn', name:'save', qualified_name:'pkg.a.save', "
        "signature:'save()', line_start:1}), "
        "(:Module {id:'m1', name:'save', qualified_name:'pkg.b.save'})"
    )
    hit, text = compact.resolve(graph, "save")
    assert text is None
    assert hit is not None and hit.id == "fn"  # the search was not truncated: one hit is unique


def test_locate_ranks_exact_callables_first_and_hides_parameters_last(graph):
    _seed(graph)
    text = compact.locate(graph, "sanitize")
    body = [line for line in text.splitlines()[1:] if line.startswith("  ")]
    assert body[0] == "  L7  sanitize(label: str) -> str  Function"
    assert body[-1].endswith("sanitize  Parameter")
    assert "1 in tests hidden" in text.splitlines()[0]


def _seed_names(graph, *names: tuple[str, str]) -> None:
    """One Function or Class per (label, name), each defined at line 1 of its own file."""
    for i, (label, name) in enumerate(names):
        graph.query(
            f"CREATE (:File {{id:'f{i}', path:'src/f{i}.ts'}})"
            f"-[:DEFINES]->(:{label} {{id:'n{i}', name:$name, line_start:1}})",
            {"name": name},
        )


@pytest.mark.parametrize("name", ["search_and_geocode_tool", "search-and-geocode-tool"])
def test_locate_finds_a_name_written_with_underscores_or_dashes(graph, name):
    # Regression: the match ignored case but not `_` or `-`, so a name written in another style
    # found nothing, and the agent took the empty answer to mean the code was not indexed.
    _seed_names(graph, ("Class", "SearchAndGeocodeTool"), ("Function", "searchPoi"))
    lines = compact.locate(graph, name).splitlines()
    assert lines[0].startswith(f"1 symbol(s) named like {name!r}; 1 exact;")
    assert [line for line in lines if line.startswith("  ")] == ["  L1  SearchAndGeocodeTool  Class"]


def test_locate_finds_a_snake_case_name_written_in_camel_case(graph):
    _seed_names(graph, ("Function", "search_and_geocode"), ("Function", "search_poi"))
    lines = compact.locate(graph, "SearchAndGeocode").splitlines()
    assert lines[0].startswith("1 symbol(s) named like 'SearchAndGeocode'; 1 exact;")
    assert [line for line in lines if line.startswith("  ")] == ["  L1  search_and_geocode  Function"]


def test_locate_finds_an_owned_name_written_in_another_style(graph):
    # the second try leaves `_` and `-` out of the owner's qualified name too
    graph.query("CREATE (:File {id:'f0', path:'src/store.ts'})-[:DEFINES]->"
                "(:Method {id:'m0', name:'searchAndGeocode', qualified_name:'pkg.Store.searchAndGeocode', line_start:1})")
    lines = compact.locate(graph, "Store.search_and_geocode").splitlines()
    assert lines[0].startswith("1 symbol(s) named like 'Store.search_and_geocode'; 1 exact;")


def test_locate_answers_a_name_some_symbol_holds_as_typed(graph):
    # The separator-free match is only a second try: a name that matches as typed keeps its answer
    # and its order. `SearchAndGeocode` stays a prefix of `SearchAndGeocodeTool` alone, and
    # `__init__` stays a substring match behind the prefix match `init_db`.
    _seed_names(graph, ("Class", "SearchAndGeocodeTool"), ("Function", "search_and_geocode"),
                ("Method", "__init__"), ("Function", "init_db"))
    lines = compact.locate(graph, "SearchAndGeocode").splitlines()
    assert lines[0].startswith("1 symbol(s) named like 'SearchAndGeocode'; pass a name")
    assert [line for line in lines if line.startswith("  ")] == ["  L1  SearchAndGeocodeTool  Class"]
    lines = compact.locate(graph, "init").splitlines()
    assert lines[0].startswith("2 symbol(s) named like 'init'; pass a name")
    assert [line for line in lines if line.startswith("  ")] == ["  L1  init_db  Function",
                                                                 "  L1  __init__  Method"]


@pytest.mark.parametrize(("q", "name", "match"), [
    ("search_and_geocode_tool", "SearchAndGeocodeTool", 0),
    ("search-and-geocode-tool", "SearchAndGeocodeTool", 0),
    ("SearchAndGeocode", "search_and_geocode", 0),
    ("search_and_geocode", "SearchAndGeocodeTool", 1),
    ("geocode_tool", "SearchAndGeocodeTool", 2),
    ("init", "init_db", 1),
    ("init", "__init__", 2),  # holds `init` as typed: compared as written
])
def test_name_match_leaves_out_separators_only_for_a_name_that_lacks_q(q, name, match):
    assert gq.name_match(q, {"name": name}) == match


def test_name_match_keeps_an_owner_made_of_separators():
    # `_.save_item` reads `.saveitem` without `_`: its owner is gone, but it is still an owned lookup
    props = {"name": "saveItem", "qualified_name": "pkg._.saveItem"}
    assert gq.name_match("_.save_item", props) == 0
    assert gq.name_match("_.save_item", {"name": "saveItemExtra", "qualified_name": "pkg._.saveItemExtra"}) == 1


def test_name_match_reads_a_module_holding_q_as_no_match_as_typed():
    # The module `search_and_geocode` holds the bare lookup, but name_search's typed match never reads
    # a bare lookup's qualified name: the class is found by the second try and is its exact name.
    props = {"name": "SearchAndGeocode", "qualified_name": "pkg.search_and_geocode.SearchAndGeocode"}
    assert gq.name_match("search_and_geocode", props) == 0


def test_locate_ranks_the_exact_loose_name_first_when_its_module_holds_q(graph):
    for i, (name, qualified) in enumerate([("SearchAndGeocodeTool", "pkg.tools.SearchAndGeocodeTool"),
                                           ("SearchAndGeocode", "pkg.search_and_geocode.SearchAndGeocode")]):
        graph.query(f"CREATE (:File {{id:'f{i}', path:'src/f{i}.py'}})-[:DEFINES]->"
                    f"(:Class {{id:'c{i}', name:$name, qualified_name:$qn, line_start:1}})",
                    {"name": name, "qn": qualified})
    lines = compact.locate(graph, "search_and_geocode", kind="Class", limit=1).splitlines()
    assert "1 exact" in lines[0]
    assert [line for line in lines if line.startswith("  ")] == ["  L1  pkg.search_and_geocode.SearchAndGeocode  Class"]


def test_locate_does_not_retry_an_owned_name_whose_last_part_is_only_separators(graph):
    # `Store.__` left without `_` reads `store.`: every member of Store would match the second try.
    graph.query("CREATE (:File {id:'f0', path:'src/store.py'})-[:DEFINES]->"
                "(:Method {id:'m0', name:'save', qualified_name:'pkg.Store.save', line_start:1})")
    assert compact.locate(graph, "Store.__").startswith("0 symbol(s)")


def test_loose_name_keeps_the_qualifying_separators():
    assert gq.loose_name("Geo.search_and::geocode-tool") == "geo.searchand::geocodetool"


def test_locate_shows_an_id_only_where_the_printed_name_is_not_enough(graph):
    # Regression: the header said "pass an id below", but no line showed one.
    graph.query(
        """
        CREATE (:Function {id:'a', name:'save', file_path:'a.c', line_start:1}),
               (:Function {id:'b', name:'save', file_path:'b.c', line_start:2}),
               (:Function {id:'c', name:'save_all', file_path:'a.c', line_start:3}),
               (:Method {id:'d', name:'save_as', qualified_name:'x.Doc.save_as', file_path:'x.py', line_start:4}),
               (:Method {id:'e', name:'save_as', qualified_name:'x.Img.save_as', file_path:'x.py', line_start:5}),
               (:Parameter {id:'p', name:'save'})
        """
    )
    head, *lines = compact.locate(graph, "save").splitlines()
    assert head.endswith("; pass a name below (its id, where shown) to related / path_between")
    body = [line.strip() for line in lines if line.startswith("  ")]
    assert sorted(body) == [
        "-  save  Parameter",
        "L1  save  Function  id=a",
        "L2  save  Function  id=b",
        "L3  save_all  Function",
        "L4  Doc.save_as  Method",
        "L5  Img.save_as  Method",
    ]
    # what a line shows does name that one symbol
    for ref, node_id in (("a", "a"), ("b", "b"), ("save_all", "c"), ("Doc.save_as", "d"), ("Img.save_as", "e")):
        hit, _text = compact.resolve(graph, ref)
        assert hit is not None and hit.id == node_id


@pytest.mark.parametrize("name", ["Store.save", "svc.Store.save", "store.SAVE", "Store.sa"])
def test_locate_matches_an_owner_qualified_name(graph, name):
    # Regression: the search read bare names only, so an owner in front of the name found nothing.
    _seed(graph)
    lines = compact.locate(graph, name).splitlines()
    assert lines[0].startswith("1 symbol(s) named like")
    assert ("1 exact" in lines[0]) == name.lower().endswith("save")
    assert lines[-1].startswith("  L20  Store.save(")


def test_a_qualified_locate_does_not_list_what_the_module_holds(graph):
    _seed(graph)  # `pkg.util` prefixes sanitize's qualified name, but does not name sanitize
    assert compact.locate(graph, "pkg.util").startswith("0 symbol(s)")


def test_locate_checks_its_names_against_the_whole_graph(graph):
    # Regression: a name was compared only with the other matches. `a.Store.save` alone matches here, yet
    # the `Store.save` its line prints also ends b's name; and two files hold one full name.
    graph.query(
        """
        CREATE (:Method {id:'a', name:'save', qualified_name:'a.Store.save', file_path:'a.py', line_start:1}),
               (:Method {id:'b', name:'save', qualified_name:'b.Store.save', file_path:'b.py', line_start:1}),
               (:Method {id:'c', name:'fmt', qualified_name:'k::s::S::fmt', file_path:'k/src/s.rs', line_start:1}),
               (:Method {id:'d', name:'fmt', qualified_name:'k::s::S::fmt', file_path:'k/src/t.rs', line_start:1}),
               (:Function {id:'e', name:'only', file_path:'a.c', line_start:1}),
               (:Function {id:'extern://c/only', name:'only', resolved:false})
        """
    )

    def lines(name, **kw):
        return sorted(ln.strip() for ln in compact.locate(graph, name, **kw).splitlines() if ln.startswith("  "))

    assert lines("a.Store.save") == ["L1  Store.save  Method  id=a"]
    assert lines("fmt") == ["L1  S::fmt  Method  id=c", "L1  k::s::S::fmt  Method  id=d"]
    # an external placeholder never competes with project code (resolve_hits)
    assert "L1  only  Function" in lines("only")


def test_a_name_past_the_lookup_cap_needs_its_id(graph):
    # One project `save` among enough external ones to fill the lookup: find_symbol can't tell it is the
    # only one, so asking for `save` again would list it again.
    cap = gq.SYMBOL_LOOKUP_LIMIT
    graph.query("CREATE (:Function {id:'a', name:'save', file_path:'a.c', line_start:1})")
    graph.query(f"UNWIND range(1, {cap - 1}) AS i "
                "CREATE (:Function {id:'extern://c/save' + toString(i), name:'save', resolved:false})")
    assert "  L1  save  Function  id=a" in compact.locate(graph, "save", limit=cap).splitlines()
    hit, text = compact.resolve(graph, "save")
    assert hit is None and "  save  Function  a.c:1  id=a" in text.splitlines()


def test_a_capped_lookup_offers_only_ids(graph):
    # A symbol past the cap may share any candidate's qualified name.
    graph.query(f"UNWIND range(1, {gq.SYMBOL_LOOKUP_LIMIT}) AS i CREATE (:Function "
                "{id:'f' + toString(i), name:'save', qualified_name:'m' + toString(i) + '.save'})")
    _hit, text = compact.resolve(graph, "save")
    listed = [line for line in text.splitlines()[1:] if "Function" in line]
    assert len(listed) == 12 and all("  id=f" in line for line in listed)


def test_locate_shows_the_id_of_a_name_its_line_cannot_carry(graph):
    long = "A" * 120
    graph.query(
        "CREATE (:Method {id:'long', name:'commit', qualified_name:$qn, file_path:'k/src/s.rs', line_start:1}), "
        # a Go root package: named `main`, but its qualified name is the module's
        "(:Package {id:'pkg', name:'main', qualified_name:'demo'}), "
        "(:Module {id:'mod', name:'demo', qualified_name:'demo'})", {"qn": f"k::s::{long}::commit"})
    assert compact.locate(graph, "commit").splitlines()[-1].endswith("…  Method  id=long")  # cut short
    assert compact.locate(graph, "main").splitlines()[-1].endswith("demo  Package  id=pkg")


def test_checking_names_reads_only_nodes_of_those_names(graph):
    # Regression: the check scanned every node, on each locate.
    for label in ("Function", "Method"):
        graph.create_node_range_index(label, "name")
    graph.query("UNWIND range(1, 500) AS i CREATE (:Function {id:'f' + toString(i), name:'f' + toString(i)})")
    graph.query("CREATE (:Method {id:'m', name:'save'})")
    plans = []

    class Explaining:
        def __getattr__(self, attr):
            return getattr(graph, attr)

        def ro_query(self, q, params=None, **kw):
            if "UNION ALL" in q:
                plans.append(str(graph.explain(q, params)))
            return graph.ro_query(q, params, **kw)

    assert gq.symbols_named(Explaining(), [("save", "save")]) == {"save": {"m"}}
    assert len(plans) == 1 and "Node By Index Scan" in plans[0] and "Label Scan" not in plans[0]


def test_locate_shows_parameter_ids_only_when_asked_for_parameters(graph):
    graph.query("CREATE (:Parameter {id:'p', name:'save'}), (:Function {id:'a', name:'save_all'})")
    assert "  -  save  Parameter  id=p" in compact.locate(graph, "save", kind="Parameter")
    assert "id=p" not in compact.locate(graph, "save")


@pytest.mark.parametrize("ref", ["save", "save()", "`save`", "SAVE"])
def test_ambiguity_list_reads_the_reference_as_the_lookup_does(graph, ref):
    graph.query("CREATE (:Function {id:'a', name:'save', file_path:'a.c', line_start:1}), "
                "(:Method {id:'d', name:'save', qualified_name:'x.Doc.save', file_path:'x.py', line_start:4})")
    _hit, text = compact.resolve(graph, ref)
    assert "  save  Function  a.c:1  id=a" in text.splitlines()


def test_ambiguity_list_gives_the_id_of_a_candidate_its_name_cannot_pick(graph):
    # `save` has no qualified name, so asking again for "save" lists the same two.
    graph.query("CREATE (:Function {id:'a', name:'save', file_path:'a.c', line_start:1}), "
                "(:Method {id:'d', name:'save', qualified_name:'x.Doc.save', file_path:'x.py', line_start:4})")
    _hit, text = compact.resolve(graph, "save")
    assert text.splitlines()[1:] == ["  save  Function  a.c:1  id=a", "  x.Doc.save  Method  x.py:4"]


# -- ask ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "starts"),
    [
        ("who calls sanitize?", "callers of pkg.util.sanitize"),
        ("Where is `sanitize` used", "callers of pkg.util.sanitize"),
        ("what does route call", "callees of pkg.svc.route"),
        ("what breaks if sanitize changes", "impact of pkg.util.sanitize"),
        ("trace POST /save", "trace of POST /save"),
        ("who calls route", "callers of pkg.svc.route"),
        ("trace route end to end", "trace of pkg.svc.route"),
    ],
)
def test_ask_picks_the_traversal_from_the_question(graph, question, starts):
    _seed(graph)
    assert ask_mod.ask(graph, question).startswith(starts)


def test_ask_endpoints_reaching_a_symbol_shows_the_chain(graph):
    _seed(graph)
    text = ask_mod.ask(graph, "which endpoints reach sanitize")
    assert "POST /save  pkg/svc.py:60  (2 hops: route -> Store.save -> sanitize)" in text


def test_ask_path_between_two_symbols(graph):
    _seed(graph)
    text = ask_mod.ask(graph, "path from route to sanitize")
    assert text.splitlines()[0] == "call path, 2 hop(s):"
    assert "Store.save(x: int) -> None  pkg/svc.py:20" in text


def test_ask_path_says_when_the_search_stopped_at_its_limit(graph, monkeypatch):
    # "no path" would claim the route is known to be absent; a search cut short can't know that.
    _seed(graph)
    monkeypatch.setattr(ask_mod.gq, "_PATH_MAX_VISITED", 1)
    text = ask_mod.ask(graph, "path from sanitize to route")
    assert "stopped at its limit" in text and not text.startswith("no path")
    assert "path_between(" in text and "directed=false" in text and "find_path" not in text


def test_ask_with_just_a_symbol_gives_its_neighbourhood(graph):
    _seed(graph)
    text = ask_mod.ask(graph, "sanitize")
    assert text.startswith("pkg.util.sanitize(label: str) -> str  pkg/util.py:7")
    assert "2 callers in 1 file" in text and "external (1): json.dumps" in text


def test_ask_unknown_symbol_says_so(graph):
    _seed(graph)
    assert ask_mod.ask(graph, "who calls frobnicate").startswith("no symbol in")


_GET_A = "rust://p/crate/lib.c.struct.graph.method.fetch(nodeid,&dyn sink,vec<u8>)"
_GET_B = "rust://p/crate/lib.c.struct.pending`1.method.fetch(nodeid,u16)"  # a generic type: `1


def _seed_ids(graph) -> None:
    # Two same-named methods (so `ask` answers with an id list) whose ids carry parameter types:
    # `nodeid` also names a type, and one id has a space inside its parentheses.
    graph.query(
        """
        CREATE (f:File {id:'f', path:'src/lib.rs'}),
               (n:Struct {id:'rust://p/crate/lib.c.struct.nodeid', name:'NodeId', line_start:3}),
               (a:Method {id:$a, name:'fetch', line_start:10}),
               (b:Method {id:$b, name:'fetch', line_start:20}),
               (c:Function {id:'rust://p/crate/lib.c.fn.use_a()', name:'use_a', line_start:30}),
               (d:Function {id:'rust://p/crate/lib.c.fn.use_b()', name:'use_b', line_start:40})
        CREATE (f)-[:DEFINES]->(n), (f)-[:DEFINES]->(a), (f)-[:DEFINES]->(b), (f)-[:DEFINES]->(c),
               (f)-[:DEFINES]->(d), (c)-[:CALLS {resolution:'resolved'}]->(a),
               (d)-[:CALLS {resolution:'resolved'}]->(b)
        """,
        {"a": _GET_A, "b": _GET_B},
    )


@pytest.mark.parametrize(
    "template",
    ["who calls {}", "callers of {}?", "{}", "what does {} call", "who calls `{}`", "who calls ({})?"],
)
@pytest.mark.parametrize(("node_id", "caller"), [(_GET_A, "use_a"), (_GET_B, "use_b")])
def test_ask_accepts_the_node_id_its_ambiguity_reply_lists(graph, template, node_id, caller):
    # The ambiguity reply says "call again with one qualified name (or id)". Passing an id back must
    # answer for THAT node, not for a word cut out of its parameter list (`nodeid` -> struct NodeId).
    # The "(... )" wrapper form must work too: a valid id's brackets balance, so a trailing wrapper `)`
    # isn't part of it.
    _seed_ids(graph)
    listing = ask_mod.ask(graph, "who calls fetch")
    assert f"id={node_id}" in listing
    text = ask_mod.ask(graph, template.format(node_id))
    assert "NodeId" not in text.splitlines()[0]
    assert not text.lstrip().startswith("'")  # resolved to the one node, not re-listed as ambiguous
    if template.startswith(("who", "callers")):
        assert caller in text


# -- call-site evidence on the compact line (#791's CALLS `lines`) --------------------------------


def _seed_sites(graph) -> None:
    graph.query(
        """
        CREATE (m1:Module {id:'m1', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'m2', name:'svc', file_path:'pkg/svc.py'}),
               (mb:Module {id:'mb', name:'boot', qualified_name:'pkg.boot', file_path:'pkg/boot.py'}),
               (t:Function {id:'t', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7,
                            source:'def sanitize(label: str) -> str:\\n    return label.strip()'}),
               (a:Function {id:'a', name:'save', qualified_name:'pkg.svc.save', signature:'save(x)',
                            line_start:20,
                            source:'def save(x):\\n    y = 1\\n    return sanitize(x)\\n\\n    sanitize(y)'})
        CREATE (m1)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a),
               (a)-[:CALLS {resolution:'resolved', lines:[22, 24]}]->(t),
               (mb)-[:CALLS {resolution:'resolved', lines:[3], site_code:['3:sanitize(DEFAULT)']}]->(t)
        """
    )


def test_who_calls_shows_each_call_site_with_its_code(graph):
    _seed_sites(graph)
    lines = compact.calls(graph, "sanitize", "callers", 1).splitlines()
    # the caller's own source gives the code; the other call lines follow
    assert "      call L22: return sanitize(x)  (+1: L24)" in lines
    # a module-level caller has no source: the code comes from the edge's site_code
    assert "      call L3: sanitize(DEFAULT)" in lines
    # each site line sits right under its caller's line
    assert lines[lines.index("      call L22: return sanitize(x)  (+1: L24)") - 1].startswith("  L20  save(x)")


def test_callees_show_call_lines_in_the_center_file(graph):
    _seed_sites(graph)
    text = compact.calls(graph, "save", "callees", 1)
    assert "call lines are in pkg/svc.py" in text.splitlines()
    assert "      call L22: return sanitize(x)  (+1: L24)" in text.splitlines()


def test_edges_without_lines_render_as_before(graph):
    _seed(graph)  # the original seed: no `lines` on any CALLS edge
    assert "call L" not in compact.calls(graph, "sanitize", "callers", 1)


# -- static reachability: a call that fails as written -----------------------------------------


def _seed_async(graph) -> None:
    graph.query(
        """
        CREATE (m:Module {id:'ml', name:'loader', file_path:'api/loader.py'}),
               (mr:Module {id:'mr', name:'routes', file_path:'api/routes.py'}),
               (g:Function {id:'g', name:'load', qualified_name:'api.loader.Loader.load',
                            signature:'load(url)', line_start:10, is_async:true, is_generator:true}),
               (sink:Function {id:'sink', name:'load_to_graph', qualified_name:'api.loader.load_to_graph',
                               signature:'load_to_graph(rows)', line_start:30}),
               (bad:Function {id:'bad', name:'refresh', qualified_name:'api.loader.Loader.refresh',
                              signature:'refresh(url)', line_start:50, is_async:true,
                              source:'async def refresh(url):\\n    await Loader.load(url)'}),
               (good:Function {id:'good', name:'connect', qualified_name:'api.loader.connect',
                               signature:'connect(url)', line_start:70, is_async:true,
                               source:'async def connect(url):\\n    async for _ in Loader.load(url):\\n        pass'}),
               (rb:Function {id:'rb', name:'refresh_route', qualified_name:'api.routes.refresh_route',
                             signature:'refresh_route()', line_start:5}),
               (rg:Function {id:'rg', name:'connect_route', qualified_name:'api.routes.connect_route',
                             signature:'connect_route()', line_start:15}),
               (eb:APIEndpoint {id:'eb', name:'POST /refresh', route:'/refresh', http_method:'POST'}),
               (eg:APIEndpoint {id:'eg', name:'POST /connect', route:'/connect', http_method:'POST'})
        CREATE (m)-[:HAS_FUNCTION]->(g), (m)-[:HAS_FUNCTION]->(sink), (m)-[:HAS_FUNCTION]->(bad),
               (m)-[:HAS_FUNCTION]->(good), (mr)-[:HAS_FUNCTION]->(rb), (mr)-[:HAS_FUNCTION]->(rg),
               (g)-[:CALLS {resolution:'resolved', lines:[12]}]->(sink),
               (bad)-[:CALLS {resolution:'resolved', lines:[51]}]->(g),
               (good)-[:CALLS {resolution:'resolved', lines:[71]}]->(g),
               (rb)-[:CALLS {resolution:'resolved', lines:[6]}]->(bad),
               (rg)-[:CALLS {resolution:'resolved', lines:[16]}]->(good),
               (rb)-[:EXPOSES_ENDPOINT]->(eb), (rg)-[:EXPOSES_ENDPOINT]->(eg)
        """
    )


def test_awaiting_an_async_generator_is_flagged_on_the_call_line(graph):
    _seed_async(graph)
    text = compact.calls(graph, "Loader.load", "callers", 1)
    assert compact.STATIC_NOTE in text
    lines = text.splitlines()
    bad = next(l for l in lines if "call L51" in l)
    good = next(l for l in lines if "call L71" in l)
    assert "[!] awaits async generator load() at L51: TypeError at runtime" in bad
    assert "[!]" not in good  # `async for` is how an async generator is consumed


def test_endpoints_only_reached_through_a_failing_call_are_called_out(graph):
    _seed_async(graph)
    text = ask_mod.ask(graph, "which endpoints reach load_to_graph")
    assert compact.STATIC_NOTE in text
    assert "1 only through a call that fails at runtime" in text
    refresh = next(l for l in text.splitlines() if "POST /refresh" in l)
    connect = next(l for l in text.splitlines() if "POST /connect" in l)
    assert "does NOT reach it at runtime: awaits async generator load()" in refresh
    assert "[!]" not in connect


def test_upstream_impact_marks_nodes_reached_only_through_a_failing_call(graph):
    _seed_async(graph)
    text = compact.impact(graph, "load_to_graph", "upstream", 3, ["CALLS"])
    refresh_line = next(l for l in text.splitlines() if "Loader.refresh(" in l)
    connect_line = next(l for l in text.splitlines() if " connect(" in l)
    assert "only via a call that fails at runtime" in refresh_line
    assert "only via" not in connect_line


# -- per-site edge flagging (#889 review: one failing site must not exclude a valid one) --------

_ASYNC_GEN = {"name": "load", "is_async": True, "is_generator": True}


def test_runtime_flag_mixed_sites_warns_without_breaking_reach():
    # The same caller awaits load() (fails) AND async-fors it (valid) -- one CALLS edge, two lines.
    src = "async def use():\n    a = await load()\n    async for x in load():\n        pass\n"
    caller = {"source": src, "line_start": 1}
    why, breaks = compact.runtime_flag(caller, _ASYNC_GEN, {"lines": [2, 3]})
    assert why and "async generator load" in why
    assert breaks is False  # a valid site remains -> reachability preserved


def test_runtime_flag_all_sites_fail_breaks_reach():
    src = "async def use():\n    a = await load()\n    b = await load()\n"
    why, breaks = compact.runtime_flag({"source": src, "line_start": 1}, _ASYNC_GEN, {"lines": [2, 3]})
    assert why and breaks is True


def test_flag_edges_and_clean_reach_keep_a_valid_site():
    src = "async def use():\n    a = await load()\n    async for x in load():\n        pass\n"
    props = {"u": {"source": src, "line_start": 1}, "load": _ASYNC_GEN}
    edge = {"type": "CALLS", "from": "u", "to": "load", "properties": {"lines": [2, 3]}}
    compact.flag_edges([edge], props)
    assert edge.get("flag") and not edge.get("flag_breaks_reach")
    # downstream from 'u', 'load' stays reachable because the edge isn't reach-breaking
    assert "load" in compact.clean_reach("u", [edge], "downstream")

    allfail = {"type": "CALLS", "from": "u", "to": "load", "properties": {"lines": [2]}}
    compact.flag_edges([allfail], {"u": {"source": "async def use():\n    a = await load()\n",
                                         "line_start": 1}, "load": _ASYNC_GEN})
    assert allfail.get("flag") and allfail.get("flag_breaks_reach")
    assert "load" not in compact.clean_reach("u", [allfail], "downstream")


def _seed_two_delete_if_exists(graph) -> None:
    """Two same-named functions plus a Project whose name the question also mentions."""
    graph.query(
        """
        CREATE (pr:Project {id:'proj', name:'oslo.utils'}),
               (fu:Module {id:'fu', name:'fileutils', file_path:'oslo_utils/fileutils.py'}),
               (nu:Module {id:'nu', name:'utils', file_path:'nova/utils.py'}),
               (cm:Module {id:'cm', name:'images', file_path:'nova/images.py'}),
               (d1:Function {id:'d1', name:'delete_if_exists', qualified_name:'oslo_utils.fileutils.delete_if_exists',
                             signature:'delete_if_exists(path)', line_start:30}),
               (d2:Function {id:'d2', name:'delete_if_exists', qualified_name:'nova.utils.delete_if_exists',
                             signature:'delete_if_exists(path)', line_start:90}),
               (c1:Function {id:'c1', name:'fetch_image', qualified_name:'nova.images.fetch_image',
                             signature:'fetch_image()', line_start:5})
        CREATE (fu)-[:HAS_FUNCTION]->(d1), (nu)-[:HAS_FUNCTION]->(d2), (cm)-[:HAS_FUNCTION]->(c1),
               (c1)-[:CALLS {resolution:'resolved'}]->(d1)
        """
    )


def test_ask_uses_a_qualifier_in_the_question_to_pick_the_symbol(graph):
    # The question names the function and, in passing, where it lives. The hint narrows the
    # ambiguous function -- it isn't the subject itself (a Project has no callers).
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists (oslo.utils fileutils), up to 3 hops")
    assert text.startswith("callers of oslo_utils.fileutils.delete_if_exists"), text
    assert "fetch_image" in text


def test_ask_never_answers_for_a_project_when_the_named_function_is_ambiguous(graph):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists in oslo.utils or nova")
    assert "callers of oslo.utils" not in text
    assert "delete_if_exists" in text


@pytest.mark.parametrize("question", [
    "in oslo.utils, who calls delete_if_exists",
    "oslo.utils: who calls delete_if_exists",
    "who calls delete_if_exists in `oslo.utils`",
])
def test_ask_picks_the_function_wherever_the_project_hint_sits(graph, question):
    # The hint narrows the function whether it comes before, after or in backticks; the Project
    # itself is never the subject while the question names a function.
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, question)
    assert text.startswith("callers of oslo_utils.fileutils.delete_if_exists"), text


@pytest.mark.parametrize("question", [
    "who calls delete_if_exists, excluding nova",
    "who calls delete_if_exists outside nova",
    "who calls delete_if_exists, apart from nova",
    "who calls delete_if_exists, ignoring nova",
    "who calls delete_if_exists in oslo.utils or nova",
    "who calls delete_if_exists in oslo.utils and nova",
    "who calls delete_if_exists on a file",  # `file` is part of `fileutils`, not a place
    "who calls delete_if_exists in file",  # placed, but still only part of a segment
    "who calls delete_if_exists the way nova does",  # a plain word that isn't placed
    "who calls delete_if_exists (oslo utils)",  # `oslo` places nothing, so `utils` alone can't decide
    "who calls delete_if_exists (oslo-utils)",
    "who calls delete_if_exists from nova",  # callers *in* nova, not the nova function
])
def test_ask_does_not_narrow_on_a_negated_or_alternative_qualifier(graph, question):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, question)
    assert "matches 2 symbols" in text, text


def test_ask_asks_which_function_when_the_hint_is_a_module_that_matches_neither(graph):
    # `images` resolves to one Module but narrows neither function: ask, don't answer for the Module.
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists in images")
    assert "matches 2 symbols" in text, text


def test_ask_does_not_narrow_on_parameter_names_or_kind_words(graph):
    graph.query(
        """
        CREATE (:Method {id:'python://p/module/web.views.class.View.method.dispatch(self,request)', name:'dispatch',
                         qualified_name:'web.views.View.dispatch', signature:'dispatch(self, request)', line_start:3}),
               (:Function {id:'python://p/module/bus.events.func.dispatch(event)', name:'dispatch',
                           qualified_name:'bus.events.dispatch', signature:'dispatch(event)', line_start:8})
        """
    )
    for question in ("who calls dispatch when handling a request", "who calls the dispatch method",
                     "who calls dispatch in func"):  # `.func.` is only in one id
        text = ask_mod.ask(graph, question)
        assert "matches 2 symbols" in text, (question, text)


def test_ask_answers_for_a_module_even_when_another_word_names_a_function(graph):
    # `usage` and `compute` happen to be function names; the module is still the subject.
    graph.query(
        """
        CREATE (:Module {id:'m', name:'oslo_utils.fileutils', file_path:'oslo_utils/fileutils.py'}),
               (:Function {id:'u', name:'usage', qualified_name:'nova.cmd.usage', signature:'usage()', line_start:3}),
               (:Function {id:'c', name:'compute', qualified_name:'nova.compute', signature:'compute()', line_start:9})
        """
    )
    for question in ("show usage of oslo_utils.fileutils", "what breaks if oslo_utils.fileutils changes for compute"):
        first = ask_mod.ask(graph, question).splitlines()[0]
        assert "oslo_utils.fileutils" in first and "nova." not in first, (question, first)


def test_ask_narrows_when_a_negation_is_about_something_else(graph):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists in oslo.utils, not counting tests")
    assert text.startswith("callers of oslo_utils.fileutils.delete_if_exists"), text


def test_ask_uses_a_module_hint_for_a_plain_word_function(graph):
    # `save` is a plain word, so only the module saying where it lives makes it the subject.
    graph.query(
        """
        CREATE (:Module {id:'mi', name:'nova.objects.instance', file_path:'nova/objects/instance.py'}),
               (:Method {id:'s1', name:'save', qualified_name:'nova.objects.instance.Instance.save',
                         signature:'save(self)', line_start:10}),
               (:Method {id:'s2', name:'save', qualified_name:'nova.objects.flavor.Flavor.save',
                         signature:'save(self)', line_start:20})
        """
    )
    text = ask_mod.ask(graph, "who calls save in nova.objects.instance")
    assert text.startswith("callers of nova.objects.instance.Instance.save"), text


def test_a_path_question_keeps_a_module_endpoint(graph):
    # fetch_image is code-like and callable, but here the module is the other end, not a hint.
    _seed_two_delete_if_exists(graph)
    graph.query("MATCH (d:Function {id:'d1'}) CREATE (m:Module {id:'ofu', name:'oslo_utils.fileutils', "
                "file_path:'oslo_utils/fileutils.py'})-[:HAS_FUNCTION]->(d)")
    text = ask_mod.ask(graph, "path from fetch_image to oslo_utils.fileutils")
    assert "path" in text.splitlines()[0], text


@pytest.mark.parametrize("phrase", ["not in nova", "except in nova", "excluding anything in nova"])
def test_ask_does_not_narrow_on_a_place_excluded_a_few_words_back(graph, phrase):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, f"who calls delete_if_exists {phrase}")
    assert "matches 2 symbols" in text, text


def test_a_path_question_keeps_the_module_the_other_end_lives_in(graph):
    # fetch_image lives in images, yet "images" is the path's other end, not a hint about it
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "path from fetch_image to images")
    assert "path" in text.splitlines()[0] and not text.startswith("no path"), text
    assert "fetch_image" in text and "images" in text, text


@pytest.mark.parametrize("q1, q2, place", [
    ("geo::detail::area", "geo::util::area", "detail"),
    ("com.geo.Detail#area", "com.geo.Util#area", "com.geo.Detail"),
    ("Geo\\Detail\\area", "Geo\\Util\\area", "Detail"),
])
def test_ask_narrows_on_a_place_in_any_language_s_qualified_names(graph, q1, q2, place):
    graph.query("CREATE (:Function {id:'a1', name:'area', qualified_name:$q1, signature:'area()', line_start:1}), "
                "(:Function {id:'a2', name:'area', qualified_name:$q2, signature:'area()', line_start:2})",
                {"q1": q1, "q2": q2})
    text = ask_mod.ask(graph, f"who calls area in {place}")
    assert text.startswith(f"callers of {q1}"), text


@pytest.mark.parametrize("label", ["Namespace", "Crate"])
def test_ask_never_answers_for_a_namespace_or_crate_named_in_passing(graph, label):
    graph.query(f"CREATE (:{label} {{id:'ns', name:'geo', qualified_name:'geo'}}), "
                "(:Function {id:'a1', name:'area', qualified_name:'geo::detail::area', signature:'area()', line_start:1}), "
                "(:Function {id:'a2', name:'area', qualified_name:'geo::util::area', signature:'area()', line_start:2})")
    text = ask_mod.ask(graph, "who calls area in geo")
    assert "geo::detail::area" in text and "geo::util::area" in text, text


def test_ask_narrows_when_the_question_also_holds_a_node_id(graph):
    # an id names a node, not a place: it must not block narrowing on "in oslo.utils"
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists in oslo.utils, was python://stale/node")
    assert text.startswith("callers of oslo_utils.fileutils.delete_if_exists"), text


def test_ask_answers_for_a_namespace_asked_about_while_a_function_is_excluded(graph):
    graph.query("CREATE (:Namespace {id:'ns', name:'geo', qualified_name:'geo'}), "
                "(:Function {id:'a1', name:'area', qualified_name:'geo::detail::area', signature:'area()', line_start:1}), "
                "(:Function {id:'a2', name:'area', qualified_name:'geo::util::area', signature:'area()', line_start:2})")
    text = ask_mod.ask(graph, "what does `geo` call, not `area`?")
    assert text.splitlines()[0].startswith("callees of geo  Namespace"), text


@pytest.mark.parametrize("place", ["nova.utils", "`nova.utils`", "(nova.utils)", "'nova.utils'"])
def test_ask_does_not_narrow_on_where_the_callers_are(graph, place):
    # "from nova.utils" says where the callers sit, not which delete_if_exists is meant
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, f"who calls delete_if_exists from {place}")
    assert "matches 2 symbols" in text, text


def test_ask_answers_for_a_module_named_as_code_next_to_an_unrelated_function(graph):
    # fetch_image lives in nova.images, so the module is the subject, not a hint about it
    _seed_two_delete_if_exists(graph)
    graph.query("CREATE (:Module {id:'ofu', name:'oslo_utils.fileutils', file_path:'oslo_utils/fileutils.py'})")
    first = ask_mod.ask(graph, "show usage of `oslo_utils.fileutils` for fetch_image").splitlines()[0]
    assert "oslo_utils.fileutils" in first and "fetch_image" not in first, first


def test_a_path_question_does_not_take_a_file_name_as_a_place_for_its_stem(graph):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "path from fetch_image in images.py to images")
    assert "path" in text.splitlines()[0] and not text.startswith("no path"), text


def test_ask_answers_for_a_module_whose_function_shares_the_question_s_verb(graph):
    # `usage` is the question's verb and also a function inside the module: the module, named
    # without a place cue, is still the subject; "in <module>" still makes it a place.
    graph.query("CREATE (m:Module {id:'m', name:'oslo_utils.fileutils', file_path:'oslo_utils/fileutils.py'}), "
                "(u:Function {id:'u', name:'usage', qualified_name:'oslo_utils.fileutils.usage', "
                "signature:'usage()', line_start:3}), (m)-[:HAS_FUNCTION]->(u)")
    first = ask_mod.ask(graph, "show usage of oslo_utils.fileutils").splitlines()[0]
    assert "oslo_utils.fileutils" in first and "usage()" not in first, first
    text = ask_mod.ask(graph, "who calls usage in oslo_utils.fileutils")
    assert text.startswith("callers of oslo_utils.fileutils.usage"), text


def test_ask_ignores_place_words_inside_a_node_id(graph):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists from nova.utils, see python://nova.utils/module/utils.func.other()")
    assert "matches 2 symbols" in text, text


def test_ask_takes_a_backticked_module_after_in_as_a_place(graph):
    graph.query("CREATE (m:Module {id:'m', name:'oslo_utils.fileutils', file_path:'oslo_utils/fileutils.py'}), "
                "(u:Function {id:'u', name:'usage', qualified_name:'oslo_utils.fileutils.usage', "
                "signature:'usage()', line_start:3}), (m)-[:HAS_FUNCTION]->(u)")
    text = ask_mod.ask(graph, "who calls usage in `oslo_utils.fileutils`")
    assert text.startswith("callers of oslo_utils.fileutils.usage"), text


def test_a_path_question_keeps_an_end_also_named_as_a_place(graph):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "path from fetch_image in images to images")
    assert "path" in text.splitlines()[0] and not text.startswith("no path"), text


def test_ask_ignores_an_exclusion_word_inside_a_node_id(graph):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "who calls delete_if_exists in oslo.utils; see python://not/oslo.utils/module/other()")
    assert text.startswith("callers of oslo_utils.fileutils.delete_if_exists"), text


def test_a_path_question_narrows_one_end_by_its_place(graph):
    # the other end (fetch_image) is code-like but no location: it must not block "in oslo.utils"
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, "path from fetch_image to delete_if_exists in oslo.utils")
    assert "path" in text.splitlines()[0] and not text.startswith("no path"), text
    assert "oslo_utils/fileutils.py" in text, text


@pytest.mark.parametrize("tail", ["in oslo.utils or fetch_image", "in oslo.utils or other.module",
                                  "in oslo.utils, excluding other.module"])
def test_ask_does_not_narrow_past_an_alternative_or_excluded_name_that_matches_nothing(graph, tail):
    _seed_two_delete_if_exists(graph)
    text = ask_mod.ask(graph, f"who calls delete_if_exists {tail}")
    # "or fetch_image" may make fetch_image (a real, unique symbol) the subject; what must not
    # happen is narrowing delete_if_exists to the oslo.utils one.
    assert not text.startswith("callers of oslo_utils.fileutils.delete_if_exists"), text
    if "fetch_image" not in tail:
        assert "matches 2 symbols" in text, text


@pytest.mark.parametrize(("container", "callee", "question"), [
    # C++: a union holds methods; the calls go to them
    ("(:Union {id:'cpp://U', name:'MyUnion'})", "Method", "who calls Save in MyUnion"),
    # C#: an optional root Solution holds Projects, never calls anything
    ("(:Solution {id:'csharp://MySolution', name:'MySolution'})", "Method", "who calls Save in MySolution"),
    # Oracle: a Schema holds procedures, never calls anything
    ("(:Schema {id:'oracle://HR', name:'HR'})", "Procedure", "who calls Save in HR"),
    # Oracle: a Database holds Schemas
    ("(:Database {id:'oracle://db/PROD', name:'PROD'})", "Procedure", "who calls Save in PROD"),
])
def test_ask_never_answers_for_a_solution_or_schema_when_the_named_callable_is_ambiguous(
        graph, container, callee, question):
    graph.query(
        f"""
        CREATE {container},
               (:{callee} {{id:'s1', name:'Save', qualified_name:'Shop.Orders.Save', signature:'Save()', line_start:3}}),
               (:{callee} {{id:'s2', name:'Save', qualified_name:'Shop.Users.Save', signature:'Save()', line_start:9}})
        """
    )
    text = ask_mod.ask(graph, question)
    assert "matches 2 symbols" in text, text


def test_ask_does_not_narrow_a_symbol_lookup_that_hit_its_row_cap(graph):
    # The name lookup returns at most SYMBOL_LOOKUP_LIMIT rows. When it is full, one match for the
    # place among them proves nothing: another `save` in pkg7 may be past the cap.
    cap = ask_mod.gq.SYMBOL_LOOKUP_LIMIT
    graph.query(
        "UNWIND range(0, $n - 1) AS i "
        "CREATE (:Function {id: 'f' + toString(i), name: 'save', qualified_name: 'pkg' + toString(i) + '.save', "
        "signature: 'save()', line_start: 1})",
        {"n": cap},
    )
    text = ask_mod.ask(graph, "who calls save in pkg7")
    assert not text.startswith("callers of pkg7.save"), text
    assert f"matches at least {cap} symbols" in text, text


def test_ask_does_not_answer_for_the_one_callable_a_capped_lookup_happened_to_return(graph):
    # The lookup filled its cap with non-callables and one callable: preferring callables leaves
    # one hit, but another `save` function may be past the cap, so that one proves nothing.
    cap = ask_mod.gq.SYMBOL_LOOKUP_LIMIT
    graph.query("CREATE (:Function {id: 'fn', name: 'save', qualified_name: 'pkg.a.save', "
                "signature: 'save()', line_start: 1})")
    graph.query(
        "UNWIND range(1, $n) AS i "
        "CREATE (:Module {id: 'm' + toString(i), name: 'save', qualified_name: 'pkg' + toString(i) + '.save'})",
        {"n": cap},
    )
    # the case under test: the function is among the capped rows (LIMIT has no ORDER BY)
    assert "fn" in {n.properties["id"] for n in ask_mod.gq.find_symbol(graph, "save")}
    text = ask_mod.ask(graph, "who calls save")
    assert not text.startswith("callers of"), text
    assert f"matches at least {cap} symbols" in text, text


def test_ask_uses_a_class_named_as_a_place_to_pick_the_method(graph):
    # `in Store` says where save lives: a Class holds methods and has no CALLS edges of its own,
    # so it is a place here, not the subject ("callers of Store": none).
    graph.query(
        """
        CREATE (:Class {id:'c1', name:'Store', qualified_name:'pkg.svc.Store', line_start:1}),
               (:Class {id:'c2', name:'Cache', qualified_name:'pkg.svc.Cache', line_start:20}),
               (:Method {id:'s1', name:'save', qualified_name:'pkg.svc.Store.save', signature:'save()', line_start:3}),
               (:Method {id:'s2', name:'save', qualified_name:'pkg.svc.Cache.save', signature:'save()', line_start:22})
        """
    )
    text = ask_mod.ask(graph, "who calls save in Store")
    assert text.startswith("callers of pkg.svc.Store.save"), text


def test_trace_lists_the_tables_its_orm_models_map_to(graph):
    """`ask`'s trace answer names the tables the closure's ORM models map to (Class -MAPS_TO-> Table),
    on their own line: MAPS_TO says which table a model stands for, not whether it is read or written."""
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'svc', file_path:'svc.py'}),
               (f:Function {id:'f', name:'place_order', qualified_name:'svc.place_order', line_start:3}),
               (o:Class {id:'o', name:'Order', qualified_name:'models.Order', line_start:1}),
               (t:Table {id:'sql://db/table/orders', name:'orders'})
        CREATE (m)-[:HAS_FUNCTION]->(f), (f)-[:CALLS]->(o), (o)-[:MAPS_TO]->(t)
        """
    )
    text = compact.trace(graph, "place_order")
    assert "uses ORM models mapped to 1 table(s): orders" in text
    assert "reads " not in text and "writes " not in text
