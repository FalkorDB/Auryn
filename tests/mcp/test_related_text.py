"""`related` answers in compact text by default: it follows calls and every other use unless told otherwise,
lists every node one line each (nothing cut), and names the links it did not follow."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from mcp.client import Client
from redis.exceptions import ResponseError

from auryn.core import compact
from auryn.core import graph_queries as gq
from auryn.mcp.server import create_server


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))


def _related(server, **args) -> str:
    async def run():
        async with Client(server) as client:
            return await client.call_tool("related", args)

    return asyncio.run(run()).content[0].text


def _seed(graph) -> None:
    # target <- helper <- cmd ; a file DEFINES target, a package HAS_FILE that file, and 30 other
    # files import the package: the structure a "follow any edge" walk used to flood the answer with.
    graph.query(
        "CREATE (t:Function {id: 'target', name: 'target', line_start: 3, line_end: 5}), "
        "(h:Function {id: 'helper', name: 'helper', line_start: 10, line_end: 13, "
        " source: 'func helper() {\\n  x := 1\\n  target()\\n}'}), "
        "(c:Function {id: 'cmd', name: 'cmd', line_start: 20, line_end: 22}), "
        "(h)-[:CALLS {lines: [12]}]->(t), (c)-[:CALLS {lines: [21]}]->(h), "
        "(f:File {id: 'f', name: 'a.go', path: 'pkg/a.go'}), (f)-[:DEFINES]->(t), (f)-[:DEFINES]->(h), "
        "(f)-[:DEFINES]->(c), (p:Package {id: 'p', name: 'pkg'}), (p)-[:HAS_FILE]->(f)"
    )
    graph.query("MATCH (p:Package {id: 'p'}) UNWIND range(1, 30) AS i "
                "CREATE (:File {id: 'u' + toString(i), name: 'u.go', path: 'other/u' + toString(i) + '.go'})"
                "-[:IMPORTS]->(p)")


def test_blank_edge_types_follow_no_structure(falkordb_connection, graph):
    _seed(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", max_depth=3)
    assert "2 callers in 1 file; 1 direct, 1 up to 3 hops" in text
    assert "L10  helper" in text and "call L12: target()" in text
    assert "L20  cmd (hop 2)" in text
    assert "other/u" not in text and "a.go\n" not in text.replace("pkg/a.go\n", "")  # no imports / files
    assert "other links here, not followed: DEFINES 1 -- pass edge_types=[...]" in text


def _seed_uses(graph) -> None:
    # class Store: `use` calls its `save`, `keep` takes a Store, Cache extends it, `main` calls `keep`, a test ran
    # `save`, and an endpoint of a kind no code here knows is served by it.
    graph.query(
        "CREATE (k:Class {id: 'Store', name: 'Store', file_path: 's.py', line_start: 1}), "
        "(save:Method {id: 'Store.save', name: 'save', file_path: 's.py', line_start: 2}), (k)-[:HAS_METHOD]->(save), "
        "(:Function {id: 'use', name: 'use', file_path: 'u.py', line_start: 1})-[:CALLS {lines: [2]}]->(save), "
        "(keep:Function {id: 'keep', name: 'keep', file_path: 'u.py', line_start: 5})-[:DEPENDS_ON]->(k), "
        "(:Class {id: 'Cache', name: 'Cache', file_path: 'c.py', line_start: 1})-[:EXTENDS]->(k), "
        "(:Function {id: 'main', name: 'main', file_path: 'm.py', line_start: 1})-[:CALLS {lines: [3]}]->(keep), "
        "(:Function {id: 't', name: 'test_save', file_path: 't.py'})-[:COVERS]->(save), "
        "(:Topic {id: 'topic', name: 'saves'})-[:BRAND_NEW_LINK]->(save), "
        "(:File {id: 'f', name: 's.py', path: 's.py'})-[:DEFINES]->(k)"
    )
    graph.query("MATCH (n) WHERE NOT n:Entity SET n:Entity")


def test_blank_edge_types_follow_every_use(falkordb_connection, graph):
    _seed_uses(graph)
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="Store")
    assert text.startswith("callers and other links of Store")
    assert "4 callers and other links in 2 files; 3 not by calls alone, tagged with the link" in text
    assert "use [calls save]\n      call L2" in text
    assert "keep [DEPENDS_ON Store]" in text and "Cache [EXTENDS Store; Class]" in text
    assert "saves [BRAND_NEW_LINK save; Topic]" in text  # no list of link types to add it to
    assert "test_save" not in text and "other links here, not followed: DEFINES 1 --" in text

    # one level further: `main` calls `keep`, which is no caller of Store
    text = _related(server, node_id="Store", max_depth=2)
    assert "main [reaches Store by CALLS/DEPENDS_ON] (hop 2)" in text
    got = json.loads(_related(server, node_id="Store", max_depth=2, format="json"))
    links = {r["id"]: r.get("links") for r in got["related"]}
    assert links["use"] is None and links["main"] == {"in": ["CALLS", "DEPENDS_ON"]}
    assert got["edge_types"] == ["BRAND_NEW_LINK", "CALLS", "DEPENDS_ON", "EXTENDS"]


def test_other_links_of_a_function(falkordb_connection, graph):
    _seed_uses(graph)
    server = create_server(falkordb_connection, graph.name)
    out = _related(server, node_id="keep", direction="out")
    assert "1 callees and other links in 1 file" in out and "Store [DEPENDS_ON; Class]" in out
    both = _related(server, node_id="keep", direction="both")
    assert "main [caller]" in both and "Store [DEPENDS_ON out; Class]" in both
    graph.query("MATCH (m:Function {id: 'main'}), (k:Function {id: 'keep'}) CREATE (k)-[:REFERENCES]->(m)")
    assert "main [REFERENCES out; caller]" in _related(server, node_id="keep", direction="both")
    save = _related(server, node_id="Store.save")
    assert "use" in save and "saves [BRAND_NEW_LINK; Topic]" in save
    assert "other links here, not followed: COVERS 1, HAS_METHOD 1" in save


def test_a_caller_that_also_takes_the_type_is_a_caller(falkordb_connection, graph):
    _seed_uses(graph)
    graph.query("MATCH (u:Function {id: 'use'}), (k:Class {id: 'Store'}) CREATE (u)-[:DEPENDS_ON]->(k)")
    assert "use [calls save]" in _related(create_server(falkordb_connection, graph.name), node_id="Store")


def test_callers_come_before_other_links_at_the_limit(falkordb_connection, graph):
    _seed_uses(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="Store", limit=1)
    assert "use [calls save]" in text and "keep" not in text and "walk stopped at limit=1" in text


def test_a_function_that_calls_itself_is_its_own_caller(falkordb_connection, graph):
    graph.query("CREATE (f:Function {id: 'f', name: 'walk', file_path: 'w.py', line_start: 1}), (f)-[:CALLS {lines: [3]}]->(f)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="f", max_depth=2)
    assert "1 callers in 1 file" in text and "L1  walk\n      call L3" in text


def test_named_edge_types_are_followed(falkordb_connection, graph):
    _seed(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id="p", edge_types=["IMPORTS"])
    assert text.startswith("IMPORTS links (in) of pkg") and "30 nodes in 30 files" in text
    assert "not followed" not in text  # the caller chose the links


def test_the_links_not_followed_are_listed_in_one_order():
    # Equal counts come back from the graph in any order, and the same question should get the same text.
    class Links:
        def ro_query(self, *_args, **_kwargs):
            return SimpleNamespace(result_set=self.rows)

    links = Links()
    links.rows = [("IMPORTS", 3), ("HAS_FUNCTION", 1), ("DEFINES", 1)]
    first = compact._other_links(links, "n", "in", ["CALLS"])
    links.rows = [("DEFINES", 1), ("HAS_FUNCTION", 1), ("IMPORTS", 3)]
    assert first == compact._other_links(links, "n", "in", ["CALLS"]) and "IMPORTS 3, DEFINES 1, HAS_FUNCTION 1 --" in first


def test_nothing_is_cut(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 150) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller' + toString(i), "
                "file_path: 'src/f' + toString(i) + '.go', line_start: i})-[:CALLS {lines: [i]}]->(t)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="target")
    assert "150 callers in 150 files" in text
    assert all(f"caller{i}" in text for i in range(1, 151)) and "more" not in text


def test_a_walk_that_hits_the_limit_says_so(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 5) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller' + toString(i)})-[:CALLS]->(t)")
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", limit=3)
    assert "walk stopped at limit=3 nodes -- raise `limit`" in text


def test_a_class_answers_with_the_calls_of_its_methods(falkordb_connection, graph):
    # A class is not called itself: its callers are the callers of its methods (tagged with the
    # method they reach); calls between its own methods are left out.
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), "
        "(m1:Method {id: 'K.a', name: 'a', file_path: 'k.ts', line_start: 2}), "
        "(m2:Method {id: 'K.b', name: 'b', file_path: 'k.ts', line_start: 5}), "
        "(k)-[:HAS_METHOD]->(m1), (k)-[:HAS_METHOD]->(m2), (m1)-[:CALLS]->(m2), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9}), "
        "(u)-[:CALLS]->(m1), (u)-[:CALLS]->(m2)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K")
    assert "1 callers in 1 file; of it and its 2 methods/functions (links between them left out)" in text
    assert "L9  use [calls a, b]" in text
    assert "L2  a" not in text  # its own method calling another is not a caller of the class


def test_a_module_that_holds_only_classes_answers_with_their_callers(falkordb_connection, graph):
    # Python: Module -HAS_TYPE-> Class -HAS_METHOD-> Method, and a nested class one step further. A call
    # to a class without an `__init__` is an edge to the class itself.
    graph.query(
        "CREATE (m:Module {id: 'm', name: 'store', file_path: 'app/store.py'}), "
        "(s:Class {id: 'Store', name: 'Store'}), (m)-[:HAS_TYPE]->(s), "
        "(save:Method {id: 'Store.save', name: 'save'}), (s)-[:HAS_METHOD]->(save), "
        "(n:Class {id: 'Row', name: 'Row'}), (s)-[:HAS_NESTED_TYPE]->(n), "
        "(pack:Method {id: 'Row.pack', name: 'pack'}), (n)-[:HAS_METHOD]->(pack), "
        "(c:Class {id: 'Config', name: 'Config'}), (m)-[:HAS_TYPE]->(c), "
        "(u1:Function {id: 'u1', name: 'saver', file_path: 'app/a.py', line_start: 1})-[:CALLS]->(save), "
        "(u2:Function {id: 'u2', name: 'packer', file_path: 'app/a.py', line_start: 2})-[:CALLS]->(pack), "
        "(u3:Function {id: 'u3', name: 'maker', file_path: 'app/a.py', line_start: 3})-[:CALLS]->(c)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="m")
    assert "3 callers in 1 file; of it and its 2 methods/functions" in text
    assert "saver [calls save]" in text and "packer [calls pack]" in text and "maker [calls Config]" in text


def test_a_plsql_package_answers_with_the_callers_of_its_procedures(falkordb_connection, graph):
    graph.query(
        "CREATE (p:Package {id: 'pkg', name: 'BILLING'}), (x:Procedure {id: 'x', name: 'CHARGE'}), "
        "(p)-[:HAS_PROCEDURE]->(x), (:Procedure {id: 'y', name: 'NIGHTLY'})-[:CALLS]->(x)"
    )
    assert "NIGHTLY [calls CHARGE]" in _related(create_server(falkordb_connection, graph.name), node_id="pkg")


def _seed_go_package(graph) -> None:
    # Two files of one Go package. Each File DEFINES the Package they share, and the Package HAS the
    # functions of both. `Store` is declared in a.go; its method `Flush` is written in b.go.
    graph.query(
        "CREATE (a:File {id: 'a.go', name: 'a.go', path: 'store/a.go'}), "
        "(b:File {id: 'b.go', name: 'b.go', path: 'store/b.go'}), "
        "(p:Package {id: 'p', name: 'store'}), (a)-[:DEFINES]->(p), (b)-[:DEFINES]->(p), "
        "(open:Function {id: 'open', name: 'Open'}), (a)-[:DEFINES]->(open), (p)-[:HAS_FUNCTION]->(open), "
        "(shut:Function {id: 'shut', name: 'Shut'}), (b)-[:DEFINES]->(shut), (p)-[:HAS_FUNCTION]->(shut), "
        "(s:Struct {id: 's', name: 'Store'}), (a)-[:DEFINES]->(s), (s)-[:DEFINED_IN]->(a), (p)-[:HAS_TYPE]->(s), "
        "(flush:Method {id: 'flush', name: 'Flush'}), (b)-[:DEFINES]->(flush), (s)-[:HAS_METHOD]->(flush), "
        "(:Function {id: 'u1', name: 'opener'})-[:CALLS]->(open), "
        "(:Function {id: 'u2', name: 'shutter'})-[:CALLS]->(shut), "
        "(:Function {id: 'u3', name: 'flusher'})-[:CALLS]->(flush)"
    )


@pytest.mark.parametrize("node_id, callers", [
    ("a.go", {"opener"}),  # not the callers of what b.go defines, though the files share a package
    ("b.go", {"shutter", "flusher"}),
    ("s", {"flusher"}),
    ("p", {"opener", "shutter", "flusher"}),
])
def test_a_file_answers_for_itself_not_for_its_package(falkordb_connection, graph, node_id, callers):
    _seed_go_package(graph)
    text = _related(create_server(falkordb_connection, graph.name), node_id=node_id)
    assert {n for n in ("opener", "shutter", "flusher") if n in text} == callers


def test_a_file_only_its_types_point_at(falkordb_connection, graph):
    # Kotlin, C#, Ruby, Swift: the File defines nothing itself, its types are DEFINED_IN it. A method of
    # that type written in another file (a reopened Ruby class) carries that file's path.
    graph.query(
        "CREATE (f:File {id: 'f', name: 'cart.rb', path: 'lib/cart.rb'}), (c:Class {id: 'c', name: 'Cart'}), "
        "(c)-[:DEFINED_IN]->(f), (here:Method {id: 'here', name: 'add', file_path: 'lib/cart.rb'}), "
        "(there:Method {id: 'there', name: 'ship', file_path: 'lib/cart_ship.rb'}), "
        "(none:Method {id: 'none', name: 'drop'}), "
        "(c)-[:HAS_METHOD]->(here), (c)-[:HAS_METHOD]->(there), (c)-[:HAS_METHOD]->(none), "
        "(:Function {id: 'u1', name: 'adder'})-[:CALLS]->(here), "
        "(:Function {id: 'u2', name: 'shipper'})-[:CALLS]->(there), "
        "(:Function {id: 'u3', name: 'dropper'})-[:CALLS]->(none)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="f")
    assert "adder [calls add]" in text and "dropper [calls drop]" in text and "shipper" not in text


def test_a_file_answers_for_the_functions_that_carry_its_path(falkordb_connection, graph):
    # Ruby: a top-level `def` hangs off the Project and a method of a reopened class off the class, whose
    # File is the one that opened it first. Only `file_path` (Roslyn: `file`) says they are in tasks.rb.
    # Another project of the graph has a tasks.rb too, and its id starts with this one's.
    graph.query(
        "CREATE (p:Project {id: 'ruby://shop', name: 'shop'}), (q:Project {id: 'ruby://shop.admin', name: 'admin'}), "
        "(f:File {id: 'ruby://shop/file/tasks.rb', name: 'tasks.rb', path: 'tasks.rb'}), (p)-[:HAS_FILE]->(f), "
        "(g:File {id: 'ruby://shop.admin/file/tasks.rb', name: 'tasks.rb', path: 'tasks.rb'}), (q)-[:HAS_FILE]->(g), "
        "(run:Function {id: 'ruby://shop.func.run()', name: 'run', file_path: 'tasks.rb'}), "
        "(p)-[:HAS_FUNCTION]->(run), "
        "(c:Class {id: 'ruby://shop/class/cart', name: 'Cart'}), "
        "(ship:Method {id: 'ruby://shop/class/cart.func.ship()', name: 'ship', file_path: 'tasks.rb'}), "
        "(add:Method {id: 'ruby://shop/class/cart.func.add()', name: 'add', file_path: 'cart.rb'}), "
        "(pay:Method {id: 'ruby://shop/class/cart.func.pay()', name: 'pay', file: 'tasks.rb'}), "
        "(c)-[:HAS_METHOD]->(ship), (c)-[:HAS_METHOD]->(add), (c)-[:HAS_METHOD]->(pay), "
        "(wipe:Function {id: 'ruby://shop.admin.func.wipe()', name: 'wipe', file_path: 'tasks.rb'}), "
        "(:Function {id: 'u1', name: 'runner'})-[:CALLS]->(run), "
        "(:Function {id: 'u2', name: 'shipper'})-[:CALLS]->(ship), "
        "(:Function {id: 'u3', name: 'adder'})-[:CALLS]->(add), "
        "(:Function {id: 'u4', name: 'payer'})-[:CALLS]->(pay), "
        "(:Function {id: 'u5', name: 'wiper'})-[:CALLS]->(wipe)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="ruby://shop/file/tasks.rb")
    assert {n for n in ("runner", "shipper", "adder", "payer", "wiper") if n in text} == {"runner", "shipper", "payer"}


@pytest.mark.parametrize("project", ["ruby://shop", "swift://shop", "csharp://shop/api"])
def test_a_linked_function_does_not_hide_those_that_only_carry_the_path(falkordb_connection, graph, project):
    # These readers link no function to its File today. Should one start to, the others must still be found.
    graph.query(
        "CREATE (f:File {id: $p + '/file/a.src', name: 'a.src', path: 'a.src'}), "
        "(tied:Method {id: $p + '/class/cart.func.tied()', name: 'tied', file_path: 'a.src'}), "
        "(tied)-[:DEFINED_IN]->(f), (loose:Method {id: $p + '/class/cart.func.loose()', name: 'loose', "
        "file_path: 'a.src'}), (:Function {id: 'u1', name: 'puller'})-[:CALLS]->(tied), "
        "(:Function {id: 'u2', name: 'pusher'})-[:CALLS]->(loose)", {"p": project}
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id=f"{project}/file/a.src")
    assert "puller [calls tied]" in text and "pusher [calls loose]" in text


def test_another_projects_functions_do_not_fill_the_reply(graph, monkeypatch):
    # Both projects have a `lib/util.rb`. The other one's nine functions are over the most a file may hold.
    monkeypatch.setattr(gq, "_MAX_MEMBERS", 5)
    for project, functions in (("ruby://other", 9), ("ruby://shop", 1), ("ruby://shop/api", 9)):
        graph.query("CREATE (:Project:Entity {id: $p}), "
                    "(:File:Entity {id: $p + '/file/lib/util.rb', path: 'lib/util.rb'}) "
                    "WITH 1 AS one UNWIND range(1, $n) AS i "
                    "CREATE (:Function:Entity {id: $p + '/f' + toString(i), name: 'f', file_path: 'lib/util.rb'})"
                    "<-[:CALLS]-(:Function:Entity {id: $p + '/c' + toString(i), name: 'c'})",
                    {"p": project, "n": functions})
    answer, _own = gq.related_uses(graph, "ruby://shop/file/lib/util.rb")
    assert [r["id"] for r in answer["related"]] == ["ruby://shop/c1"] and "hint" not in answer


@pytest.mark.parametrize("project, searched", [
    ("ruby://shop", True), ("swift://shop", True), ("csharp://shop/api", True),
    ("go://shop", False), ("java://shop", False), ("kotlin://shop", False), ("docker://shop", False),
])
def test_functions_are_searched_by_path_only_where_a_path_is_all_they_have(graph, project, searched):
    # The search reads every Function and Method of the graph. The File here holds one type and no function.
    file_id = f"{project}/file/a.src"
    graph.query("CREATE (f:File {id: $id, name: 'a.src', path: 'a.src'}), "
                "(:Interface {id: 'i', name: 'Store'})-[:DEFINED_IN]->(f)", {"id": file_id})
    counting = _Counting(graph)
    gq.related_uses(counting, file_id, limit=10)
    assert any("m.file_path = $path OR" in query for query in counting.texts) is searched


def test_a_julia_file_answers_for_the_functions_its_methods_belong_to(falkordb_connection, graph):
    graph.query(
        "CREATE (f:File {id: 'julia://geo/file/area.jl', name: 'area.jl', path: 'area.jl'}), "
        "(fn:Function {id: 'julia://geo.func.area', name: 'area'}), "
        "(m:Method {id: 'julia://geo.func.area(circle)', name: 'area'}), "
        "(fn)-[:HAS_METHOD]->(m), (m)-[:DEFINED_IN]->(f), "
        "(:Method {id: 'julia://geo.func.report()', name: 'report'})-[:CALLS]->(fn)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="julia://geo/file/area.jl")
    assert "report [calls area]" in text


def test_a_kotlin_file_says_its_functions_are_not_linked_to_it(falkordb_connection, graph):
    # The top-level `fun` hangs off the package and carries no file: `boot` can't be found from the File.
    graph.query(
        "CREATE (f:File {id: 'kotlin://shop/file/Util.kt', name: 'Util.kt', path: 'Util.kt'}), "
        "(p:Package {id: 'kotlin://shop/package/shop', name: 'shop'}), (p)-[:HAS_FILE]->(f), "
        "(t:Function {id: 'kotlin://shop/package/shop.fn.tax()', name: 'tax'}), (p)-[:HAS_FUNCTION]->(t), "
        "(:Function {id: 'kotlin://shop/package/shop.fn.boot()', name: 'boot'})-[:CALLS]->(t)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="kotlin://shop/file/Util.kt")
    assert "no callers found" in text and "in the graph -- ask for one by name, or for their package" in text
    assert "no callers in the graph" not in text
    assert "not linked" not in _related(server, node_id="kotlin://shop/package/shop")


def test_a_kotlin_file_whose_functions_are_linked_says_nothing_about_them(falkordb_connection, graph):
    # A graph whose reader links a top-level `fun` to its File. Cart.kt holds a class and no such function.
    graph.query(
        "CREATE (f:File {id: 'kotlin://shop/file/Util.kt', name: 'Util.kt', path: 'Util.kt'}), "
        "(m:File {id: 'kotlin://shop/file/Main.kt', name: 'Main.kt', path: 'Main.kt'}), "
        "(c:File {id: 'kotlin://shop/file/Cart.kt', name: 'Cart.kt', path: 'Cart.kt'}), "
        "(t:Function {id: 'kotlin://shop/package/shop.fn.tax()', name: 'tax'}), (t)-[:DEFINED_IN]->(f), "
        "(b:Function {id: 'kotlin://shop/package/shop.fn.boot()', name: 'boot'}), (b)-[:DEFINED_IN]->(m), "
        "(b)-[:CALLS]->(t), (:Class {id: 'kotlin://shop/package/shop/class/cart', name: 'Cart'})-[:DEFINED_IN]->(c)"
    )
    server = create_server(falkordb_connection, graph.name)
    util = _related(server, node_id="kotlin://shop/file/Util.kt")
    assert "boot [calls tax]" in util and "not linked" not in util
    cart = _related(server, node_id="kotlin://shop/file/Cart.kt")
    assert "no callers in the graph" in cart and "not linked" not in cart

    # one function without a File: it may be Cart.kt's, but the functions of Util.kt are still known
    graph.query("CREATE (:Function {id: 'kotlin://shop/package/shop.fn.old()', name: 'old'})")
    assert "not linked" in _related(server, node_id="kotlin://shop/file/Cart.kt")
    assert "not linked" not in _related(server, node_id="kotlin://shop/file/Util.kt")


@pytest.mark.parametrize("link", ["HAS_MODULE", "HAS_SUBMODULE"])  # Ruby; Rust and Julia
def test_a_module_holds_the_modules_nested_in_it(falkordb_connection, graph, link):
    # billing.rb: `module Billing; def self.open`. charges.rb: `module Billing; module Charges; def self.run`.
    graph.query(
        "CREATE (a:File {id: 'ruby://shop/file/billing.rb', name: 'billing.rb', path: 'billing.rb'}), "
        "(b:File {id: 'ruby://shop/file/charges.rb', name: 'charges.rb', path: 'charges.rb'}), "
        "(m:Module {id: 'ruby://shop/module/billing', name: 'Billing'}), (m)-[:DEFINED_IN]->(a), "
        "(n:Module {id: 'ruby://shop/module/billing.charges', name: 'Charges'}), (n)-[:DEFINED_IN]->(b), "
        f"(m)-[:{link}]->(n), "
        "(open:Method {id: 'ruby://shop/module/billing.func.open()', name: 'open', file_path: 'billing.rb'}), "
        "(run:Method {id: 'ruby://shop/module/billing.charges.func.run()', name: 'run', file_path: 'charges.rb'}), "
        "(m)-[:HAS_METHOD]->(open), (n)-[:HAS_METHOD]->(run), "
        "(:Function {id: 'u1', name: 'opener'})-[:CALLS]->(open), "
        "(:Function {id: 'u2', name: 'charger'})-[:CALLS]->(run)"
    )
    server = create_server(falkordb_connection, graph.name)
    module = _related(server, node_id="ruby://shop/module/billing")
    assert "opener [calls open]" in module and "charger [calls run]" in module
    # a file still answers for itself: the nested module is written in the other one
    first = _related(server, node_id="ruby://shop/file/billing.rb")
    assert "opener [calls open]" in first and "charger" not in first
    second = _related(server, node_id="ruby://shop/file/charges.rb")
    assert "charger [calls run]" in second and "opener" not in second


@pytest.mark.parametrize("node_id", ["t0", "f"])
def test_members_nested_deep_are_not_left_out(graph, node_id):
    # a class in a class, twelve deep, each with a method that has a caller; the file only defines the outer one
    graph.query("CREATE (:File:Entity {id: 'f', path: 'a.ts'})-[:DEFINES]->(:Class:Entity {id: 't0', name: 't0'})")
    for i in range(1, 13):
        graph.query("MATCH (outer:Class {id: 't' + toString($i - 1)}) CREATE (outer)-[:HAS_NESTED_TYPE]->"
                    "(:Class:Entity {id: 't' + toString($i)})-[:HAS_METHOD]->(:Method:Entity {id: 'm' + toString($i)})"
                    "<-[:CALLS]-(:Function:Entity {id: 'c' + toString($i)})", {"i": i})
    answer, _own = gq.related_uses(graph, node_id)
    assert {r["id"] for r in answer["related"]} == {f"c{i}" for i in range(1, 13)} and answer["through_members"] == 12


def test_a_file_linked_to_its_nested_types_too_answers_for_all_their_methods(graph):
    # The file DEFINES the outer class and the two in it: only the outer one is where the walk starts.
    graph.query("CREATE (f:File:Entity {id: 'f', path: 'a.cpp'}), (a:Class:Entity {id: 'a'}), "
                "(b:Class:Entity {id: 'b'}), (c:Class:Entity {id: 'c'}), (a)-[:HAS_NESTED_TYPE]->(b)-[:HAS_NESTED_TYPE]->(c) "
                "WITH f, [a, b, c] AS types UNWIND types AS t CREATE (f)-[:DEFINES]->(t), "
                "(t)-[:HAS_METHOD]->(:Method:Entity {id: 'm' + t.id})<-[:CALLS]-(:Function:Entity {id: 'u' + t.id})")
    answer, _own = gq.related_uses(graph, "f")
    assert {r["id"] for r in answer["related"]} == {"ua", "ub", "uc"} and answer["through_members"] == 3


def test_a_header_with_a_forward_declaration_does_not_hold_the_class(falkordb_connection, graph):
    # store.h: `class IStore { virtual int read() = 0; };`. service.h: `class IStore;`. The class is DEFINED_IN
    # both. No file has a body for `read`: the header that declares it is the only one it can belong to.
    graph.query(
        "CREATE (a:File {id: 'cpp://db/file/store.h', name: 'store.h', path: 'store.h'}), "
        "(b:File {id: 'cpp://db/file/service.h', name: 'service.h', path: 'service.h'}), "
        "(c:Class {id: 'cpp://db.class.istore', name: 'IStore'}), (c)-[:DEFINED_IN]->(a), (c)-[:DEFINED_IN]->(b), "
        "(a)-[:DEFINES]->(c), (b)-[:DECLARES]->(c), "
        "(r:Method {id: 'cpp://db.class.istore.method.read()', name: 'read'}), (c)-[:HAS_METHOD]->(r), "
        "(a)-[:DECLARES]->(r), (:Function {id: 'cpp://db.func.load()', name: 'load'})-[:CALLS]->(r)"
    )
    server = create_server(falkordb_connection, graph.name)
    assert "load [calls read]" in _related(server, node_id="cpp://db/file/store.h")
    assert "no callers in the graph" in _related(server, node_id="cpp://db/file/service.h")


def test_a_header_answers_for_the_functions_it_declares(falkordb_connection, graph):
    # api.h: `int parse(void);` and `struct ctx;`. api.c has the body, and a helper of its own.
    graph.query(
        "CREATE (h:File {id: 'c://app/file/api.h', name: 'api.h', path: 'api.h'}), "
        "(c:File {id: 'c://app/file/api.c', name: 'api.c', path: 'api.c'}), "
        "(parse:Function {id: 'c://app/func/parse', name: 'parse', file_path: 'api.c'}), "
        "(h)-[:DECLARES]->(parse), (c)-[:DEFINES]->(parse), "
        "(skip:Function {id: 'c://app/func/skip', name: 'skip', file_path: 'api.c'}), (c)-[:DEFINES]->(skip), "
        "(s:Struct {id: 'c://app/struct/ctx', name: 'ctx'}), (h)-[:DECLARES]->(s), (c)-[:DEFINES]->(s), "
        "(:Function {id: 'c://app/func/boot', name: 'boot'})-[:CALLS]->(parse), "
        "(:Function {id: 'c://app/func/tick', name: 'tick'})-[:CALLS]->(skip)"
    )
    server = create_server(falkordb_connection, graph.name)
    header = _related(server, node_id="c://app/file/api.h")
    assert "boot [calls parse]" in header and "tick" not in header
    body = _related(server, node_id="c://app/file/api.c")
    assert "boot [calls parse]" in body and "tick [calls skip]" in body


def test_a_node_that_holds_too_much_keeps_its_own_calls_and_says_so(falkordb_connection, graph, monkeypatch):
    # With its member list cut, `f1` calling `f4` would look like a call from outside.
    graph.query(
        "CREATE (m:Module {id: 'ts://app/module/a.ts', name: 'a.ts'}), (setup:Function {id: 'setup', name: 'setup'}), "
        "(m)-[:CALLS]->(setup), (:Function {id: 'outside', name: 'outside'})-[:CALLS]->(m)"
    )
    graph.query("MATCH (m:Module {id: 'ts://app/module/a.ts'}) UNWIND range(1, 4) AS i "
                "CREATE (m)-[:HAS_FUNCTION]->(:Function {id: 'f' + toString(i), name: 'f' + toString(i)})")
    graph.query("MATCH (a:Function {id: 'f1'}), (b:Function {id: 'f4'}) "
                "CREATE (a)-[:CALLS]->(b), (:Function {id: 'inner', name: 'inner'})-[:CALLS]->(a)")
    server = create_server(falkordb_connection, graph.name)
    says = "it holds more than 3 functions and types"
    whole = _related(server, node_id="ts://app/module/a.ts")
    assert "inner [calls f1]" in whole and "outside" in whole and "holds more than" not in whole

    monkeypatch.setattr(gq, "_MAX_MEMBERS", 3)
    text = _related(server, node_id="ts://app/module/a.ts")
    assert "outside" in text and says in text and "inner" not in text and "f1" not in text
    assert "setup" in _related(server, node_id="ts://app/module/a.ts", direction="out")
    assert says in json.loads(_related(server, node_id="ts://app/module/a.ts", format="json"))["hint"]


def test_only_what_is_in_the_file_counts_as_too_much(falkordb_connection, graph, monkeypatch):
    # Ruby: a.rb opens `module Billing` first, so the module is DEFINED_IN it; b.rb adds most of its methods.
    graph.query(
        "CREATE (f:File {id: 'ruby://shop/file/a.rb', name: 'a.rb', path: 'a.rb'}), "
        "(m:Module {id: 'ruby://shop/module/billing', name: 'Billing'}), (m)-[:DEFINED_IN]->(f), "
        "(open:Method {id: 'ruby://shop/module/billing.func.open()', name: 'open', file_path: 'a.rb'}), "
        "(m)-[:HAS_METHOD]->(open), (:Function {id: 'u1', name: 'opener'})-[:CALLS]->(open)"
    )
    graph.query("MATCH (m:Module {id: 'ruby://shop/module/billing'}) UNWIND range(1, 5) AS i "
                "CREATE (m)-[:HAS_METHOD]->(:Method {id: 'ruby://shop/module/billing.func.b' + toString(i) + '()', "
                "name: 'b' + toString(i), file_path: 'b.rb'})")
    monkeypatch.setattr(gq, "_MAX_MEMBERS", 3)
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="ruby://shop/file/a.rb")
    assert "opener [calls open]" in text and "holds more than" not in text
    assert "holds more than 3" in _related(server, node_id="ruby://shop/module/billing")


def test_a_project_is_not_answered_for_what_it_holds(falkordb_connection, graph):
    # Python: a Project HAS its top-level modules, while its packages hang off HAS_PACKAGE. `worker` is code of
    # the project itself, not a caller from outside.
    graph.query(
        "CREATE (p:Project {id: 'python://app', name: 'app'}), (m:Module {id: 'python://app/cli', name: 'cli'}), "
        "(p)-[:HAS_MODULE]->(m), (main:Function {id: 'python://app/cli.main', name: 'main'}), "
        "(m)-[:HAS_FUNCTION]->(main), (k:Package {id: 'python://app/jobs', name: 'jobs'}), (p)-[:HAS_PACKAGE]->(k), "
        "(w:Function {id: 'python://app/jobs.worker', name: 'worker'}), (k)-[:HAS_FUNCTION]->(w), (w)-[:CALLS]->(main)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="python://app")
    assert "no callers found" in text and "worker" not in text
    assert "it is a whole project" in text and "ask for one of its modules, files or classes" in text
    assert "it is a whole project" in json.loads(_related(server, node_id="python://app", format="json"))["hint"]
    # a blank `edge_types` would add nothing here
    assert "leave `edge_types` blank" not in _related(server, node_id="python://app", edge_types=["CALLS"])
    assert "worker [calls main]" in _related(server, node_id="python://app/cli")


@pytest.mark.parametrize("node_id, parts", [
    ("go://app/module/app", "packages"), ("java://app/module/core", "packages"), ("java://app/package/com", "packages"),
    ("rust://app/package/app", "crates"), ("cpp://app/namespace/app", "namespaces"),
])
def test_a_node_made_of_packages_says_to_ask_for_one(falkordb_connection, graph, node_id, parts):
    # A go.mod module HAS its packages and nothing else, so it read as "no callers in the graph". A Gradle module may
    # hold a class of the default package too: `Run`, in one of its packages, is not a caller from outside.
    graph.query(
        "CREATE (g:Module {id: 'go://app/module/app', name: 'app'}), (j:Module {id: 'java://app/module/core', name: 'core'}), "
        "(com:Package {id: 'java://app/package/com', name: 'com'}), (c:Package {id: 'rust://app/package/app', name: 'app'}), "
        "(n:Namespace {id: 'cpp://app/namespace/app', name: 'app'}), (main:Class {id: 'Main', name: 'Main'}), "
        "(j)-[:HAS_TYPE]->(main), (j)-[:HAS_PACKAGE]->(com), (part:Package {id: 'part', name: 'part'}), "
        "(g)-[:HAS_PACKAGE]->(part), (com)-[:HAS_SUBPACKAGE]->(part), (c)-[:HAS_TARGET]->(part), "
        "(n)-[:HAS_SUBNAMESPACE]->(part), (run:Function {id: 'run', name: 'Run'}), (part)-[:HAS_FUNCTION]->(run), "
        "(run)-[:CALLS]->(main), (:Function {id: 'use', name: 'use'})-[:CALLS]->(run)"
    )
    server = create_server(falkordb_connection, graph.name)
    says = f"it is made of {parts}, so only its own links are here -- ask for one of its {parts}, files or classes"
    text = _related(server, node_id=node_id)
    assert "no callers found" in text and says in text and "Run" not in text
    assert says in json.loads(_related(server, node_id=node_id, format="json"))["hint"]
    assert "use [calls Run]" in _related(server, node_id="part")


def test_a_package_answers_for_itself_when_it_has_sub_packages(falkordb_connection, graph):
    graph.query(
        "CREATE (p:Package {id: 'p', name: 'jobs'}), (p)-[:HAS_SUBPACKAGE]->(:Package {id: 'q', name: 'cron'}), "
        "(run:Function {id: 'run', name: 'run'}), (p)-[:HAS_FUNCTION]->(run), "
        "(:Function {id: 'use', name: 'use'})-[:CALLS]->(run)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="p")
    assert "use [calls run]" in text and "made of" not in text


def test_naming_calls_on_a_class_says_that_its_methods_are_left_out(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K'}), (a:Method {id: 'K.a', name: 'a'}), (k)-[:HAS_METHOD]->(a), "
        "(:Function {id: 'use', name: 'use'})-[:CALLS]->(a)"
    )
    server = create_server(falkordb_connection, graph.name)
    named = _related(server, node_id="K", edge_types=["CALLS"])
    assert "use" not in named.split("(its own calls only")[0] and "leave `edge_types` blank" in named
    assert "its own calls only" not in _related(server, node_id="K")
    assert "its own calls only" not in _related(server, node_id="K.a", edge_types=["CALLS"])


def test_a_module_keeps_its_own_top_level_calls(falkordb_connection, graph):
    # app.py calls `setup` at the top level and `main` under `if __name__ == ...`; `main` calls `serve`.
    # A Module stores no source: the edge carries the code of its call lines.
    graph.query(
        "CREATE (m:Module {id: 'app', name: 'app', file_path: 'app.py'}), "
        "(main:Function {id: 'main', name: 'main', file_path: 'app.py', line_start: 5, "
        " source: 'def main():\\n    serve(80)'}), (m)-[:HAS_FUNCTION]->(main), "
        "(setup:Function {id: 'setup', name: 'setup', file_path: 'lib.py', line_start: 1}), "
        "(serve:Function {id: 'serve', name: 'serve', file_path: 'lib.py', line_start: 9}), "
        "(m)-[:CALLS {lines: [3], site_code: ['3:setup(debug=True)']}]->(setup), "
        "(m)-[:CALLS {lines: [9], site_code: ['9:main()']}]->(main), (main)-[:CALLS {lines: [6]}]->(serve)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="app", direction="out")
    assert "2 callees in 1 file; of it and its 1 methods/functions" in text  # `main` is the module's own
    assert "setup [called by app]\n      call L3: setup(debug=True)" in text
    assert "serve [called by main]\n      call L6: serve(80)" in text
    assert "setup" not in _related(server, node_id="app")  # and none of them calls the module


def test_a_big_answer_is_not_cut_at_the_budget_cap(falkordb_connection, graph):
    # `budget` tops out at 200,000 characters, and `related` has no `budget` to ask for the rest with.
    graph.query("CREATE (:Function {id: 'target', name: 'target'})")
    graph.query("MATCH (t:Function {id: 'target'}) UNWIND range(1, 2500) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'caller_' + $pad + toString(i), "
                "file_path: 'src/f.go', line_start: i})-[:CALLS]->(t)", {"pad": "x" * 90})
    text = _related(create_server(falkordb_connection, graph.name), node_id="target", limit=3000)
    assert len(text) > 200_000 and text.count("caller_") == 2500
    assert "budget" not in text and " more" not in text


def test_both_directions_say_which_is_which(falkordb_connection, graph):
    graph.query(
        "CREATE (mid:Function {id: 'mid', name: 'mid', file_path: 'mid.go', line_start: 10, "
        " source: 'func mid() {\\n  down()\\n  loop()\\n}'}), "
        "(up:Function {id: 'up', name: 'up', file_path: 'up.go', line_start: 1, source: 'func up() {\\n  mid()\\n}'}), "
        "(down:Function {id: 'down', name: 'down', file_path: 'down.go', line_start: 1}), "
        "(loop:Function {id: 'loop', name: 'loop', file_path: 'loop.go', line_start: 1, "
        " source: 'func loop() {\\n  mid()\\n}'}), "
        "(up)-[:CALLS {lines: [2]}]->(mid), (mid)-[:CALLS {lines: [11]}]->(down), "
        "(mid)-[:CALLS {lines: [12]}]->(loop), (loop)-[:CALLS {lines: [2]}]->(mid)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="mid", direction="both")
    assert "up [caller]\n      call L2: mid()" in text
    assert "down [callee]\n      call mid.go:11: down()" in text  # the line is in the center's file
    assert "loop [caller and callee]\n      call L2: mid()\n      call mid.go:12: loop()" in text


def test_a_node_nearer_in_one_direction_is_not_said_to_be_near_in_both(falkordb_connection, graph):
    # up -> mid -> x -> up: `x` is called by `mid`, and calls it only through `up`. `keep` takes a `mid`, which
    # calls it through `x`.
    graph.query(
        "CREATE (mid:Function {id: 'mid', name: 'mid'}), (up:Function {id: 'up', name: 'up'}), "
        "(x:Function {id: 'x', name: 'x'}), (keep:Function {id: 'keep', name: 'keep'}), (up)-[:CALLS]->(mid), "
        "(mid)-[:CALLS]->(x), (x)-[:CALLS]->(up), (x)-[:CALLS]->(keep), (keep)-[:DEPENDS_ON]->(mid)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="mid", direction="both", max_depth=2)
    assert "x [caller at hop 2 and callee at hop 1]" in text and "up [caller at hop 1 and callee at hop 2]" in text
    assert "keep [DEPENDS_ON in at hop 1; callee at hop 2]" in text
    got = json.loads(_related(server, node_id="mid", direction="both", max_depth=2, format="json"))["related"]
    recs = {r["id"]: r for r in got}
    assert recs["x"]["hop"] == 1 and recs["x"]["hops"] == {"in": 2, "out": 1}
    assert "hops" not in {r["id"]: r for r in gq.related_uses(graph, "mid", "in", 2)[0]["related"]}["x"]


def test_both_directions_of_a_class_keep_the_member_each_one_goes_with(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), "
        "(a:Method {id: 'K.a', name: 'a', file_path: 'k.ts', line_start: 2}), "
        "(b:Method {id: 'K.b', name: 'b', file_path: 'k.ts', line_start: 5}), "
        "(k)-[:HAS_METHOD]->(a), (k)-[:HAS_METHOD]->(b), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9}), (u)-[:CALLS]->(a), "
        "(b)-[:CALLS]->(u), (s:Function {id: 'save', name: 'save', file_path: 's.ts', line_start: 1}), "
        "(a)-[:CALLS]->(s)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K", direction="both")
    assert "use [calls a; called by b]" in text and "save [called by a]" in text
    recs = {r["id"]: r for r in json.loads(_related(server, node_id="K", direction="both", format="json"))["related"]}
    assert (recs["use"]["direction"], recs["save"]["direction"]) == ("both", "out")
    assert recs["use"]["members"] == {"in": {"hop": 1, "names": ["a"]}, "out": {"hop": 1, "names": ["b"]}}


def test_a_member_tag_says_how_far_away_when_the_two_directions_differ(falkordb_connection, graph):
    # `u` calls `a`; `b` reaches it over two others. `v` takes a K, and `b` calls it through one other.
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K'}), (a:Method {id: 'K.a', name: 'a'}), (b:Method {id: 'K.b', name: 'b'}), "
        "(k)-[:HAS_METHOD]->(a), (k)-[:HAS_METHOD]->(b), (u:Function {id: 'u', name: 'u'}), (u)-[:CALLS]->(a), "
        "(m1:Function {id: 'm1', name: 'm1'}), (m2:Function {id: 'm2', name: 'm2'}), (b)-[:CALLS]->(m1), "
        "(m1)-[:CALLS]->(m2), (m2)-[:CALLS]->(u), (v:Function {id: 'v', name: 'v'}), (v)-[:DEPENDS_ON]->(k), "
        "(m1)-[:CALLS]->(v)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="K", direction="both", max_depth=3)
    assert "u [calls a at hop 1; reached from b at hop 3]" in text
    assert "v [DEPENDS_ON K at hop 1; reached from b at hop 2]" in text
    assert "m2 [reaches a; reached from b] (hop 2)" in text  # as far both ways: the line's own hop says it


def test_a_class_shows_the_call_lines_of_its_callers(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), (a:Method {id: 'K.a', name: 'a'}), "
        "(b:Method {id: 'K.b', name: 'b'}), (k)-[:HAS_METHOD]->(a), (k)-[:HAS_METHOD]->(b), "
        "(u:Function {id: 'use', name: 'use', file_path: 'u.ts', line_start: 9, "
        " source: 'function use(k) {\\n  k.a()\\n  k.b()\\n}'}), "
        "(u)-[:CALLS {lines: [10]}]->(a), (u)-[:CALLS {lines: [11]}]->(b)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="K")
    assert "use [calls a, b]\n      call L10: k.a()\n      call L11: k.b()" in text


@pytest.mark.parametrize("direction, first", [("in", "call L1"), ("out", "call k.ts:1")])
def test_only_the_calls_printed_are_read(graph, monkeypatch, direction, first):
    # `use` calls all ten methods of K, and all ten call it: three of the calls are printed under it.
    graph.query("CREATE (k:Class:Entity {id: 'K', name: 'K'}), "
                "(u:Function:Entity {id: 'use', name: 'use', file_path: 'u.ts'}) "
                "WITH k, u UNWIND range(1, 10) AS i CREATE (k)-[:HAS_METHOD]->"
                "(m:Method:Entity {id: 'm' + toString(i), name: 'm', file_path: 'k.ts'}), "
                "(u)-[:CALLS {lines: [11 - i]}]->(m), (m)-[:CALLS {lines: [11 - i]}]->(u)")
    read = []
    add_evidence = gq._add_call_evidence
    monkeypatch.setattr(gq, "_add_call_evidence", lambda g, edges: read.extend(edges) or add_evidence(g, edges))
    answer, own = gq.related_uses(graph, "K", direction)
    text = compact.related(graph, answer, direction=direction, default_edges=True, own=own)
    assert first in text and "+7 more calls" in text and text.count("call ") == 3 and len(read) == 3


def test_a_direct_caller_shows_only_its_direct_call(graph):
    # `u` calls the method itself and, elsewhere, the interface method it implements.
    graph.query(
        "CREATE (:Interface:Entity {id: 'I'})-[:HAS_METHOD]->(im:Method:Entity {id: 'I.read', name: 'read'}), "
        "(c:Class:Entity {id: 'C'})-[:HAS_METHOD]->(cm:Method:Entity {id: 'C.read', name: 'read'}), "
        "(u:Function:Entity {id: 'u', name: 'u'}), (u)-[:CALLS {lines: [2]}]->(cm), (u)-[:CALLS {lines: [5]}]->(im), "
        "(w:Function:Entity {id: 'w', name: 'w'})-[:CALLS {lines: [7]}]->(im)"
    )
    graph.query("MATCH (c {id: 'C'}), (i {id: 'I'}) CREATE (c)-[:IMPLEMENTS]->(i)")
    answer, own = gq.related_uses(graph, "C.read")
    text = compact.related(graph, answer, direction="in", default_edges=True, own=own)
    assert "call L2" in text and "L5" not in text and "w [via interface]\n      call L7" in text


def test_a_call_to_another_symbol_of_that_name_is_not_shown_as_the_call(falkordb_connection, graph):
    # cmd -> helper -> run (the center); cmd also calls another `run`, which says nothing about this one.
    graph.query(
        "CREATE (run:Function {id: 'run', name: 'run'}), (other:Function {id: 'other', name: 'run'}), "
        "(h:Function {id: 'helper', name: 'helper', file_path: 'a.go', line_start: 1}), "
        "(c:Function {id: 'cmd', name: 'cmd', file_path: 'a.go', line_start: 20}), "
        "(h)-[:CALLS {lines: [2]}]->(run), (c)-[:CALLS {lines: [21]}]->(h), (c)-[:CALLS {lines: [22]}]->(other)"
    )
    text = _related(create_server(falkordb_connection, graph.name), node_id="run", max_depth=2)
    assert "helper\n      call L2" in text and "cmd" in text and "L22" not in text


def test_a_caller_through_an_interface_shows_the_call_to_the_interface_method(falkordb_connection, graph):
    graph.query(
        "CREATE (i:Interface {id: 'I', name: 'IStore'}), (im:Method {id: 'I.read', name: 'read'}), "
        "(i)-[:HAS_METHOD]->(im), (c:Class {id: 'C', name: 'Store', file_path: 's.ts'}), (c)-[:IMPLEMENTS]->(i), "
        "(cm:Method {id: 'C.read', name: 'read', file_path: 's.ts', line_start: 4}), (c)-[:HAS_METHOD]->(cm), "
        "(x:Function {id: 'x', name: 'read'}), "
        "(u:Function {id: 'u', name: 'loader', file_path: 'u.ts', line_start: 1}), "
        "(u)-[:CALLS {lines: [2]}]->(x), (u)-[:CALLS {lines: [5]}]->(im)"
    )
    server = create_server(falkordb_connection, graph.name)
    method = _related(server, node_id="C.read")
    assert "loader [via interface]\n      call L5" in method and "L2" not in method  # not the unrelated `read`
    whole = _related(server, node_id="C")
    assert "loader [via interface; calls read]\n      call L5" in whole and "L2" not in whole


def test_a_node_further_away_is_not_said_to_call_the_member(falkordb_connection, graph):
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K', file_path: 'k.ts'}), (a:Method {id: 'K.a', name: 'a'}), "
        "(k)-[:HAS_METHOD]->(a), (near:Function {id: 'near', name: 'near'}), (far:Function {id: 'far', name: 'far'}), "
        "(near)-[:CALLS]->(a), (far)-[:CALLS]->(near), (down:Function {id: 'down', name: 'down'}), "
        "(deep:Function {id: 'deep', name: 'deep'}), (a)-[:CALLS]->(down), (down)-[:CALLS]->(deep)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K", max_depth=2)
    assert "2 callers in 0 files; 1 direct, 1 up to 2 hops" in text
    assert "near [calls a]" in text and "far [reaches a] (hop 2)" in text
    out = _related(server, node_id="K", max_depth=2, direction="out")
    assert "down [called by a]" in out and "deep [reached from a] (hop 2)" in out


@pytest.fixture
def server_cap_6(graph):
    """The server's RESULTSET_SIZE set to 6, as a restart puts back its default (10,000); restored after."""
    graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", 6)
    try:
        yield graph
    finally:
        graph.execute_command("GRAPH.CONFIG", "SET", "RESULTSET_SIZE", -1)


