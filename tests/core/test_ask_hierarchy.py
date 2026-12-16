"""`ask` on type hierarchies: subtypes / supertypes of a type (direct or transitive, over EXTENDS and
IMPLEMENTS), the inheritance chain between two types, the closest supertype two types share, and the
types with the most subtypes -- in the compact answer and, under the explore profile, with each
listed type's declaration lines.

Seeds a Python-shaped part (classes carry `file_path`) and a Java-shaped part (classes carry no file:
their File DEFINES them, and a constructor is a Method with the class's name).
"""

from __future__ import annotations

import re

import pytest

from auryn.core import ask as ask_mod
from auryn.core import explore

TRANSPORTS = '''class BaseTransport:
    def handle(self, request):
        raise NotImplementedError


class HTTPTransport(BaseTransport):
    def handle(self, request):
        return "http"


class MockTransport(BaseTransport):
    def handle(self, request):
        return "mock"


class RetryTransport(HTTPTransport):
    retries = 3
'''

FAKE = '''from pkg.transports import BaseTransport


class FakeTransport(BaseTransport):
    pass
'''

ELEMENT = '''public abstract class Element {
}
'''

ARRAY = '''public final class Array extends Element
    implements Sink {
  public Array() {
  }
}
'''

SINK = '''public interface Sink {
  void put(Object o);
}
'''

BUFFER = '''public class Buffer implements Sink {
}
'''

FAKE_SINK = '''class FakeSink implements Sink {
}
'''


def _span(text: str, first: int, last: int) -> str:
    return "\n".join(text.splitlines()[first - 1:last])


