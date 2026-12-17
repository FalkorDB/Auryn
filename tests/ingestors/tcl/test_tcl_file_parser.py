"""The built-in Tcl reader: procs, calls (from procs and from a file's own top-level code),
namespaces, `source`, and the Tcl syntax rules it has to get right to find them."""

from __future__ import annotations

from auryn.ingestors.tcl.file_parser import parse_source


def _parse(text: str):
    return parse_source(text.encode(), "t.tcl")


def _calls(fn_or_file) -> set[str]:
    return {c.name for c in fn_or_file.calls}


def test_proc_and_its_calls():
    rf = _parse("proc greet {name} {\n    helper $name\n    set x [compute 1]\n    puts hi\n}\n")
    (fn,) = rf.functions
    assert (fn.name, fn.line_start, fn.line_end) == ("greet", 1, 5)
    assert _calls(fn) == {"helper", "compute"}  # `set`/`puts` are built-ins; [..] is a call
    assert fn.source.startswith("proc greet") and fn.source.endswith("}")


def test_top_level_code_calls_belong_to_the_file():
    # A test suite's tests run at the top level, inside a framework command's braced body.
    rf = _parse('start_server {tags {"list"}} {\n    test "LPUSH works" {\n        r lpush l a\n'
                '        assert_equal 1 [r llen l]\n    }\n}\n')
    assert not rf.functions
    assert {"start_server", "test", "r", "assert_equal"} <= _calls(rf)


def test_calls_inside_a_proc_are_not_the_files():
    rf = _parse("proc p {} {\n    inner\n}\nouter\n")
    assert _calls(rf.functions[0]) == {"inner"}
    assert _calls(rf) == {"outer"}


def test_namespaced_procs():
    rf = _parse("namespace eval util {\n    proc fmt {x} {\n        pad $x\n    }\n}\nproc ::top::run {} {}\n"
                "proc util::other {} {}\n")
    assert [f.name for f in rf.functions] == ["util::fmt", "top::run", "util::other"]
    assert _calls(rf.functions[0]) == {"pad"}


def test_leading_colons_are_dropped_from_calls():
    assert _calls(_parse("::helper 1\n")) == {"helper"}


def test_dynamic_command_names_are_not_calls():
    assert _calls(_parse("$cmd arg\n[get_cmd] arg\n${x}y arg\n")) == {"get_cmd"}


def test_comments_only_where_a_command_starts():
    rf = _parse("# helper in a comment\nreal_call # not a comment: an argument\n"
                "# continued \\\n hidden_call\n")
    assert _calls(rf) == {"real_call"}


def test_quoted_words_and_substitutions_inside_them():
    assert _calls(_parse('puts "value: [fetch x] and {braces} ; not a split"\n')) == {"fetch"}


def test_semicolons_separate_commands():
    assert _calls(_parse("first; second\n")) == {"first", "second"}


def test_backslash_newline_continues_a_command():
    rf = _parse("call_one a \\\n    b\nsecond_cmd\n")
    assert _calls(rf) == {"call_one", "second_cmd"}  # `b` is an argument, not a command


def test_escaped_braces_dont_count():
    rf = _parse("proc p {} {\n    puts \\}\n    after_brace\n}\n")
    assert _calls(rf.functions[0]) == {"after_brace"}


def test_data_builtins_braced_arguments_are_not_scripts():
    rf = _parse("set l {foo bar}\nlappend l {baz qux}\nexpr {[count] > 0}\nif {$x} {branch_call}\n")
    assert _calls(rf) == {"count", "branch_call"}  # `foo`/`baz` are list data; expr's [..] runs


def test_argument_expansion():
    assert _calls(_parse("{*}$cmd\nrun {*}$args\n")) == {"run"}


def test_source_static_and_dynamic():
    rf = _parse("source tests/support/util.tcl\nsource [file join $dir x.tcl]\nsource $path\n")
    assert [(s.path, s.is_dynamic) for s in rf.sources] == [
        ("tests/support/util.tcl", False), ("[file join $dir x.tcl]", True), ("$path", True)]


def test_call_site_lines():
    rf = _parse("proc p {} {\n    a\n    b\n    a\n}\n")
    lines = {c.name: c.lines for c in rf.functions[0].calls}
    assert lines == {"a": [2, 4], "b": [3]}


def test_doc_is_the_comment_above():
    rf = _parse("# Formats x.\n# Twice.\nproc fmt {x} {}\n")
    assert rf.functions[0].doc == "Formats x.\nTwice."


def test_unbalanced_input_never_raises():
    rf = _parse("proc broken {} {\n    call_a\n    if {x} {\n")
    assert rf.functions[0].name == "broken"
    assert "call_a" in _calls(rf.functions[0])