class _CantLiftCap:
    """A graph whose connection may not change the server's config (a read-only ACL user)."""

    def __init__(self, graph):
        self._inner, self._graph = graph, self

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def execute_command(self, *args):
        if args[:2] == ("GRAPH.CONFIG", "SET"):
            raise ResponseError("NOPERM this user has no permissions to run the 'graph.config' command")
        return self._inner.execute_command(*args)


def _seed_class(graph, methods: int, callers: int) -> None:
    """Class K with `methods` methods m1..., the last of which calls m1, and `callers` callers c1... of m1."""
    graph.query("CREATE (:Class {id: 'K', name: 'K'})")
    graph.query("MATCH (k:Class {id: 'K'}) UNWIND range(1, $n) AS i "
                "CREATE (k)-[:HAS_METHOD]->(:Method {id: 'm' + toString(i), name: 'm' + toString(i)})", {"n": methods})
    graph.query("MATCH (m:Method {id: 'm1'}) UNWIND range(1, $n) AS i "
                "CREATE (:Function {id: 'c' + toString(i), name: 'c' + toString(i)})-[:CALLS]->(m)", {"n": callers})
    graph.query("MATCH (a:Method {id: $last}), (b:Method {id: 'm1'}) CREATE (a)-[:CALLS]->(b)", {"last": f"m{methods}"})


