"""Unit tests for the PostToolUse enrichment hook's pure logic (no graph required).

Graph-backed behaviour (callers/callees/impact rendering) is exercised by the benchmark against a
live graph; here we pin the gating, parsing, provenance-envelope, and dispatch that decide *whether*
and *how* the hook fires -- the parts that keep it cheap and unambiguous."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from auryn.hooks import postuse_enrich as h


# ── identifier extraction (the Grep/Bash gate) ─────────────────────────────────────────────


def test_extract_identifier_bare_name():
    assert h._extract_identifier("get_connection") == "get_connection"


def test_extract_identifier_regex_single_token():
    # anchored / metachar-wrapped single identifier still resolves to that identifier
    assert h._extract_identifier(r"^get_connection\b") == "get_connection"
    assert h._extract_identifier(r"def reverse\(") == "reverse"


def test_extract_identifier_multi_token_regex_declines():
    # an alternation names several symbols -> we can't say which -> decline
    assert h._extract_identifier(r"connect|disconnect") is None


def test_extract_identifier_phrase_and_short_decline():
    assert h._extract_identifier("open a database connection") is None  # a phrase, not a symbol
    assert h._extract_identifier("id") is None  # too short (< 3 chars)
    assert h._extract_identifier("") is None


# ── bash parsing (the reflex-through-the-shell gate) ───────────────────────────────────────


def test_bash_query_rg_identifier():
    assert h._bash_query("rg get_connection packages/") == [("grep", "get_connection")]


def test_bash_query_grep_with_flags():
    assert h._bash_query("grep -rn reverse django/urls/") == [("grep", "reverse")]


def test_bash_query_cat_file():
    assert h._bash_query("cat app/db.py") == [("read", "app/db.py")]


def test_bash_query_declines_non_search():
    assert h._bash_query("python manage.py test") == []
    assert h._bash_query("git status") == []
    assert h._bash_query("") == []


def test_bash_query_only_first_pipeline_stage():
    # a search piped into something else is still a search (bare `head` downstream has no args)
    assert h._bash_query("rg reverse | head") == [("grep", "reverse")]


def test_bash_query_pipe_inside_quoted_regex():
    # a `\|` alternation inside quotes must not be mistaken for a shell pipe (real agent behaviour)
    cmd = r'grep -rn "def hybrid_search\|hybrid_search(" --include="*.py" /x | grep -i hybrid_search'
    assert h._bash_query(cmd)[0] == ("grep", "hybrid_search")


def test_bash_query_after_cd_and_sep():
    assert h._bash_query("cd /x && rg get_connection") == [("grep", "get_connection")]


def test_bash_query_grep_dash_e():
    assert h._bash_query("grep -e get_connection app/db.py") == [("grep", "get_connection")]


def test_bash_query_chain_keeps_later_searches():
    # #871: the first search's multi-name pattern is unusable (-> ('grep', None)), but the later
    # search in the same chained command must still surface as a candidate
    cmd = r'cd src; grep -rn "fn a\|fn b" . | head; grep -rn build_batch .'
    assert h._bash_query(cmd) == [("grep", None), ("grep", "build_batch")]


def test_bash_query_chain_read_then_grep_yields_both():
    # #871: a read of a file outside the repo must not swallow the grep after it
    cmd = "cat ../notes/input.json | head; grep -rn build_batch ."
    assert h._bash_query(cmd) == [("read", "../notes/input.json"), ("grep", "build_batch")]


def test_bash_query_unknown_program_then_grep():
    # #871: an unrecognised program (sed) is skipped, not a dead end
    assert h._bash_query("sed -n 1,40p a.rs; grep -rn build_batch .") == [("grep", "build_batch")]


def test_bash_query_own_args_not_parsed_as_programs():
    # an argument that happens to name a read program must not become a candidate
    assert h._bash_query("rg build_batch cat lib/") == [("grep", "build_batch")]


def test_bash_query_attached_separators_still_split():
    # shlex.split would leave `.;` and `a.py|grep` glued, hiding everything after them (#885 review)
    assert h._bash_query("sed -n 1,40p a.rs;grep -rn build_batch .") == [("grep", "build_batch")]
    assert h._bash_query("cat a.py|grep build_batch") == [("read", "a.py"), ("grep", "build_batch")]
    assert h._bash_query('grep -rn "alpha|beta" .; grep -rn build_batch .') == [
        ("grep", None), ("grep", "build_batch")]


def test_bash_query_value_flags_do_not_donate_operands():
    # a flag's consumed value must not become the pattern/file (#885 review)
    assert h._bash_query("rg --glob '*.rs' build_batch .") == [("grep", "build_batch")]
    assert h._bash_query("head -n 40 src/runtime.rs") == [("read", "src/runtime.rs")]
    # ... but a value flag dangling at a separator must not eat the next program
    assert h._bash_query("rg --glob | grep build_batch .") == [("grep", "build_batch")]


def test_bash_query_program_names_as_arguments_are_ignored():
    # `grep` as an ORDINARY argument (`echo grep x`) is not an invocation; after a wrapper that
    # runs its argument as a command (`xargs`, `sudo`, `timeout 5`) it IS one (#885 review r4)
    assert h._bash_query("echo grep build_batch") == []
    assert h._bash_query("grep 'alpha|beta' .; echo grep build_batch") == [("grep", None)]
    assert h._bash_query("find . -name '*.rs' | xargs grep build_batch") == [("grep", "build_batch")]
    assert h._bash_query("timeout 5 grep build_batch src/") == [("grep", "build_batch")]
    assert h._bash_query("FOO=1 grep build_batch src/") == [("grep", "build_batch")]


def test_bash_query_wrapper_value_flags_and_redirects():
    # a wrapper's option value is not the wrapped command (#885 review r5) ...
    assert h._bash_query("sudo -u alice grep build_batch .") == [("grep", "build_batch")]
    assert h._bash_query("env -u UNUSED grep build_batch .") == [("grep", "build_batch")]
    # ... and a redirect's successor is a FILENAME, not a new command
    assert h._bash_query("echo done > grep build_batch") == []
    assert h._bash_query("grep build_batch src/ > out.txt; rg other_sym .") == [
        ("grep", "build_batch"), ("grep", "other_sym")]


def test_bash_query_pattern_file_search_is_unusable():
    # `-f patterns.txt` supplies the patterns from a file -- the first positional is an INPUT file,
    # not a symbol; the candidate is unusable and dispatch falls through (#885 review r3)
    assert h._bash_query("grep -f patterns.txt build_batch") == [("grep", None)]
    assert h._bash_query("grep -f pats.txt src/; grep -rn build_batch .") == [
        ("grep", None), ("grep", "build_batch")]


def test_bash_query_newline_separates_commands():
    # bash ends a command at an unquoted newline like `;`, but shlex eats newlines as whitespace --
    # without the line split, the second command is consumed as the first one's arguments (#885 r3)
    assert h._bash_query("grep 'alpha|beta' .\ngrep build_batch .") == [
        ("grep", None), ("grep", "build_batch")]


def test_bash_query_quoted_newlines_and_continuations():
    # a newline INSIDE quotes is text, not a command boundary -- the interior line must not read
    # as a search (#885 review r6) ...
    assert h._bash_query("printf 'hello\ngrep build_batch .\nworld'") == []
    # ... and a backslash-newline continuation keeps one command across lines
    assert h._bash_query("grep \\\nbuild_batch .") == [("grep", "build_batch")]


def test_bash_query_value_flags_are_per_program():
    # `-n` is a boolean line-number flag for grep/rg/cat -- it must NOT consume the pattern/file;
    # only for head/tail does it take a count (#885 review r2)
    assert h._bash_query("grep -n build_batch .") == [("grep", "build_batch")]
    assert h._bash_query("rg -n build_batch src/") == [("grep", "build_batch")]
    assert h._bash_query("cat -n app/db.py") == [("read", "app/db.py")]
    assert h._bash_query("tail -n 20 app/db.py") == [("read", "app/db.py")]


# ── placeholder filtering (don't enrich on cross-repo/stdlib placeholders) ──────────────────


def test_is_real_definition():
    real = {"id": "python://proj/module/app.db.func.get_connection()", "properties": {}}
    extern = {"id": "extern://python/os._Environ::get", "properties": {"resolved": False, "origin": "stdlib"}}
    unresolved = {"id": "python://x", "properties": {"resolved": False}}
    assert h._is_real_definition(real) is True
    assert h._is_real_definition(extern) is False
    assert h._is_real_definition(unresolved) is False


# ── twin union (recover caller edges stranded on a linkage_key twin) ────────────────────────


def test_traversal_ids_includes_linkage_twin():
    node = {"id": "python://proj/module/m.func.f()",
            "properties": {"linkage_key": "extern://python/m::f"}}
    ids = h._traversal_ids(node)
    assert node["id"] in ids and "extern://python/m::f" in ids


def test_traversal_ids_no_twin():
    node = {"id": "python://proj/module/m.func.f()", "properties": {}}
    assert h._traversal_ids(node) == ["python://proj/module/m.func.f()"]


# ── provenance envelope + token budget ─────────────────────────────────────────────────────


def test_envelope_is_self_labelling():
    ctx = h.GraphContext(h.HookConfig(graph_name="g"))
    ctx._status = {"has_data": True, "node_count": 100}  # avoid a real connection
    text = h._envelope(ctx, h.HookConfig(graph_name="g"), 'Grep "foo"', "foo → Function\n  called by (1): bar")
    assert text is not None
    assert text.startswith(h._ENVELOPE_OPEN) and text.rstrip().endswith(h._ENVELOPE_CLOSE)
    assert "NOT part of the tool result" in text
    assert 'Grep "foo"' in text  # trigger tied to the exact call


def test_envelope_respects_token_budget():
    ctx = h.GraphContext(h.HookConfig(graph_name="g"))
    ctx._status = {"has_data": True, "node_count": 100}
    tiny = h.HookConfig(graph_name="g", max_tokens=5)  # smaller than even the header
    assert h._envelope(ctx, tiny, "Grep \"foo\"", "x" * 4000) is None


# ── dispatch ───────────────────────────────────────────────────────────────────────────────


def test_enrich_disabled_is_silent():
    cfg = h.HookConfig(enabled=False)
    r = h.enrich({"tool_name": "Grep", "tool_input": {"pattern": "x"}}, h.GraphContext(cfg), cfg)
    assert not r.fired and r.reason == "disabled"


def test_enrich_unmatched_tool_is_silent():
    cfg = h.HookConfig()
    r = h.enrich({"tool_name": "TodoWrite", "tool_input": {}}, h.GraphContext(cfg), cfg)
    assert not r.fired and r.reason == "tool-not-matched"


def test_enrich_grep_non_symbol_is_silent():
    cfg = h.HookConfig()
    r = h.enrich({"tool_name": "Grep", "tool_input": {"pattern": "open a file"}}, h.GraphContext(cfg), cfg)
    assert not r.fired and r.reason == "not-a-symbol"


def test_result_token_estimate():
    assert h.EnrichResult(context="abcd" * 10).injected_tokens == 10
    assert h.EnrichResult(context=None).injected_tokens == 0


def test_enrich_bash_tries_later_candidates(monkeypatch):
    """#871: the read candidate yields nothing; enrich must fall through to the later grep."""
    cfg = h.HookConfig(graph_name="g")
    ctx = h.GraphContext(cfg)
    calls: list[tuple[str, str]] = []

    def fake_read(event, fp, c, cf, *, trigger):
        calls.append(("read", fp))
        return h.EnrichResult(reason="no-graph-hit")

    def fake_lookup(event, ident, c, cf, *, trigger):
        calls.append(("grep", ident))
        return h.EnrichResult(context="CTX", reason="ok")

    monkeypatch.setattr(h, "_enrich_read", fake_read)
    monkeypatch.setattr(h, "_enrich_symbol_lookup", fake_lookup)
    event = {"tool_name": "Bash", "tool_input": {"command": "cat ../notes/x.json | head; grep -rn build_batch ."}}
    r = h.enrich(event, ctx, cfg)
    assert calls == [("read", "../notes/x.json"), ("grep", "build_batch")]
    assert r.context == "CTX"


