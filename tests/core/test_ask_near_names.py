"""A code name the graph has no symbol for is answered through its nearest existing name, a where-question
whose code names are all missing gets the code that mentions its words (not a plain word taken as the
symbol), and a name with no near name gets a text search of each project's files: never an empty answer."""

from __future__ import annotations

import time

from auryn.core import ask as ask_mod
from auryn.core import text_search

_PARSE = """public static parseBool(value: string): boolean {
  return value === 'true';
}"""
_INSTALL = """installTo(server: Server) {
  const config = {inputSchema: this.inputSchema};
  config.outputSchema = this.outputSchema.shape;
}"""
_TRIM = """func (e *Engine) receive(list []Entry) {
\tif len(list) > e.limit {
\t\tlist = list[:e.limit] // the queue is truncated to the limit
\t}
}"""


def _graph(graph, folder=None) -> None:
    graph.query(
        """
        CREATE (:Entity:Project {id: 'ts://kit', name: 'kit', repo_uri: $root}),
               (:Entity:Method {id: 'ts://kit/module/src/util.ts.class.Util.method.parseBool(value)', name: 'parseBool',
                                qualified_name: 'Util.parseBool', file_path: 'src/util.ts', line_start: 160,
                                source: $parse}),
               (:Entity:Function {id: 'ts://kit/module/src/main.ts.func.run()', name: 'run', qualified_name: 'run',
                                  file_path: 'src/main.ts', line_start: 300,
                                  source: 'function run() {\\n  const push = Util.parseBool(process.env.PUSH);\\n}'}),
               (:Entity:Property {id: 'ts://kit/module/src/tool.ts.class.Tool.prop.outputSchema', name: 'outputSchema',
                                  qualified_name: 'Tool.outputSchema', file_path: 'src/tool.ts', line_start: 20}),
               (:Entity:Method {id: 'ts://kit/module/src/tool.ts.class.Tool.method.installTo(server)', name: 'installTo',
                                qualified_name: 'Tool.installTo', file_path: 'src/tool.ts', line_start: 66,
                                source: $install}),
               (:Entity:Function {id: 'ts://kit/module/src/widget.ts.func.widget()', name: 'widget',
                                  qualified_name: 'widget', file_path: 'src/widget.ts', line_start: 1, source: 'x'}),
               (:Entity:Method {id: 'go://srv/package/engine.struct.Engine.method.receive()', name: 'receive',
                                qualified_name: 'engine.Engine.receive', file_path: 'engine/engine.go',
                                line_start: 700, source: $trim})
        """,
        {"root": str(folder) if folder else "/nowhere/kit", "parse": _PARSE, "install": _INSTALL, "trim": _TRIM},
    )


def test_a_missing_name_is_answered_through_its_nearest_name(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "parseBoolOrDefault and boolean environment variable parsing")
    assert answer.startswith("no symbol is named parseBoolOrDefault; the nearest name in the graph is parseBool:"), answer
    assert "src/util.ts:160" in answer
    assert "kit/src/main.ts:300" in answer  # where it is used


def test_a_dotted_name_falls_back_to_its_code_shaped_part(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "where is outputSchema.parse used")
    assert answer.startswith("no symbol is named outputSchema.parse; the nearest name in the graph is outputSchema:")
    assert "kit/src/tool.ts:66  Tool.installTo" in answer, answer


def test_a_name_with_no_near_name_gets_a_text_search_of_the_project_files(graph, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "schema.ts").write_text("export const Result = z.object({\n  name: z.string(),\n"
                                                "  brand_id: z.string().optional(),\n});\n")
    (tmp_path / "README.md").write_text("nothing here\n")
    _graph(graph, tmp_path)
    answer = ask_mod.ask(graph, "where is brand_id defined in the result schema")
    assert "text search for 'brand_id' in each project's files" in answer, answer
    assert "kit: 1 file(s)" in answer
    assert "kit/src/schema.ts:3  brand_id: z.string().optional()," in answer


def test_the_answer_is_never_empty(graph, tmp_path):
    _graph(graph, tmp_path)
    answer = ask_mod.ask(graph, "where is frobnicate_widgets_now handled")
    assert answer.strip(), answer
    assert "kit: no match" in answer


def test_a_where_question_whose_code_names_are_missing_gets_the_code_with_its_words(graph):
    _graph(graph)
    answer = ask_mod.ask(graph, "where is the widget queue truncated to the limit (CVE-2020-1234 fix)")
    # `widget` is a plain word: the functions holding the question's words come first, not widget()
    assert answer.startswith("no function is named in the question"), answer
    assert "srv/engine/engine.go:700  engine.Engine.receive" in answer
    assert "list = list[:e.limit] // the queue is truncated to the limit" in answer


def test_a_dashed_identifier_is_searched_as_text():
    assert ask_mod._DASHED.findall("the CVE-2023-25568 fix in license-files") == ["CVE-2023-25568", "license-files"]


