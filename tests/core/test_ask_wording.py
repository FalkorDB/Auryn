"""How `ask` reads the wording of longer questions: which words name the ends of a path, a ticked
name that is ambiguous, "call signature", "walk me through", how deep "the whole closure" goes, and
an impact count that runs past the usual node cap.

Seeds a small Python-shaped graph (callables carry no file; their Module carries `file_path`).
"""

from __future__ import annotations

import pytest

from auryn.core import ask as ask_mod
from auryn.core import graph_queries as gq


@pytest.fixture
def seeded(graph):
    """The graph holding the small Python-shaped call graph the questions name."""
    graph.query(
        """
        CREATE (mu:Module {id:'mu', name:'util', file_path:'pkg/util.py'}),
               (ms:Module {id:'ms', name:'svc', file_path:'pkg/svc.py'}),
               (mr:Module {id:'mr', name:'urls', file_path:'pkg/urls.py'}),
               (me:Module {id:'me', name:'env', file_path:'pkg/env.py'}),
               (t:Function {id:'t', name:'sanitize', qualified_name:'pkg.util.sanitize',
                            signature:'sanitize(label: str) -> str', line_start:7}),
               (l:Function {id:'l', name:'llm', qualified_name:'pkg.util.llm', signature:'llm()', line_start:20}),
               (d:Function {id:'d', name:'django', qualified_name:'pkg.env.django', signature:'django()',
                            line_start:3}),
               (r:Function {id:'r', name:'route', qualified_name:'pkg.svc.route', signature:'route()',
                            line_start:60}),
               (c:Class {id:'c', name:'Store', qualified_name:'pkg.svc.Store', line_start:10}),
               (h:Function {id:'h', name:'helper', qualified_name:'pkg.svc.helper', signature:'helper()',
                            line_start:40}),
               (s:Function {id:'s', name:'save', qualified_name:'pkg.svc.save', signature:'save(x)',
                            line_start:50}),
               (v1:Function {id:'v1', name:'reverse', qualified_name:'pkg.urls.reverse',
                             signature:'reverse(viewname, args=None)', line_start:28}),
               (v2:Function {id:'v2', name:'reverse', qualified_name:'pkg.svc.reverse',
                             signature:'reverse(items)', line_start:90})
        CREATE (mu)-[:HAS_FUNCTION]->(t), (mu)-[:HAS_FUNCTION]->(l), (me)-[:HAS_FUNCTION]->(d),
               (ms)-[:HAS_CLASS]->(c), (ms)-[:HAS_FUNCTION]->(r), (ms)-[:HAS_FUNCTION]->(h), (ms)-[:HAS_FUNCTION]->(s),
               (mr)-[:HAS_FUNCTION]->(v1), (ms)-[:HAS_FUNCTION]->(v2),
               (r)-[:CALLS]->(s), (s)-[:CALLS]->(t), (t)-[:CALLS]->(h), (h)-[:CALLS]->(l),
               (d)-[:CALLS]->(r), (v1)-[:CALLS]->(h)
        """
    )
    return graph


def _add_callers(graph, n: int) -> None:
    """Give `sanitize` n more direct callers, each in a module of its own."""
    graph.query(
        "MATCH (t:Function {id:'t'}) UNWIND range(1, $n) AS i "
        "CREATE (m:Module {id:'cm' + toString(i), file_path:'pkg/c' + toString(i) + '.py'})"
        "-[:HAS_FUNCTION]->(:Function {id:'c' + toString(i), name:'caller_' + toString(i), "
        "qualified_name:'pkg.c' + toString(i) + '.caller_' + toString(i), line_start:1})-[:CALLS]->(t)",
        {"n": n},
    )


@pytest.mark.parametrize(("question", "start", "end"), [
    ("path from route to sanitize", "route", "sanitize"),
    ("does route reach sanitize?", "route", "sanitize"),
    ("is there a call chain between save and llm", "save", "llm"),
    ("route -> llm", "route", "llm"),
    ("how does `django` get to `sanitize`?", "django", "sanitize"),
])
def test_a_path_takes_the_two_ends_the_question_names(seeded, question, start, end):
    plan = ask_mod.route(seeded, question)
    assert (plan.kind, plan.sym.props["name"], plan.other.props["name"]) == ("path", start, end)


@pytest.mark.parametrize(("question", "kind", "name"), [
    # "Django" is prose here, not the function `django`, and "does that reach" is not a path
    ("If you rewrite `sanitize`, how many functions are affected, and does that reach any Django code?",
     "impact", "sanitize"),
    # ... nor in a question about a change when the word IS a symbol's exact name
    ("If `sanitize` changes, does that reach the Store code?", "impact", "sanitize"),
    # "from ... to the llm" describes the flow; `llm` sits outside the path phrase's slots
    ("Walk me through what happens when `route` runs, from the request to the final llm reply.",
     "trace", "route"),
    ("walk me through sanitize", "trace", "sanitize"),
    # the symbol's own parameters, not who it calls or who calls it
    ("what is the call signature of sanitize?", "neighbourhood", "sanitize"),
    ("which call signature does sanitize have", "neighbourhood", "sanitize"),
    ("what does sanitize call?", "callees", "sanitize"),
])
def test_prose_words_do_not_become_the_end_of_a_path(seeded, question, kind, name):
    plan = ask_mod.route(seeded, question)
    assert (plan.kind, plan.sym.props["name"]) == (kind, name)