def test_the_servers_reply_cap_is_lifted_for_a_class(falkordb_connection, server_cap_6):
    # Six of the eight methods came back, so `m8` calling `m1` looked like a call from outside.
    _seed_class(server_cap_6, methods=8, callers=9)
    got = json.loads(_related(create_server(falkordb_connection, server_cap_6.name), node_id="K", format="json"))
    assert {r["id"] for r in got["related"]} == {f"c{i}" for i in range(1, 10)} and got["through_members"] == 8
    assert got["truncated"] is False and "server_capped" not in got


@pytest.mark.parametrize("methods, callers, says, listed", [
    (8, 2, "it may hold more functions and types than that, so only its own links are here", 0),
    (2, 9, "some links may be missing here", 5),
])
def test_a_reply_cap_that_cannot_be_lifted_is_said(server_cap_6, methods, callers, says, listed):
    _seed_class(server_cap_6, methods, callers)
    graph = _CantLiftCap(server_cap_6)
    answer, own = gq.related_uses(graph, "K")
    assert answer["truncated"] is True and answer["server_capped"] is True and answer["total"] >= listed
    assert not {r["id"] for r in answer["related"]} & {f"m{i}" for i in range(1, 9)}  # its own methods are not callers
    text = compact.related(graph, answer, direction="in", default_edges=True, own=own)
    assert "the server cuts a reply at 6 rows" in text and "RESULTSET_SIZE" in text and says in text
    assert "raise `limit`" not in text  # it would not help


