"""Compact, budgeted answers (core/compact.py), name resolution, and `ask` (core/ask.py).

Seeds a small hand-built graph shaped like the Python ingestor's output: callables carry
`qualified_name`/`signature`/`line_start` but no file; their Module carries `file_path`.
"""

from __future__ import annotations

import pytest

from auryn.core import ask as ask_mod
from auryn.core import compact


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
    assert f"({5 - shown} direct, " in tail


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


def test_locate_ranks_exact_callables_first_and_hides_parameters_last(graph):
    _seed(graph)
    text = compact.locate(graph, "sanitize")
    body = [line for line in text.splitlines()[1:] if line.startswith("  ")]
    assert body[0] == "  L7  sanitize(label: str) -> str  Function"
    assert body[-1].endswith("sanitize  Parameter")
    assert "1 in tests hidden" in text.splitlines()[0]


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
    assert "      call L22: return sanitize(x)  (+1 more call at L24)" in lines
    # a module-level caller has no source: the code comes from the edge's site_code
    assert "      call L3: sanitize(DEFAULT)" in lines
    # each site line sits right under its caller's line
    assert lines[lines.index("      call L22: return sanitize(x)  (+1 more call at L24)") - 1].startswith("  L20  save(x)")


def test_callees_show_call_lines_in_the_center_file(graph):
    _seed_sites(graph)
    text = compact.calls(graph, "save", "callees", 1)
    assert "call lines are in pkg/svc.py" in text.splitlines()
    assert "      call L22: return sanitize(x)  (+1 more call at L24)" in text.splitlines()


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





def test_callers_of_an_override_include_calls_through_its_base_method(graph):
    """`self.matches(...)` in the base class resolves to BaseRoute.matches, but dispatch runs the
    override: Route.matches's callers include it, tagged with the base it goes through."""
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'routing', file_path:'pkg/routing.py'}),
               (base:Class {id:'base', name:'BaseRoute', qualified_name:'pkg.routing.BaseRoute'}),
               (sub:Class {id:'sub', name:'Route', qualified_name:'pkg.routing.Route'}),
               (bm:Method {id:'bm', name:'matches', qualified_name:'pkg.routing.BaseRoute.matches', line_start:10}),
               (sm:Method {id:'sm', name:'matches', qualified_name:'pkg.routing.Route.matches', line_start:30}),
               (call:Method {id:'call', name:'__call__', qualified_name:'pkg.routing.BaseRoute.__call__',
                             line_start:12, source:'def __call__(self, s):\\n    m = self.matches(s)'}),
               (direct:Function {id:'direct', name:'use', qualified_name:'pkg.routing.use', line_start:50})
        CREATE (m)-[:DEFINES]->(base), (m)-[:DEFINES]->(sub), (m)-[:HAS_FUNCTION]->(direct),
               (base)-[:HAS_METHOD]->(bm), (base)-[:HAS_METHOD]->(call), (sub)-[:HAS_METHOD]->(sm),
               (sub)-[:EXTENDS]->(base),
               (call)-[:CALLS {lines:[13]}]->(bm), (direct)-[:CALLS {lines:[51]}]->(sm)
        """
    )
    out = compact.calls(graph, "Route.matches", "callers")
    assert "2 callers" in out
    assert "1 call it through the base method pkg.routing.BaseRoute.matches" in out
    assert "BaseRoute.__call__" in out and "[via BaseRoute.matches]" in out
    assert "call L13: m = self.matches(s)" in out
    # the base method's own callers are unchanged (no reverse fan-out to overrides)
    assert "via" not in compact.calls(graph, "BaseRoute.matches", "callers")


def test_test_callers_dont_use_up_the_walk_limit(graph, monkeypatch):
    """A function with more test callers than the walk limit still shows its project callers."""
    from auryn.core import graph_queries as gq

    monkeypatch.setattr(gq, "DEFAULT_TRAVERSAL_LIMIT", 3)  # calls() walks 2x this: 6 nodes
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'lib', file_path:'pkg/lib.py'}),
               (mt:Module {id:'mt', name:'test_lib', file_path:'tests/test_lib.py'}),
               (f:Function {id:'f', name:'target', qualified_name:'pkg.lib.target', line_start:1}),
               (p:Function {id:'p', name:'prod', qualified_name:'pkg.lib.prod', line_start:9})
        CREATE (m)-[:HAS_FUNCTION]->(f), (m)-[:HAS_FUNCTION]->(p), (p)-[:CALLS]->(f)
        WITH mt, f
        UNWIND range(1, 20) AS i
        CREATE (t:Function {id:'t' + toString(i), name:'test_' + toString(i),
                            qualified_name:'tests.test_lib.test_' + toString(i), line_start:i})
        CREATE (mt)-[:HAS_FUNCTION]->(t), (t)-[:CALLS]->(f)
        """
    )
    out = compact.calls(graph, "target", "callers")
    assert "prod" in out and "1 callers in 1 file" in out
    assert "20 in tests hidden" in out and "walk stopped" not in out


def test_the_overflow_line_says_how_far_the_dropped_callers_are():
    """A bare `0 direct; requests.py x2` was read as two callers in requests.py (benchmark)."""
    def hit(i, path, depth):
        return compact.Hit(id=i, label="Function", props={"name": i}, path=path, line=1, depth=depth)

    far = [hit(f"f{i}", "starlette/requests.py", 2) for i in range(40)]
    text = compact.render(["callers of x"], far, budget=200, show_depth=True)
    assert "none direct, all 2+ hops away; starlette/requests.py x" in text
    mixed = [hit(f"d{i}", "a.py", 1) for i in range(30)] + far
    text = compact.render(["callers of x"], mixed, budget=200, show_depth=True)
    assert " direct, " in text and " 2+ hops away; " in text