def test_the_nearest_name_prefers_a_code_shaped_prefix(graph):
    _graph(graph)
    assert ask_mod._near_name(graph, "parseBoolOrDefault") == "parseBool"
    assert ask_mod._near_name(graph, "outputSchema.parse") == "outputSchema"
    assert ask_mod._near_name(graph, "Runner.parseBool") == "parseBool"  # the name on another owner
    assert ask_mod._near_name(graph, "def.into") is None
    assert ask_mod._near_name(graph, "installTo2") is None
    assert ask_mod._near_name(graph, "parseB") == "parseBool"  # the shortest name it starts


def test_a_name_split_across_lines_is_not_a_match(graph, tmp_path):
    (tmp_path / "a.ts").write_text("const brand\nId = 1\n")
    _graph(graph, tmp_path)
    answer = ask_mod.ask(graph, "where is brandId set")
    assert "kit: no match" in answer, answer


def test_a_long_answer_is_cut_at_a_line_end(graph):
    text = "\n".join(f"line {k}" for k in range(1000))
    cut = ask_mod._clip(text, 500)
    assert len(cut) <= 500 and cut.endswith("cut to keep the answer short (ask about one symbol for all of it)")
    assert ask_mod._clip("short", 500) == "short"


def test_a_missing_name_does_not_hide_one_that_exists(graph):
    _graph(graph)
    graph.query("CREATE (:Entity:Class {id: 'ts://kit/module/src/util.ts.class.Util', name: 'Util', qualified_name: 'Util', "
                "file_path: 'src/util.ts', line_start: 150}), "
                "(:Entity:Function {id: 'ts://kit/module/src/opts.ts.func.opts()', name: 'opts', qualified_name: 'opts', "
                "file_path: 'src/opts.ts', line_start: 5, source: 'function opts() {\\n  return {fallbackMode: 1};\\n}'})")
    util = ask_mod.cx.resolve_hits(graph, "Util")[0][0]
    q = "where is the Util flag read (fallbackMode, parseBool)"
    # the answer is about the plainer `Util`: a missing code name beside one that exists must not take it over
    assert ask_mod._better_named(graph, q, (util, "Util"), None) is None
    only_missing = ask_mod._better_named(graph, "where is the Util flag fallbackMode read", (util, "Util"), None)
    assert only_missing.startswith("no symbol is named fallbackMode; it is in the code of 1"), only_missing


def test_a_doc_heading_is_no_nearest_name(graph):
    # a docs-layer heading can start with a code name ("parseConfigFile options"); it names no code
    graph.query(
        "CREATE (:Entity:Section {id: 'doc://r/README.md#opts', name: 'parseConfigFile options', "
        "qualified_name: 'README.md#opts', path: 'README.md', line_start: 1})"
    )
    answer = ask_mod.ask(graph, "who calls parseConfigFile")
    assert "nearest name" not in answer, answer


def test_a_nearest_name_with_a_backslash_is_put_in_as_written(graph):
    # a PHP name holds backslashes; swapped into the question, they are not read as escapes
    graph.query("CREATE (:Entity:Namespace {id: $id, name: $name})",
                {"id": "php://r/ns.Queue\\Worker", "name": "Queue\\Worker"})
    answer = ask_mod.ask(graph, "how does App\\Queue work")
    assert answer.startswith("no symbol is named App\\Queue; the nearest name in the graph is Queue\\Worker:"), answer


def test_the_text_search_skips_hidden_files_and_links(tmp_path):
    # like a grep's defaults: a hidden file and a link out of the project are not read
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("token = read('api_token_key')\n")
    (proj / ".local_notes").write_text("API_TOKEN_KEY=abc\n")
    (tmp_path / "outside.txt").write_text("api_token_key = xyz\n")
    (proj / "notes.txt").symlink_to(tmp_path / "outside.txt")
    hits, whole = text_search.search(proj, ["api_token_key"], time.monotonic() + 5)
    assert whole and [h[0] for h in hits] == ["app.py"], hits


def test_a_scan_that_fails_leaves_the_plain_answer(graph, monkeypatch):
    # the uses scan reads every function's code: when it fails (a timeout on a huge graph), the
    # question still gets its plain answer, not an error
    graph.query(
        """
        CREATE (f:Entity:Function {id: 'python://app/lib.load', name: 'load', qualified_name: 'lib.load',
                                   file_path: 'lib.py', line_start: 1, source: 'def load():\\n    pass'}),
               (g:Entity:Function {id: 'python://app/lib.main', name: 'main', qualified_name: 'lib.main',
                                   file_path: 'lib.py', line_start: 5, source: 'def main():\\n    load()'})
        CREATE (g)-[:CALLS {resolution: 'resolved', lines: [6]}]->(f)
        """
    )

    def timed_out(*_args, **_kwargs):
        raise RuntimeError("Query timed out")

    monkeypatch.setattr(ask_mod, "_uses", timed_out)
    answer = ask_mod.ask(graph, "who calls load")
    assert answer.startswith("callers of lib.load"), answer
    assert answer == ask_mod.answer(graph, ask_mod.route(graph, "who calls load"), None)