@pytest.fixture()
def repo(tmp_path, graph):
    files = {"pkg/transports.py": TRANSPORTS, "tests/test_transports.py": FAKE, "src/Element.java": ELEMENT,
             "src/Array.java": ARRAY, "src/Sink.java": SINK, "src/Buffer.java": BUFFER,
             "src/test/java/FakeSink.java": FAKE_SINK}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'transports', file_path:'pkg/transports.py'}),
               (b:Class {id:'b', name:'BaseTransport', qualified_name:'pkg.transports.BaseTransport',
                         file_path:'pkg/transports.py', line_start:1, source:$b}),
               (h:Class {id:'h', name:'HTTPTransport', qualified_name:'pkg.transports.HTTPTransport',
                         file_path:'pkg/transports.py', line_start:6, source:$h}),
               (mk:Class {id:'mk', name:'MockTransport', qualified_name:'pkg.transports.MockTransport',
                          file_path:'pkg/transports.py', line_start:11, source:$mk}),
               (rt:Class {id:'rt', name:'RetryTransport', qualified_name:'pkg.transports.RetryTransport',
                          file_path:'pkg/transports.py', line_start:16, source:$rt}),
               (fk:Class {id:'fk', name:'FakeTransport', qualified_name:'tests.test_transports.FakeTransport',
                          file_path:'tests/test_transports.py', line_start:4, source:$fk}),
               (fe:File {id:'fe', name:'Element.java', file_path:'src/Element.java'}),
               (fa:File {id:'fa', name:'Array.java', file_path:'src/Array.java'}),
               (fs:File {id:'fs', name:'Sink.java', file_path:'src/Sink.java'}),
               (fb:File {id:'fb', name:'Buffer.java', file_path:'src/Buffer.java'}),
               (ft:File {id:'ft', name:'FakeSink.java', file_path:'src/test/java/FakeSink.java'}),
               (el:Class {id:'el', name:'Element', qualified_name:'com.ex.Element', line_start:1, source:$el}),
               (arr:Class {id:'arr', name:'Array', qualified_name:'com.ex.Array', line_start:1, source:$arr}),
               (ctor:Method {id:'ctor', name:'Array', line_start:3, source:$ctor}),
               (sink:Interface {id:'sink', name:'Sink', qualified_name:'com.ex.Sink', line_start:1, source:$sink}),
               (buf:Class {id:'buf', name:'Buffer', qualified_name:'com.ex.Buffer', line_start:1, source:$buf}),
               (fsk:Class {id:'fsk', name:'FakeSink', qualified_name:'com.ex.FakeSink', line_start:1, source:$fsk})
        CREATE (m)-[:HAS_CLASS]->(b), (m)-[:HAS_CLASS]->(h), (m)-[:HAS_CLASS]->(mk), (m)-[:HAS_CLASS]->(rt),
               (fe)-[:DEFINES]->(el), (fa)-[:DEFINES]->(arr), (arr)-[:HAS_METHOD]->(ctor),
               (fs)-[:DEFINES]->(sink), (fb)-[:DEFINES]->(buf), (ft)-[:DEFINES]->(fsk),
               (h)-[:EXTENDS]->(b), (mk)-[:EXTENDS]->(b), (rt)-[:EXTENDS]->(h), (fk)-[:EXTENDS]->(b),
               (arr)-[:EXTENDS]->(el), (arr)-[:IMPLEMENTS]->(sink), (buf)-[:IMPLEMENTS]->(sink),
               (fsk)-[:IMPLEMENTS]->(sink)
        """,
        {"b": _span(TRANSPORTS, 1, 3), "h": _span(TRANSPORTS, 6, 8), "mk": _span(TRANSPORTS, 11, 13),
         "rt": _span(TRANSPORTS, 16, 17), "fk": _span(FAKE, 4, 5), "el": _span(ELEMENT, 1, 2),
         "arr": _span(ARRAY, 1, 5), "ctor": _span(ARRAY, 3, 4).lstrip(), "sink": _span(SINK, 1, 3),
         "buf": _span(BUFFER, 1, 2), "fsk": _span(FAKE_SINK, 1, 2)},
    )
    return tmp_path


@pytest.mark.parametrize(("question", "kind", "sym"), [
    ("which classes inherit from BaseTransport", "subtypes", "BaseTransport"),
    ("list the subclasses of BaseTransport", "subtypes", "BaseTransport"),
    ("who implements `Sink`?", "subtypes", "Sink"),
    ("what does RetryTransport inherit from", "supertypes", "RetryTransport"),
    ("what are the base classes of RetryTransport", "supertypes", "RetryTransport"),
    ("which interfaces does Array implement", "supertypes", "Array"),  # the class, not its constructor
    ("show the class hierarchy of HTTPTransport", "hierarchy", "HTTPTransport"),
    ("does RetryTransport extend BaseTransport", "path", "RetryTransport"),
    ("what is the closest common superclass of RetryTransport and MockTransport", "common", "RetryTransport"),
    ("which class has the most subclasses", "most", None),
    ("which interface has the most implementations", "most", None),
])
def test_hierarchy_questions_get_a_hierarchy_route(repo, graph, question, kind, sym):
    plan = ask_mod.route(graph, question)
    assert plan.kind == kind
    assert (plan.sym.props["name"] if plan.sym else None) == sym
    if kind == "path":
        assert plan.edge_types == ("EXTENDS", "IMPLEMENTS") and plan.other.props["name"] == "BaseTransport"


@pytest.mark.parametrize("question", ["who calls handle", "what does handle call", "where is the implementation of handle"])
def test_questions_about_functions_keep_their_routes(repo, graph, question):
    assert ask_mod.route(graph, question).kind not in ("subtypes", "supertypes", "hierarchy", "common", "most")


def test_subtypes_are_transitive_with_their_hop_and_tests_hidden(repo, graph):
    text = ask_mod.ask(graph, "which classes inherit from BaseTransport")
    assert "3 subtypes in 1 file; 2 direct, 1 up to 10 hops; 1 in tests hidden" in text
    assert "HTTPTransport  Class [EXTENDS]" in text and "MockTransport  Class [EXTENDS]" in text
    assert "RetryTransport  Class [EXTENDS] (hop 2)" in text
    assert "FakeTransport" not in text.split("hidden")[1]


def test_direct_only_stops_at_one_hop(repo, graph):
    plan = ask_mod.route(graph, "list the direct subclasses of BaseTransport")
    assert plan.depth == 1
    assert "RetryTransport" not in ask_mod.answer(graph, plan)


def test_supertypes_walk_up_and_name_the_edge(repo, graph):
    text = ask_mod.ask(graph, "which interfaces does Array implement")
    assert text.startswith("supertypes of com.ex.Array  src/Array.java:1")
    assert "com.ex.Sink  Interface [IMPLEMENTS]" in text and "com.ex.Element  Class [EXTENDS]" in text


def test_a_type_with_no_subtypes_says_so(repo, graph):
    assert "no subtypes: nothing in the graph extends or implements it" in ask_mod.ask(
        graph, "what are the subclasses of RetryTransport")


def test_inheritance_chain_runs_from_the_subtype_whichever_is_named_first(repo, graph):
    for q in ("does RetryTransport extend BaseTransport", "is BaseTransport a superclass of RetryTransport, by what chain"):
        text = ask_mod.ask(graph, q)
        assert text.startswith("inheritance chain (subtype first), 2 hop(s):"), q
        assert text.index("RetryTransport") < text.index("HTTPTransport") < text.rindex("BaseTransport")


def test_no_chain_names_the_closest_shared_supertype(repo, graph):
    text = ask_mod.ask(graph, "does RetryTransport extend MockTransport")
    assert text.startswith("no inheritance chain between")
    assert "closest common supertype: BaseTransport" in text


def test_common_supertype_is_the_closest_with_both_chains(repo, graph):
    text = ask_mod.ask(graph, "what is the closest common superclass of RetryTransport and MockTransport")
    assert "closest (1):" in text
    assert "BaseTransport  Class  pkg/transports.py:1  (RetryTransport: 2 hop(s), MockTransport: 1 hop(s))" in text
    assert "RetryTransport -[EXTENDS]-> HTTPTransport -[EXTENDS]-> BaseTransport" in text
    assert "MockTransport -[EXTENDS]-> BaseTransport" in text


def test_common_supertype_of_a_type_and_its_ancestor_is_the_ancestor(repo, graph):
    text = ask_mod.ask(graph, "common base class of RetryTransport and HTTPTransport")
    assert "closest (1):\n  HTTPTransport  Class  pkg/transports.py:6" in text


def test_most_subtypes_counts_transitively_without_tests(repo, graph):
    text = ask_mod.ask(graph, "which class has the most subclasses")
    first = text.splitlines()[1]
    assert "pkg.transports.BaseTransport" in first and "3 in all (2 direct)" in first
    # the Java interface: FakeSink lives under src/test (its file comes from its File node)
    text = ask_mod.ask(graph, "which interface has the most implementations")
    assert text.startswith("interfaces with the most subtypes")
    assert "com.ex.Sink  Interface  src/Sink.java:1: 2 in all (2 direct)" in text
    assert "BaseTransport" not in text


def test_a_type_that_implements_the_most_is_ranked_by_its_supertypes(repo, graph):
    # "which class implements the most interfaces" asks about the class above, not the interface below
    text = ask_mod.ask(graph, "which class implements the most interfaces")
    assert text.startswith("classes with the most interfaces")
    assert "1. com.ex.Array  Class  src/Array.java:1: 1 in all (1 direct)" in text
    assert "com.ex.Sink" not in text
    text = ask_mod.ask(graph, "which class extends the most types")
    assert text.startswith("classes with the most supertypes")
    assert "pkg.transports.RetryTransport  Class  pkg/transports.py:16: 2 in all (1 direct)" in text
    src = explore.explore(graph, "which class implements the most interfaces", explore.DEFAULT_BUDGET, [repo])
    assert "-- com.ex.Array  supertypes: 1 in all, 1 direct" in src


def test_explore_ranks_the_most_types_once_per_answer(repo, graph, monkeypatch):
    # the list and the source pieces come from one ranking: each pass reads every inheritance edge
    calls = []
    real = ask_mod._most_scores
    monkeypatch.setattr(ask_mod, "_most_scores", lambda *a, **k: calls.append(1) or real(*a, **k))
    text = explore.explore(graph, "which interface has the most implementations", explore.DEFAULT_BUDGET, [repo])
    assert "1. com.ex.Sink" in text and "-- com.ex.Sink  subtypes: 2 in all, 2 direct" in text
    assert len(calls) == 1


def test_a_most_question_about_one_named_type_is_about_that_type(repo, graph):
    plan = ask_mod.route(graph, "which subclass of Element has the most methods")
    assert (plan.kind, plan.sym.props["name"]) == ("subtypes", "Element")


def test_the_subtypes_of_two_named_types_list_each(repo, graph):
    plan = ask_mod.route(graph, "list the subclasses of BaseTransport and HTTPTransport")
    assert (plan.kind, plan.sym.props["name"], plan.other.props["name"]) == ("subtypes", "BaseTransport", "HTTPTransport")
    text = ask_mod.answer(graph, plan)
    assert "subtypes of pkg.transports.BaseTransport" in text and "subtypes of pkg.transports.HTTPTransport" in text
    src = explore.explore(graph, "list the subclasses of BaseTransport and Element", explore.DEFAULT_BUDGET, [repo])
    assert "subtypes of com.ex.Element" in src and "-- com.ex.Array  subtype, hop 1 [EXTENDS]" in src  # the second type's too
    # two types joined by "between" are still the two ends of a chain
    plan = ask_mod.route(graph, "what is the inheritance chain between RetryTransport and BaseTransport")
    assert plan.kind == "path" and plan.edge_types


def test_with_no_subtypes_in_the_graph_the_most_question_answers_none(graph):
    graph.query("CREATE (:Class {id:'c', name:'Lonely', qualified_name:'pkg.Lonely', file_path:'pkg/a.py', "
                "line_start:1})")
    text = ask_mod.ask(graph, "which class has the most subclasses")
    assert text.splitlines()[-1] == "none: no class in the graph has subtypes"


def test_a_most_answer_too_long_for_the_budget_is_cut_at_a_whole_line(graph):
    # base i has i subclasses: ten ranked lines, each well over 100 characters
    graph.query(
        "UNWIND range(1, 12) AS i "
        "CREATE (b:Class {id:'b' + toString(i), name:'BaseHandlerWithALongName' + toString(i), "
        "qualified_name:'pkg.handlers.nested.BaseHandlerWithALongName' + toString(i), "
        "file_path:'pkg/handlers/nested/base_handler_' + toString(i) + '.py', line_start:1}) "
        "WITH b, i UNWIND range(1, i) AS j "
        "CREATE (:Class {id:'s' + toString(i) + '_' + toString(j), name:'Sub' + toString(i) + '_' + toString(j), "
        "qualified_name:'pkg.subs.Sub' + toString(i) + '_' + toString(j), file_path:'pkg/subs.py', "
        "line_start:j})-[:EXTENDS]->(b)"
    )
    text = ask_mod.ask(graph, "which class has the most subclasses", budget=200)
    assert len(text) <= 200 * 4
    *kept, last = text.splitlines()
    assert re.fullmatch(r"\+\d+ more line\(s\) -- budget=<more>", last)
    assert kept[0].startswith("classes with the most subtypes")
    assert kept[1].startswith("  1. pkg.handlers.nested.BaseHandlerWithALongName12  Class")
    assert all(line.endswith(" direct)") for line in kept[1:])  # no ranked line is cut short


def test_explore_shows_the_type_and_each_subtype_declaration(repo, graph):
    text = explore.explore(graph, "which classes inherit from BaseTransport", explore.DEFAULT_BUDGET, [repo])
    src = text.split("source -- ")[1]
    assert "1\tclass BaseTransport:" in src
    assert "6\tclass HTTPTransport(BaseTransport):" in src
    assert "16\tclass RetryTransport(HTTPTransport):" in src
    assert "-- RetryTransport  subtype, hop 2 [EXTENDS]" in src
    assert "… declaration only; body to L8" in src
    assert "7\t    def handle" not in src  # a subtype's body stays out


def test_explore_declaration_runs_to_the_line_that_opens_the_body(repo, graph):
    text = explore.explore(graph, "what is the inheritance chain from Array to Element", explore.DEFAULT_BUDGET, [repo])
    assert "1\tpublic final class Array extends Element\n2\t    implements Sink {\n" in text
    assert "3\t  public Array() {" not in text