class _Counting:
    def __init__(self, graph):
        self._graph, self.queries, self.texts = graph, 0, []

    def ro_query(self, *args, **kwargs):
        self.queries += 1
        self.texts.append(args[0])
        return self._graph.ro_query(*args, **kwargs)


def _uses_counted(graph, **kwargs) -> tuple[dict, int]:
    counting = _Counting(graph)
    return gq.related_uses(counting, "K", **kwargs)[0], counting.queries


def test_members_are_walked_together_and_not_past_the_limit(graph):
    graph.query("CREATE (:Class {id: 'K', name: 'K'})")
    add = ("MATCH (k:Class {id: 'K'}) UNWIND range($lo, $hi) AS i "
           "CREATE (k)-[:HAS_METHOD]->(:Method {id: 'm' + toString(i), name: 'm' + toString(i)})"
           "<-[:CALLS]-(:Function {id: 'c' + toString(i), name: 'c' + toString(i), file_path: 'c.ts'})"
           "<-[:CALLS]-(:Function {id: 'd' + toString(i), name: 'd' + toString(i), file_path: 'd.ts'})")
    graph.query(add, {"lo": 1, "hi": 2})
    few, few_queries = _uses_counted(graph, max_depth=1, limit=200)
    graph.query(add, {"lo": 3, "hi": 60})
    many, many_queries = _uses_counted(graph, max_depth=1, limit=200)
    assert (few["total"], many["total"]) == (2, 60) and many_queries == few_queries  # not one walk per method
    capped, capped_queries = _uses_counted(graph, max_depth=3, limit=5)
    assert (capped["total"], capped["truncated"]) == (5, True) and capped_queries <= many_queries


