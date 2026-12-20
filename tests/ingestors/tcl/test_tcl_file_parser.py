"""The built-in Tcl reader: procs, calls (from procs and from a file's own top-level code),
namespaces, `source`, and the Tcl syntax rules it has to get right to find them."""

from __future__ import annotations

from auryn.ingestors.tcl.file_parser import BUILTIN_COMMANDS, parse_source


def _parse(text: str):
    return parse_source(text.encode(), "t.tcl")


def _calls(fn_or_file) -> set[str]:
    """The non-built-in command names called (built-ins are kept raw; resolution drops them unless
    the project replaces one)."""
    return {c.name for c in fn_or_file.calls} - BUILTIN_COMMANDS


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


def test_builtin_calls_are_kept_for_resolution():
    # `sleep` is a Tclx built-in, but the project may define its own: resolution decides.
    rf = _parse("proc sleep {ms} {after $ms}\nsleep 1\n")
    assert [f.name for f in rf.functions] == ["sleep"]
    assert {c.name for c in rf.calls} == {"sleep"}


def test_quoted_bracket_inside_a_command_substitution():
    rf = _parse('set x [list "] "]\nproc helper {} {}\nhelper\n')
    assert [f.name for f in rf.functions] == ["helper"]
    assert _calls(rf) == {"helper"}


def test_comment_bracket_inside_a_command_substitution():
    rf = _parse("set x [\n# a ] in a comment\nfetch]\nafter_it\n")
    assert _calls(rf) == {"fetch", "after_it"}


def test_braced_source_path_is_static():
    rf = _parse("source {lib.tcl}\nsource {$odd[name].tcl}\n")
    assert [(s.path, s.is_dynamic) for s in rf.sources] == [("lib.tcl", False), ("$odd[name].tcl", False)]


def test_relative_and_absolute_namespace_eval():
    rf = _parse("namespace eval a {\n    namespace eval ab {\n        proc f {} {}\n    }\n"
                "    namespace eval ::b {\n        proc g {} {}\n    }\n}\n")
    assert [f.name for f in rf.functions] == ["a::ab::f", "b::g"]


def test_quoted_command_word_is_a_call():
    assert _calls(_parse('"helper" 1\n"$dyn" 2\n')) == {"helper"}


def test_dict_script_subcommands_run_their_last_word():
    rf = _parse("dict for {k v} $items {helper $v}\ndict map {k v} $d {mapper}\n"
                "dict with cfg {withed}\ndict update cfg k v {updated}\nset d [dict create {a} {not_a_call}]\n")
    assert _calls(rf) == {"helper", "mapper", "withed", "updated"}


def test_braced_and_quoted_proc_names():
    rf = _parse('proc {helper} {} {}\nproc "other" {} {}\n')
    assert [f.name for f in rf.functions] == ["helper", "other"]


def test_unbraced_proc_bodies_are_scripts():
    rf = _parse('proc p {} helper\nproc q {} "other"\n')
    assert _calls(rf.functions[0]) == {"helper"}
    assert _calls(rf.functions[1]) == {"other"}


def test_a_proc_body_built_by_substitution_is_not_the_procs():
    # `make_body` runs when `proc` does (the file's call); the script it builds is unknown.
    rf = _parse('proc p {} [make_body]\nproc q {} "other [at_definition]"\n')
    assert _calls(rf.functions[0]) == set() and _calls(rf.functions[1]) == set()
    assert _calls(rf) == {"make_body", "at_definition"}


def test_call_namespace_is_the_procs_own():
    rf = _parse("proc ns::run {} {\n    helper\n    ::glob_one\n}\n"
                "namespace eval ns {\n    helper\n}\n")
    assert {(c.namespace, c.name) for c in rf.functions[0].calls} == {("ns", "helper"), ("", "glob_one")}
    assert {(c.namespace, c.name) for c in rf.calls} == {("ns", "helper")}


def test_backslash_newline_ends_a_bare_word():
    assert _calls(_parse("helper\\\n    1\n")) == {"helper"}


def test_special_forms_are_recognized_by_their_static_name():
    rf = _parse('"proc" h1 {} {}\n"source" lib.tcl\nnamespace eval {ns} {proc h2 {} {}}\n'
                'namespace eval ns2 "proc h3 {} {}"\n')
    assert [f.name for f in rf.functions] == ["h1", "ns::h2", "ns2::h3"]
    assert [s.path for s in rf.sources] == ["lib.tcl"]