@pytest.mark.parametrize("explore", [True, False])
@pytest.mark.parametrize("label", ["Section", "Document"])
def test_a_document_heading_is_not_the_end_of_a_path(seeded, label, explore):
    # The docs layer names a README section after its heading: "Django" is then an exact,
    # Capitalised name, but a path is between code, so the question stays about what sanitize calls
    seeded.query(f"CREATE (:{label} {{id:'README.rst#django', name:'Django', path:'README.rst'}})")
    plan = ask_mod.route(seeded, "What does pkg.util.sanitize call, all the way down? "
                                 "List every function in Django it ends up reaching.", explore=explore)
    assert (plan.kind, plan.sym.props["name"], plan.depth) == ("callees", "sanitize", gq.MAX_ALLOWED_DEPTH)


@pytest.mark.parametrize(("question", "kind", "depth"), [
    ("List every function that route reaches.", "callees", 3),
    ("what is reachable from route?", "callees", 3),
    ("which functions are reached by route", "callees", 3),
    ("which functions can reach sanitize?", "callers", 3),
    ("everything route reaches -- the whole call tree", "callees", gq.MAX_ALLOWED_DEPTH),
])
def test_reach_reads_as_callees_or_callers_by_word_order(seeded, question, kind, depth):
    plan = ask_mod.route(seeded, question)
    assert (plan.kind, plan.depth) == (kind, depth)


def test_a_ticked_code_name_missing_from_the_graph_is_not_swapped_for_a_prose_word(seeded):
    assert ask_mod.route(seeded, "Walk me through `Store.flush` and its helper").kind == "none"
    assert ask_mod.ask(seeded, "Walk me through `Store.flush` and its helper").startswith("no symbol")
    # a ticked plain word may be prose, so the next word that resolves is still used
    assert ask_mod.route(seeded, "who calls the `frobnicate` helper").sym.props["name"] == "helper"


def test_a_ticked_ambiguous_name_is_answered_with_its_candidates(seeded):
    plan = ask_mod.route(seeded, "Which file defines the `reverse` helper, and what is its call signature?")
    assert plan.kind == "ambiguous"
    assert "pkg.urls.reverse" in plan.text and "pkg.svc.reverse" in plan.text
    # without the ticks the name is one word among others, and the next one that resolves is used
    assert ask_mod.route(seeded, "who calls helper from reverse").sym.props["name"] == "helper"


@pytest.mark.parametrize(("question", "depth"), [
    ("what does route call?", 1),
    # "transitively" / "directly or indirectly" asks for every level, not a few
    ("what does route call transitively?", gq.MAX_ALLOWED_DEPTH),
    ("Which functions call sanitize, directly or indirectly?", gq.MAX_ALLOWED_DEPTH),
    ("what does route call -- its entire call closure, not just direct calls?", gq.MAX_ALLOWED_DEPTH),
    ("what does route call, all the way down?", gq.MAX_ALLOWED_DEPTH),
    ("who calls sanitize? the full call tree please", gq.MAX_ALLOWED_DEPTH),
    # an impact walk already goes a few hops; "transitively" asks for all of them
    ("what breaks if sanitize changes?", gq.DEFAULT_MAX_DEPTH),
    ("If sanitize changes, how many functions are transitively affected?", gq.MAX_ALLOWED_DEPTH),
])
def test_the_whole_closure_walks_as_deep_as_the_graph_allows(seeded, question, depth):
    assert ask_mod.route(seeded, question).depth == depth


def test_closure_answer_lists_every_level(seeded):
    text = ask_mod.ask(seeded, "what does route call -- its complete call closure?")
    assert text.startswith("callees of pkg.svc.route")
    for name in ("save", "sanitize", "helper", "llm"):
        assert f"{name}(" in text


def test_transitive_callers_count_past_the_usual_node_cap(seeded):
    n = 2 * gq.DEFAULT_TRAVERSAL_LIMIT + 50  # past the 400 nodes a callers walk stops at by default
    _add_callers(seeded, n)
    text = ask_mod.ask(seeded, "which functions call sanitize, directly or transitively?")
    assert text.startswith("callers of pkg.util.sanitize")
    assert "stopped" not in text
    # save, route and django reach it too: 3 more than the seeded callers
    assert text.splitlines()[1].startswith(f"{n + 3} callers")


def test_impact_counts_past_the_usual_node_cap(seeded):
    n = gq.DEFAULT_TRAVERSAL_LIMIT + 50
    _add_callers(seeded, n)
    plan = ask_mod.route(seeded, "what breaks if sanitize changes?")
    assert (plan.kind, plan.depth) == ("impact", gq.DEFAULT_MAX_DEPTH)
    text = ask_mod.ask(seeded, "what breaks if sanitize changes?")
    assert "stopped at limit" not in text
    # save, route and django reach it too: 3 more than the seeded callers
    assert f"{n + 3} nodes" in text.splitlines()[1]


@pytest.mark.parametrize(("question", "kind"), [
    ("who calls `sanitize` and `helper`?", "callers"),
    ("what calls `sanitize`, `helper`", "callers"),
    ("what do `save` and `helper` call", "callees"),
])
def test_two_names_joined_by_and_each_get_their_list(seeded, question, kind):
    plan = ask_mod.route(seeded, question)
    assert plan.kind == kind and plan.other is not None
    assert {plan.sym.props["name"], plan.other.props["name"]} - {"sanitize", "save"} == {"helper"}
    text = ask_mod.answer(seeded, plan)
    assert text.count(f"{kind} of ") == 2 and "pkg.svc.helper" in text


def test_a_plain_word_after_and_is_not_a_second_name(seeded):
    assert ask_mod.route(seeded, "who calls `sanitize` and why").other is None
    assert ask_mod.route(seeded, "who calls `sanitize` in util").other is None