def test_the_limit_line_names_the_limit_not_the_nodes(falkordb_connection, graph):
    graph.query("CREATE (:Function {id: 'mid', name: 'mid'})")
    graph.query("MATCH (t:Function {id: 'mid'}) UNWIND range(1, 5) AS i "
                "CREATE (:Function {id: 'u' + toString(i), name: 'u' + toString(i)})-[:CALLS]->(t), "
                "(t)-[:CALLS]->(:Function {id: 'd' + toString(i), name: 'd' + toString(i)})")
    text = _related(create_server(falkordb_connection, graph.name), node_id="mid", direction="both", limit=2)
    assert "4 callers and callees" in text
    assert "walk stopped at limit=2 nodes each way -- raise `limit`" in text


def test_an_edge_type_the_graph_does_not_have_is_named_in_the_text(falkordb_connection, graph):
    _seed(graph)
    server = create_server(falkordb_connection, graph.name)
    assert "no CALL edges in this graph; it has: " in _related(server, node_id="target", edge_types=["CALL"])
    assert "edges in this graph" not in _related(server, node_id="target")


def test_hops_are_shown_when_the_walk_records_them(graph):
    _seed(graph)
    result = {
        "center": {"id": "target"}, "direction": "in", "edge_types": ["CALLS"], "max_depth": 3,
        "related": [{"id": "helper", "name": "helper", "hop": 1},
                    {"id": "cmd", "name": "cmd", "hop": 2, "via_dispatch": True}],
        "total": 2, "truncated": False,
    }
    text = compact.related(graph, result, direction="in", default_edges=False)
    assert "2 callers in 1 file; 1 direct, 1 up to 3 hops" in text
    assert "cmd [via interface] (hop 2)" in text