def test_a_source_path_is_not_a_call():
    assert _calls(_parse("source {lib.tcl}\nsource [make_path]\n")) == {"make_path"}


def test_command_names_are_arbitrary_static_strings():
    rf = _parse("proc + {a b} {expr {$a + $b}}\n+ 1 2\n")
    assert [f.name for f in rf.functions] == ["+"]
    assert _calls(rf) == {"+"}


def test_rooted_calls_are_marked():
    rf = _parse("::helper\nhelper\n")
    assert {(c.name, c.rooted) for c in rf.calls} == {("helper", True), ("helper", False)}


def test_lsort_command_runs_its_callback():
    rf = _parse("lsort -command compare $items\nlsort -command {cmp2 x} $l\nlsort {not_a_call b}\n")
    assert _calls(rf) == {"compare", "cmp2"}


def test_builtins_unbraced_script_arguments_are_scripts():
    rf = _parse('catch helper\nif {1} "h2" else h4\nafter 100 tick\neval run_it x\nwhile {1} h3\n'
                "catch $dyn\nafter cancel $id\n")
    assert _calls(rf) == {"helper", "h2", "h4", "tick", "run_it", "h3"}


def test_braced_data_is_literal_except_in_expr():
    rf = _parse("set t {[helper]}\nexpr {[counted] > 0}\nregexp {[a-z]+} $s\nset u [real]\n")
    assert _calls(rf) == {"counted", "real"}


def test_deep_nesting_never_raises():
    rf = _parse("a " + "{a " * 5000 + "}" * 5000 + "\nb " + "[" * 5000 + "\n")
    assert "a" in _calls(rf)


def test_tailcall_target_is_a_call():
    rf = _parse("proc wrapper {} {tailcall helper 1}\n")
    assert _calls(rf.functions[0]) == {"helper"}


def test_eval_uplevel_after_concatenate_their_script_words():
    rf = _parse("eval {set x 1;} helper\nuplevel 1 {set y 2;} h2\nafter 10 {set z 3;} tick\n"
                "eval puts hello\n")
    assert _calls(rf) == {"helper", "h2", "tick"}  # `hello` is an argument of `puts`


def test_after_with_a_dynamic_delay_runs_its_script():
    assert _calls(_parse("after $delay tick\nafter cancel $id\n")) == {"tick"}


def test_namespace_eval_concatenates_its_script_words():
    rf = _parse("namespace eval ns {proc first {} {}; } {proc second {} {}}\n"
                "namespace eval ns2 {proc} {p {} {helper}}\n")
    assert [f.name for f in rf.functions] == ["ns::first", "ns::second", "ns2::p"]
    assert _calls(rf.functions[2]) == {"helper"}


def test_switch_branch_bodies_are_scripts_and_patterns_are_not():
    rf = _parse("switch -- $x {ok helper default fallback}\n"
                "switch -glob $y {\n    a* {h2}\n    b - c h3\n}\n"
                "switch $z pat1 h4 {pat 2} {h5} default -\n")
    assert _calls(rf) == {"helper", "fallback", "h2", "h3", "h4", "h5"}


def test_proc_name_and_formals_substitutions_are_the_defining_scopes():
    rf = _parse("proc [make_name] {} {inner}\nproc p [make_formals] {helper}\n")
    assert [f.name for f in rf.functions] == ["p"]
    assert _calls(rf.functions[0]) == {"helper"}
    assert _calls(rf) == {"make_name", "inner", "make_formals"}


def test_a_brace_inside_a_bare_word_of_a_substitution_is_literal():
    assert _calls(_parse("test [list a{b] {helper}\n")) == {"test", "helper"}


def test_a_quoted_proc_keeps_its_delimiter_in_its_source():
    (fn,) = _parse('"proc" h {} {}\n').functions
    assert fn.source == '"proc" h {} {}'


def test_subst_nocommands_runs_no_command():
    assert _calls(_parse("subst -nocommands {[foo]}\nsubst {[bar]}\n")) == {"bar"}


def test_procs_of_a_concatenated_script_keep_their_own_lines():
    """`namespace eval ns {...} {...}` runs the words concatenated: each proc keeps its own lines."""
    raw = parse_source(b"namespace eval ns {\n    proc a {} {}\n} {\n    proc b {} {\n    }\n}\n", "x.tcl")
    spans = {fn.name: (fn.line_start, fn.line_end) for fn in raw.functions}
    assert spans == {"ns::a": (2, 2), "ns::b": (4, 5)}, spans