def test_enrich_bash_search_not_symbol_reason():
    # #871: a search WAS present but its pattern names several symbols -> its own reason, not
    # the generic bash-not-search (which hides how often the hook sees a search and declines)
    cfg = h.HookConfig()
    event = {"tool_name": "Bash", "tool_input": {"command": r'grep -rn "fn a\|fn b" src/'}}
    r = h.enrich(event, h.GraphContext(cfg), cfg)
    assert not r.fired and r.reason == "bash-search-not-symbol"


def test_enrich_read_deduped_by_file(monkeypatch):
    """#871: a re-read of an already-enriched file (another line range) must not re-send the block."""
    cfg = h.HookConfig(graph_name="g")
    ctx = h.GraphContext(cfg)
    ctx._status = {"has_data": True}
    monkeypatch.setattr(h, "_repo_relative", lambda event, fp: "app/db.py")
    monkeypatch.setattr(h, "_load_seen", lambda event, c: {"file:app/db.py"})
    r = h._enrich_read({}, "app/db.py", ctx, cfg, trigger="Read db.py")
    assert not r.fired and r.reason == "deduped"


def test_enrich_read_overbudget_envelope_does_not_mark_seen(monkeypatch):
    """#885 review: an over-budget envelope returns None -- the read did NOT fire, so the file must
    not be marked seen (a later read may have the budget)."""
    cfg = h.HookConfig(graph_name="g")
    ctx = h.GraphContext(cfg)
    ctx._status = {"has_data": True}

    class _FakeGraph:
        def ro_query(self, q, params):
            return type("R", (), {"result_set": []})()

    ctx._graph = _FakeGraph()
    saved: list[set] = []
    monkeypatch.setattr(h, "_repo_relative", lambda event, fp: "app/db.py")
    monkeypatch.setattr(h, "_load_seen", lambda event, c: set())
    monkeypatch.setattr(h, "_save_seen", lambda event, c, seen: saved.append(set(seen)))
    monkeypatch.setattr(h, "_file_defined_symbols",
                        lambda graph, path: [{"id": "s1", "name": "foo", "kind": "Function"}])
    monkeypatch.setattr(h, "_union_neighbors", lambda graph, fn, ids: [{"id": "ext1", "name": "bar"}])
    monkeypatch.setattr(h, "_envelope", lambda c, cf, trigger, body: None)
    r = h._enrich_read({}, "app/db.py", ctx, cfg, trigger="Read db.py")
    assert r.context is None
    assert saved == []  # nothing persisted -> the next read is not suppressed as deduped