def test_external_symbols_of_one_name_are_told_apart(falkordb_connection, graph):
    # The records keep the short name only: `httpx.get` and `requests.get` are both `get`.
    graph.query(
        "CREATE (k:Class {id: 'K', name: 'K'}), (load:Method {id: 'K.load', name: 'load'}), "
        "(sync:Method {id: 'K.sync', name: 'sync'}), (k)-[:HAS_METHOD]->(load), (k)-[:HAS_METHOD]->(sync), "
        "(r:Function {id: 'extern://python/requests.get', name: 'get'}), "
        "(h:Function {id: 'extern://python/httpx.get', name: 'get'}), (n:Function {id: 'extern://python/len', name: 'len'}), "
        "(d:Function {id: 'extern://python/json.dumps', name: 'dumps'}), (pack:Function {id: 'pack', name: 'pack'}), "
        "(load)-[:CALLS]->(r), (load)-[:CALLS]->(h), (sync)-[:CALLS]->(h), (load)-[:CALLS]->(n), "
        "(sync)-[:CALLS]->(pack), (pack)-[:CALLS]->(d)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="K.load", direction="out")
    assert "3 external" in text
    assert "external (3): extern://python/httpx.get, extern://python/requests.get, len" in text
    # and for a class, which of its methods calls them
    text = _related(server, node_id="K", direction="out", max_depth=2)
    assert ("external (4): extern://python/httpx.get [called by load, sync], extern://python/requests.get [called by load], "
            "len [called by load], dumps [reached from sync] (hop 2)") in text


def test_the_note_says_when_the_deep_pass_cannot_run(falkordb_connection, graph):
    # Its tool is missing: the calls stay missing however often the question is asked.
    graph.query(
        "CREATE (:Project {id: 'rust://demo', name: 'demo', depth: 'fast', commit_sha: 'a1', "
        "deep_unavailable: 'rust-analyzer not found on PATH', deep_unavailable_sha: 'a1'}), "
        "(b:Function {id: 'rust://demo/b', name: 'helper'}), (:Function {id: 'rust://demo/a', name: 'caller'})-[:CALLS]->(b)"
    )
    server = create_server(falkordb_connection, graph.name)
    text = _related(server, node_id="rust://demo/b")
    assert "deep analysis could not run for rust://demo (rust-analyzer not found on PATH)" in text
    assert "until the deep pass lands" not in text and "don't re-query" in text

    # a second project in the answer whose pass may still land
    graph.query("MATCH (b:Function {id: 'rust://demo/b'}) CREATE (:Project {id: 'py://demo', name: 'demo', depth: 'fast'}), "
                "(:Function {id: 'py://demo/c', name: 'binding'})-[:CALLS]->(b)")
    text = _related(server, node_id="rust://demo/b")
    assert "note: py://demo still at 'fast' depth" in text and "re-query to confirm" in text
    assert "deep analysis could not run for rust://demo (" in text

    graph.query("MATCH (p:Project {id: 'rust://demo'}) SET p.depth = 'deep'")
    text = _related(server, node_id="rust://demo/b")
    assert "note: demo still at 'fast' depth" in text and "could not run" not in text