def test_static_argument_expansion_splits_braced_words():
    rf = _parse("{*}{helper 1} arg\ncmd {*}{}\n")
    assert _calls(rf) == {"helper", "cmd"}


def test_coroutine_fileevent_and_try_script_positions():
    rf = _parse(
        "coroutine c helper 1\n"
        "fileevent $ch readable on_read\n"
        "fileevent $ch readable\n"
        "try do_work on error {msg opts} {handle_err} finally cleanup\n"
    )
    assert _calls(rf) == {"helper", "on_read", "do_work", "handle_err", "cleanup"}


def test_crlf_line_continuations_and_bracket_comment_continuation():
    rf = _parse("call_one a \\\r\n    not_a_cmd\r\n# comment \\\r\n    still_comment\r\nset x [\\\n# comment ]\nfetch]\nafter_it\n")
    assert _calls(rf) == {"call_one", "fetch", "after_it"}


def test_switch_quoted_branch_bodies_with_variable_substitutions():
    rf = _parse('switch $x {\n    a "helper $val"\n    b "$dyn $val"\n    c {other}\n}\nswitch $y p "multi $val"\n')
    assert _calls(rf) == {"helper", "other", "multi"}


def test_eval_trims_fragments_and_preserves_line_numbers():
    raw = parse_source(b"eval {\n    proc a {} {\n    }\n} {   } {\n    proc b {} {}\n}\n", "e.tcl")
    spans = {fn.name: (fn.line_start, fn.line_end) for fn in raw.functions}
    assert spans == {"a": (2, 3), "b": (5, 5)}, spans


def test_expanded_list_elements_stay_literal():
    """`{*}{[helper]}` expands to the literal word `[helper]`: no command substitution runs."""
    rf = _parse("proc go {} { puts {*}{[helper]} }\n")
    assert "helper" not in _calls(rf.functions[0])


def test_a_try_fall_through_marker_is_no_script():
    """A handler body of `-` falls through to the next handler's: no call named `-`."""
    rf = _parse("proc go {} { try {work} on error {} - on ok {} helper }\n")
    assert _calls(rf.functions[0]) == {"work", "helper"}
    rf = _parse("proc go {} { try {work} on error {} {-} on ok {} helper }\n")
    assert _calls(rf.functions[0]) == {"work", "helper"}


def test_an_escaped_trailing_blank_survives_the_concat():
    """`eval {switch $x \\ } {helper}`: the escaped blank is the pattern, so `helper` is the body."""
    rf = _parse("proc go {x} { eval {switch $x \\ } {helper} }\n")
    assert "helper" in _calls(rf.functions[0])


def test_a_quoted_switch_body_keeps_its_quote_time_substitutions():
    """`switch $x p "set x {[fetch]}"`: `fetch` runs while the quoted body is built."""
    rf = _parse('proc go {x} { switch $x p "set x {[fetch]}" }\n')
    assert "fetch" in _calls(rf.functions[0])


def test_an_escaped_expanded_element_stays_dynamic():
    """`proc {*}{hel\\x70er {} {work}}`: the list decodes the escape, so the name isn't the raw text."""
    rf = _parse("proc {*}{hel\\x70er {} {work}}\n")
    assert not any(f.name == "hel\\x70er" for f in rf.functions)


def test_a_braced_expanded_element_keeps_its_body():
    """`proc {*}{go {} {helper \\n}}`: the body is a braced element, its backslash literal: still a script."""
    rf = _parse("proc {*}{go {} {helper \\n}}\n")
    go = [f for f in rf.functions if f.name.endswith("go")]
    assert go and "helper" in _calls(go[0])


def test_try_variable_lists_are_data():
    """A braced variable list (`{[x]}` is a variable's name there) runs no command."""
    rf = _parse("proc go {} { try {work} on error {[nope]} {helper} }\n")
    assert _calls(rf.functions[0]) == {"work", "helper"}


def test_an_expanded_list_with_an_escape_is_not_expanded():
    """`puts {*}{a\\x20[helper]}`: the list decodes the escape, so its elements aren't read as literals or code."""
    rf = _parse("proc go {} { puts {*}{a\\x20[helper]} }\n")
    assert "helper" not in _calls(rf.functions[0])