def test_loc_falls_back_to_defining_file():
    # #870: Rust symbol nodes carry no path property of their own -- the locator must come from
    # the defining File node instead of printing a bare `line 1561`
    class _FakeGraph:
        def ro_query(self, q, params):
            rows = [["graph/src/runtime.rs"]] if q.startswith("MATCH (f:File)-[:DEFINES]") else []
            return type("R", (), {"result_set": rows})()

    node = {"id": "rust://p/x.fn.f()", "properties": {"line_start": 1561}}
    assert h._loc(node, _FakeGraph()) == "graph/src/runtime.rs:1561"
    assert h._loc(node) == "line 1561"  # no graph -> prior behaviour


def test_file_defined_symbols_unions_direct_defines(monkeypatch):
    """#870: ranges found SOME symbols (top-level types), but a Rust file's free functions and impl
    methods attach only via File-DEFINES -- they must be unioned in, not skipped because the ranges
    result was non-empty."""
    import auryn.core.impact as impact_mod

    monkeypatch.setattr(impact_mod, "symbols_in_ranges",
                        lambda graph, ranges: ([{"id": "t1", "name": "Config", "kind": "Struct"}], {}))

    class _FakeGraph:
        def ro_query(self, q, params):
            rows = [["m1", "run", "Method"], ["t1", "Config", "Struct"]] if "{path: $p}" in q else []
            return type("R", (), {"result_set": rows})()

    out = h._file_defined_symbols(_FakeGraph(), "graph/src/runtime.rs")
    assert {s["id"] for s in out} == {"t1", "m1"}  # unioned, deduped by id


