"""`ask` on a question that names several symbols (core/ask.py): each one gets an answer.

It used to answer the first name that resolved, without a word about the others. The second half
pins what stays as it was: one name, a path question, a node id passed back, and a name that only
says where to look or what to leave out.
"""

from __future__ import annotations

import pytest

from auryn.core import compact
from auryn.core.ask import ask

_PARSE_ID = "python://p/module/app.config.func.parse_config(file)"
_LOAD_ID = "python://p/module/app.config.func.load_env(name, default)"
_SETUP_ID = "docs://p/doc/docs/setup.md#installation"


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (mc:Module {id:'mc', name:'app.config', file_path:'app/config.py'}),
               (mm:Module {id:'mm', name:'app.main', file_path:'app/main.py'}),
               (ms:Module {id:'ms', name:'app.store', file_path:'app/store.py'}),
               (pc:Function {id:$parse, name:'parse_config', qualified_name:'app.config.parse_config',
                             signature:'parse_config(file)', line_start:3}),
               (le:Function {id:$load, name:'load_env', qualified_name:'app.config.load_env',
                             signature:'load_env(name, default)', line_start:20}),
               (rw:Function {id:'rw', name:'run_worker', qualified_name:'app.main.run_worker',
                             signature:'run_worker()', line_start:5}),
               (ml:Function {id:'ml', name:'main_loop', qualified_name:'app.main.main_loop',
                             signature:'main_loop()', line_start:30}),
               (dk:Class {id:'dk', name:'Disk', qualified_name:'app.store.Disk', line_start:10}),
               (ch:Class {id:'ch', name:'Cache', qualified_name:'app.store.Cache', line_start:40}),
               (nc:Class {id:'nc', name:'NoCache', qualified_name:'app.store.NoCache', line_start:50}),
               (g1:Class {id:'g1', name:'Git', qualified_name:'app.main.Git', line_start:60}),
               (g2:Class {id:'g2', name:'Git', qualified_name:'app.store.Git', line_start:70}),
               (s1:Method {id:'s1', name:'save_all', qualified_name:'app.store.Disk.save_all',
                           signature:'save_all(self)', line_start:12}),
               (s2:Method {id:'s2', name:'save_all', qualified_name:'app.store.Cache.save_all',
                           signature:'save_all(self)', line_start:42}),
               (:Field {id:'http', name:'HTTP', line_start:1}),
               (:Document {id:'docs://p/doc/docs/setup.md', name:'setup.md', qualified_name:'docs/setup.md'}),
               (d1:Section {id:$setup, name:'Installation', qualified_name:'docs/setup.md#installation'}),
               (d2:Section {id:'docs://p/doc/docs/setup.md#load_env', name:'load_env',
                            qualified_name:'docs/setup.md#load_env'}),
               (:Section {id:'docs://p/doc/docs/setup.md#what-not-to-put-in', name:'What not to put in',
                          qualified_name:'docs/setup.md#what-not-to-put-in'}),
               (ep:APIEndpoint {id:'ep', name:'POST /run', route:'/run', http_method:'POST',
                                handler:'run_worker'})
        CREATE (mc)-[:HAS_FUNCTION]->(pc), (mc)-[:HAS_FUNCTION]->(le), (mm)-[:HAS_FUNCTION]->(rw),
               (mm)-[:HAS_FUNCTION]->(ml), (ms)-[:HAS_CLASS]->(dk), (ms)-[:HAS_CLASS]->(ch),
               (ms)-[:HAS_CLASS]->(nc), (mm)-[:HAS_CLASS]->(g1), (ms)-[:HAS_CLASS]->(g2),
               (dk)-[:HAS_METHOD]->(s1), (ch)-[:HAS_METHOD]->(s2),
               (rw)-[:CALLS {resolution:'resolved'}]->(pc), (rw)-[:CALLS {resolution:'resolved'}]->(s1),
               (ml)-[:CALLS {resolution:'resolved'}]->(le), (pc)-[:CALLS {resolution:'resolved'}]->(le),
               (rw)-[:EXPOSES_ENDPOINT]->(ep),
               (d1)-[:LINKS_TO]->(pc), (d1)-[:LINKS_TO]->(le), (d2)-[:LINKS_TO]->(le)
        """,
        {"parse": _PARSE_ID, "load": _LOAD_ID, "setup": _SETUP_ID},
    )


def _heads(text: str) -> list[str]:
    """The first line of each answer in the text, without where the symbol is."""
    return [block.splitlines()[0].split("  ")[0] for block in text.split("\n\n")]


# -- several names: an answer for each -----------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    ["who calls {}", "what do {} call", "what breaks if {} changes", "which endpoints reach {}", "trace {}", "{}"],
)
def test_each_name_gets_the_answer_it_gets_alone(graph, question):
    _seed(graph)
    alone = [ask(graph, question.format(name)) for name in ("parse_config", "load_env")]
    assert ask(graph, question.format("parse_config and load_env")) == "\n\n".join(alone)


@pytest.mark.parametrize(
    ("question", "heads"),
    [
        # the order of the question, not of the lookup, which tries a `backticked` name first
        ("who calls load_env and `parse_config`", ["callers of app.config.load_env(name, default)",
                                                   "callers of app.config.parse_config(file)"]),
        ("how does the app start (run_worker, main_loop)?", ["app.main.run_worker()", "app.main.main_loop()"]),
        (f"who calls {_LOAD_ID} and {_PARSE_ID}?", ["callers of app.config.load_env(name, default)",
                                                    "callers of app.config.parse_config(file)"]),
        ("load_env(name: Disk) and .parse_config()", ["app.config.load_env(name, default)",
                                                      "app.config.parse_config(file)"]),
        ("`load_env()` and `parse_config()`", ["app.config.load_env(name, default)", "app.config.parse_config(file)"]),
        # `save_all` is both of them
        ("save_all (Disk.save_all, Cache.save_all)", ["app.store.Disk.save_all()", "app.store.Cache.save_all()"]),
        # a place says where the name before it is
        ("who calls load_env in app.config and parse_config in app.config",
         ["callers of app.config.load_env(name, default)", "callers of app.config.parse_config(file)"]),
        ("in production, load_env and parse_config", ["app.config.load_env(name, default)",
                                                      "app.config.parse_config(file)"]),
        # capitalised words: the first of the question too
        ("Disk and Cache", ["app.store.Disk", "app.store.Cache"]),
        # the "No" of a name is not the word "no", which would leave Disk out
        ("Cache, NoCache, Disk", ["app.store.Cache", "app.store.NoCache", "app.store.Disk"]),
        # a section of a document, written out, also one with the name of a function
        (f"who calls load_env, and what does {_SETUP_ID} say?", ["callers of app.config.load_env(name, default)",
                                                                 "callers of docs/setup.md#installation"]),
        ("`docs/setup.md#load_env` and load_env", ["docs/setup.md#load_env", "app.config.load_env(name, default)"]),
        # the "not" and the "in" of its heading are no words of the question
        ("`docs/setup.md#what-not-to-put-in` and load_env", ["docs/setup.md#what-not-to-put-in",
                                                             "app.config.load_env(name, default)"]),
        ("`docs/setup.md#what-not-to-put-in`, load_env", ["docs/setup.md#what-not-to-put-in",
                                                          "app.config.load_env(name, default)"]),
        # "nor" alone leaves nothing out
        ("neither load_env nor parse_config is called", ["app.config.load_env(name, default)",
                                                         "app.config.parse_config(file)"]),
        # `Git` is a word as much as a name here, and has two matches: after the clear names
        ("the Git part of run_worker and main_loop",
         ["app.main.run_worker()", "app.main.main_loop()", "'Git' matches 2 symbols; call again with one qualified "
                                                           "name (or id):"]),
    ],
)
def test_the_answers_follow_the_question(graph, question, heads):
    _seed(graph)
    assert _heads(ask(graph, question)) == heads


def test_a_name_with_several_matches_gets_the_list_and_hides_no_other(graph):
    _seed(graph)
    matches, load_env = ask(graph, "who calls save_all and load_env").split("\n\n")
    assert matches == ask(graph, "who calls save_all") and matches.startswith("'save_all' matches 2 symbols")
    assert load_env == ask(graph, "who calls load_env")
    # half of the list that `get_item` gets alone, as it has half of the budget
    graph.query("UNWIND range(1, 15) AS i CREATE (:Function {id: 'get' + i, name: 'get_item'})")
    matches = ask(graph, "who calls get_item and load_env").split("\n\n")[0].splitlines()
    assert len(matches) == 8 and matches[-1] == "  +9 more"


def test_a_name_that_is_also_a_question_word_changes_only_its_own_answer(graph):
    # "trace load_env" would be a question of its own
    _seed(graph)
    graph.query("CREATE (:Function {id: 'tr', name: 'trace', qualified_name: 'app.web.trace'})")
    assert ask(graph, "`trace` and load_env") == "\n\n".join([ask(graph, "`trace`"), ask(graph, "load_env")])


def test_names_after_the_third_are_listed_with_where_they_are(graph):
    _seed(graph)
    text = ask(graph, "callers of load_env, parse_config, run_worker, main_loop and save_all")
    assert _heads(text)[:3] == ["callers of app.config.load_env(name, default)",
                                "callers of app.config.parse_config(file)", "callers of app.main.run_worker()"]
    assert text.split("\n\n")[3:] == ["2 more named in the question; ask again about:\n"
                                      "  app.main.main_loop  Function  app/main.py:30\n"
                                      "  save_all  2 symbols  app/store.py:12, app/store.py:42"]


def test_only_the_first_twenty_names_are_looked_up(graph):
    names = [f"step_{i}" for i in range(10, 40)]
    graph.query("UNWIND $names AS name CREATE (:Function {id: name, name: name})", {"names": names})
    assert "\n17 more named in the question; ask again about:\n" in ask(graph, "callers of " + ", ".join(names))


@pytest.mark.parametrize(("budget", "answered"), [(None, 3), (1500, 3), (1000, 2), (400, 1)])
def test_the_names_share_the_budget(graph, budget, answered):
    _seed(graph)
    graph.query(
        """
        MATCH (m:Module {id:'mm'}), (t:Function) WHERE t.name IN ['load_env', 'parse_config', 'main_loop']
        UNWIND range(100, 299) AS i
        CREATE (m)-[:HAS_FUNCTION]->(:Function {id: t.name + i, name: 'a_caller_of_' + t.name + '_' + i,
                                                line_start: i})-[:CALLS {resolution:'resolved'}]->(t)
        """
    )
    names = "load_env, parse_config, main_loop, run_worker, Disk, Cache and NoCache"
    text = ask(graph, f"who calls {names}", budget=budget)
    *blocks, rest = text.split("\n\n")
    assert [b.startswith("callers of ") for b in blocks] == [True] * answered
    assert rest.startswith(f"{7 - answered} more named in the question")
    limit = compact.budget_chars(budget)
    assert len(text) <= limit
    # each has too many callers to fit, so each fills its share
    assert all(limit / answered * 0.7 < len(b) <= limit / answered for b in blocks)


# -- one name, a path, an id, a place: as before ---------------------------------------------------


@pytest.mark.parametrize(
    "rest",
    [
        # where to look
        "in app.config", "(app.config)", "in app.config or app.main", "in run_worker", "in run_worker and main_loop",
        "in run_worker, main_loop, or parse_config", "in the function run_worker", "in class Disk",
        "in either run_worker or main_loop", "in functions run_worker and main_loop", "in tests or main_loop",
        "from main_loop", "from run_worker and main_loop",
        # what to leave out
        ", excluding main_loop", ", excluding tests, run_worker and Disk", ", excluding Disk.save_all and save_all",
        ", not parse_config", ", not run_worker nor main_loop",
        "but not in main_loop", ", not the function main_loop", ", ignoring calls from main_loop",
        # no second symbol: not in the graph, a field, a module, the same symbol again
        "and load_envs", "over HTTP", "and app.main", "(load_env)", "and app.config.load_env",
        # a document or a heading
        "and setup.md", "and docs/setup.md", "during Installation",
        # a word with several matches, beside only one clear name
        "for Git",
    ],
)
def test_a_name_that_is_no_second_subject_changes_nothing(graph, rest):
    _seed(graph)
    assert ask(graph, f"who calls load_env {rest}") == ask(graph, "who calls load_env")


@pytest.mark.parametrize(
    "signature",
    ["(name: Disk, default: Cache)", "(run_worker())", "(f func(Disk) error, c Cache)",
     "(name: Disk, default: Cache, on_e…", "(): readonly Disk[]", "(name: Disk): Cache"],
)
def test_what_a_signature_names_is_not_asked_about(graph, signature):
    # `ask` prints signatures, so they come back in questions
    _seed(graph)
    assert ask(graph, f"who calls load_env{signature}") == ask(graph, "who calls load_env")


def test_a_type_beside_a_function_it_holds_only_says_where(graph):
    _seed(graph)
    alone = ask(graph, "who calls Disk.save_all")
    assert _heads(alone) == ["callers of app.store.Disk.save_all()"]
    for question in ("who calls Disk.save_all in Disk", "Disk: who calls Disk.save_all",
                     "who calls Disk.save_all, the save_all of Disk"):
        assert ask(graph, question) == alone


def test_an_outer_function_in_brackets_only_says_where(graph):
    _seed(graph)
    graph.query("CREATE (:Function {id: 'ex', name: 'on_exit', qualified_name: 'app.main.run_worker.on_exit'})")
    assert ask(graph, "who calls on_exit (run_worker)") == ask(graph, "who calls on_exit")
    assert _heads(ask(graph, "who calls on_exit and run_worker")) == ["callers of app.main.run_worker.on_exit",
                                                                      "callers of app.main.run_worker()"]


@pytest.mark.parametrize(
    "question",
    ["path from run_worker to load_env", "how does run_worker call load_env", "does run_worker reach load_env"],
)
def test_a_path_question_still_gets_the_path(graph, question):
    _seed(graph)
    text = ask(graph, question)
    assert text.startswith("call path, 2 hop(s):") and "\n\n" not in text


@pytest.mark.parametrize("question", ["{}", "who calls {}", "who calls `{}`?", "who calls {} (load_env)"])
def test_one_node_id_passed_back_is_one_name(graph, question):
    _seed(graph)
    by_name = question.replace(" (load_env)", "").format("load_env")
    assert ask(graph, question.format(_LOAD_ID)) == ask(graph, by_name)


def test_a_full_name_beside_its_short_form_is_one_name(graph):
    _seed(graph)
    graph.query("UNWIND [5, 9] AS line CREATE (:Function {id: 'open' + line, name: 'open_page', "
                "qualified_name: 'app.web.open_page', line_start: line})")
    alone = ask(graph, "who calls app.web.open_page")
    assert alone.startswith("'app.web.open_page' matches 2 symbols")
    assert ask(graph, "who calls app.web.open_page (open_page)") == alone


def test_a_node_id_beside_its_own_name_is_one_name(graph):
    # asked about alone, `load_env` is the one outside the tests, not the one the id names
    _seed(graph)
    in_tests = "python://p/module/tests.test_config.func.load_env()"
    graph.query(
        """
        CREATE (:Module {id:'mt', name:'tests.test_config', file_path:'tests/test_config.py'})-[:HAS_FUNCTION]->
               (:Function {id:$id, name:'load_env', qualified_name:'tests.test_config.load_env', line_start:4})
        """,
        {"id": in_tests},
    )
    alone = ask(graph, f"who calls {in_tests}")
    assert _heads(alone) == ["callers of tests.test_config.load_env"]
    assert ask(graph, f"who calls {in_tests} (load_env)") == alone