def test_file_defined_symbols_suffix_fallback_runs(monkeypatch):
    """#869: when the exact-path match finds nothing, the suffix fallback must run. Its queries embed
    ``semantic_label("n")``, which the module must import -- otherwise building the query tuple raises
    ``NameError`` (swallowed upstream as ``no-graph-hit``), so any non-exact path silently resolves to
    nothing. This exercises the fallback with a stub graph and asserts it both runs and resolves."""
    import auryn.core.impact as impact_mod

    monkeypatch.setattr(impact_mod, "symbols_in_ranges", lambda graph, ranges: ([], {}))

    class _FakeGraph:
        def __init__(self):
            self.queries: list[str] = []

        def ro_query(self, q, params):
            self.queries.append(q)
            rows = [["id1", "foo", "Function"]] if "n.file_path ENDS WITH" in q else []
            return type("R", (), {"result_set": rows})()

    g = _FakeGraph()
    out = h._file_defined_symbols(g, "/abs/root/src/pkg/mod.py")

    # The fallback actually ran (it would have raised NameError at query-build time without the
    # import), and every query carried the semantic_label expression.
    assert g.queries and all("[l IN labels(n)" in q for q in g.queries)
    assert out == [{"id": "id1", "name": "foo", "kind": "Function"}]


def test_related_search_embeds_with_the_configured_model(monkeypatch):
    """Regression: the hook built its embedder with the default model even when AURYN_EMBED_MODEL
    picked another one for indexing, so its vector half searched the graph with the wrong model."""
    import auryn.core.embeddings as embeddings

    built_with = []
    monkeypatch.setenv("AURYN_EMBED", "1")
    monkeypatch.setenv("AURYN_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    monkeypatch.setattr(embeddings, "get_embedder", lambda model_id=None, **_k: built_with.append(model_id) or object())

    assert h.GraphContext(h.HookConfig(vector=True)).embedder() is not None
    assert built_with == ["BAAI/bge-small-en-v1.5"]


# ── the edit hook ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("names, budget", [(["alpha"], 220), ([], 220), (["alpha"], 110)],
                         ids=["symbols", "no-symbols", "small-budget"])
def test_edit_says_when_the_symbols_may_be_wrong(monkeypatch, tmp_path, names, budget):
    """Review (#1258): the report's warning that the graph holds another version of the file was
    dropped, so the names under it read as certain."""
    from auryn.core import impact

    monkeypatch.setattr(h, "_repo_root", lambda event: tmp_path)
    monkeypatch.setattr(impact, "git_diff", lambda *a, **k: "")
    monkeypatch.setattr(impact, "git_toplevel", lambda repo: repo)
    monkeypatch.setattr(impact, "impact_of_diff", lambda *a, **k: {
        "changed_symbols": [{"id": n, "name": n, "kind": "Function"} for n in names],
        "stale_files": ["m.py"], "flags": ["m.py changed since the graph was synced"], "impact": {"total_affected": 0}})
    ctx = SimpleNamespace(status=lambda: {"has_data": True, "node_count": 3}, graph=None)

    got = h._enrich_edit({}, ctx, h.HookConfig(max_tokens=budget))
    assert "m.py changed since the graph was synced" in got.context
    assert got.symbols == names
