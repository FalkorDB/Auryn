"""The Claude Code PreToolUse hook (core/nudge_hook.py): a search that names a symbol or file in the
repo's graph gets the graph's answer as `additionalContext` -- the location, its callers with their
call lines, and the `related` pointer -- up to 3 new symbols per agent and 6 per session, never
blocking, silent without a graph, and robust to any payload."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from auryn.core import nudge_hook

# OS-essential env vars the child interpreter needs to START (beyond the isolated HOME/AURYN_HOME +
# minimal PATH this suite deliberately uses to prove the hook shells out to nothing). On Windows,
# `import auryn` pulls in asyncio -> `_overlapped`, whose Winsock init fails without SystemRoot
# (WinError 10106); a real Claude Code hook inherits the full user env, so carry these through.
_OS_ESSENTIAL_ENV = (
    "SystemRoot", "SYSTEMROOT", "SystemDrive", "windir", "PATHEXT", "COMSPEC",
    "TEMP", "TMP", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "APPDATA", "LOCALAPPDATA",
)


def _hook_env(home: Path) -> dict:
    env = {"AURYN_HOME": str(home), "HOME": str(home), "PATH": "/usr/bin:/bin"}
    env.update({k: os.environ[k] for k in _OS_ESSENTIAL_ENV if k in os.environ})
    return env
from auryn.core.app_config import RepoRegistration, register_repo


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    monkeypatch.setenv("AURYN_HOME", str(tmp_path / "auryn-home"))


def _seed(graph) -> None:
    graph.query(
        """
        CREATE (m:Module {id:'m', name:'util', file_path:'pkg/util.py'}),
               (m2:Module {id:'m2', name:'svc', file_path:'pkg/svc.py'}),
               (t:Function {id:'t', name:'sanitize_label', qualified_name:'pkg.util.sanitize_label',
                            signature:'sanitize_label(label: str) -> str', line_start:7}),
               (a:Function {id:'a', name:'save', qualified_name:'pkg.svc.save', line_start:20,
                            source:'def save(x):\n    y = 1\n    return sanitize_label(x)'}),
               (b:Function {id:'b', name:'load', qualified_name:'pkg.svc.load', line_start:40}),
               (c:Function {id:'c', name:'parse_header', qualified_name:'pkg.svc.parse_header', line_start:60}),
               (d:Function {id:'d', name:'read_body', qualified_name:'pkg.svc.read_body', line_start:80}),
               (p:Parameter {id:'p', name:'label'})
        CREATE (m)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a), (m2)-[:HAS_FUNCTION]->(b),
               (m2)-[:HAS_FUNCTION]->(c), (m2)-[:HAS_FUNCTION]->(d),
               (k:Class {id:'k', name:'Parser', qualified_name:'pkg.svc.Parser', line_start:100}),
               (ki:Method {id:'ki', name:'__init__', qualified_name:'pkg.svc.Parser.__init__', line_start:101}),
               (m2)-[:HAS_TYPE]->(k), (k)-[:HAS_METHOD]->(ki), (d)-[:CALLS {lines:[82]}]->(ki),
               (a)-[:CALLS {lines:[22]}]->(t), (b)-[:CALLS]->(t)
        """
    )


@pytest.fixture
def indexed(tmp_path, graph):
    """A git repo registered against the test graph; returns (repo, provider)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    register_repo(RepoRegistration(local_dir=str(repo.resolve()), graph_name=graph.name))
    _seed(graph)
    return repo, (lambda name: graph if name == graph.name else None)


def _event(repo: Path, tool: str, tool_input, session: str = "s1", agent: str | None = None) -> dict:
    payload = {"session_id": session, "cwd": str(repo), "hook_event_name": "PreToolUse",
               "tool_name": tool, "tool_input": tool_input}
    if agent:
        payload["agent_id"] = agent
    return payload


def _context(out: str) -> str:
    data = json.loads(out)
    # never blocks: the ONLY thing returned is additional context -- no decision, no rewritten input
    assert set(data) == {"hookSpecificOutput"}
    assert set(data["hookSpecificOutput"]) == {"hookEventName", "additionalContext"}
    assert data["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    return data["hookSpecificOutput"]["additionalContext"]


def _run_hook(stdin: str, home: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "auryn", "hook", "pre-tool-use"], input=stdin, capture_output=True,
        text=True, env=_hook_env(home), timeout=30,
    )


# -- silent paths ------------------------------------------------------------------------------


def test_silent_when_the_repo_has_no_graph(tmp_path):
    repo = tmp_path / "plain"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    event = _event(repo, "Grep", {"pattern": "sanitize_label"})
    assert nudge_hook.pre_tool_use(event, graph_provider=lambda name: pytest.fail("no graph to ask")) == ""

    proc = _run_hook(json.dumps(event), tmp_path / "auryn-home")
    assert proc.returncode == 0 and proc.stdout == ""


def test_silent_when_no_server_is_running(tmp_path, indexed):
    # registered repo, but no FalkorDB up: the hook must not start one, just stay quiet
    repo, _ = indexed
    proc = _run_hook(json.dumps(_event(repo, "Grep", {"pattern": "sanitize_label"})), tmp_path / "auryn-home")
    assert proc.returncode == 0 and proc.stdout == ""


@pytest.mark.parametrize("stdin", [
    "", "not json", "[1, 2]", "null", '{"tool_name": 5}', '{"tool_name": "Grep", "tool_input": "x"}',
    '{"tool_name": "Grep", "tool_input": {"pattern": null}}', '{"tool_name": "Bash", "tool_input": {"command": "grep \\"unclosed"}}',
])
def test_survives_a_bad_payload(tmp_path, stdin):
    proc = _run_hook(stdin, tmp_path / "auryn-home")
    assert proc.returncode == 0 and proc.stdout == ""


def test_non_search_calls_are_ignored_without_touching_state(indexed):
    repo, provider = indexed
    for tool, tin in (("Bash", {"command": "ls -la && cat README.md"}), ("Read", {"file_path": "pkg/util.py"}),
                      ("Grep", {"pattern": "TODO|import os"})):
        assert nudge_hook.pre_tool_use(_event(repo, tool, tin), graph_provider=provider) == ""
    assert not (nudge_hook._state_dir() / "s1.json").exists()


# -- the nudge ---------------------------------------------------------------------------------


def test_a_search_naming_a_graph_symbol_gets_its_callers_with_call_lines(indexed):
    repo, provider = indexed
    text = _context(nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": r"def sanitize_label\("}), graph_provider=provider))
    assert text.startswith("[auryn] `sanitize_label` is at pkg/util.py:7 (2 callers, 0 callees)")
    # the answer itself: each caller under its file, with the call line and its code
    assert "pkg/svc.py" in text
    assert "L20  save(x)" in text or "L20  save" in text
    assert "call L22: return sanitize_label(x)" in text
    assert "L40  load" in text
    assert "`auryn callers sanitize_label --depth 3`" in text
    assert len(text) <= 1600

    # the same symbol again is not repeated...
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider) == ""
    # ...but a new one is answered (no callers here, so its callees)
    text = _context(nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "save"}), graph_provider=provider))
    assert text.startswith("[auryn] `save` is at pkg/svc.py:20 (0 callers, 1 callees)")
    assert "sanitize_label" in text


def test_a_class_is_answered_with_who_constructs_it(indexed):
    repo, provider = indexed
    text = _context(nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "class Parser"}), graph_provider=provider))
    assert text.startswith("[auryn] `Parser` is at pkg/svc.py:100 (constructed in 1 place(s), tests included).")
    assert "L80  read_body" in text and "call L82" in text


def test_a_repeat_search_does_not_fall_through_to_a_same_name_sibling(graph, indexed):
    repo, provider = indexed
    graph.query("MATCH (m:Module {id:'m'}) CREATE (m)-[:HAS_FUNCTION]->(:Function {id:'t2', "
                "name:'sanitize_label', qualified_name:'pkg.other.sanitize_label', line_start:3})")
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider)
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider) == ""


def test_a_slow_listing_still_sends_the_lead(indexed, monkeypatch):
    repo, provider = indexed

    def slow_listing(*a, **k):
        time.sleep(3)
        return "never"

    monkeypatch.setattr(nudge_hook, "_listing", slow_listing)
    t0 = time.monotonic()
    text = _context(nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider, budget_s=0.6))
    assert time.monotonic() - t0 < 1.5
    assert text.startswith("[auryn] `sanitize_label` is at pkg/util.py:7 (2 callers, 0 callees). More from Bash")


def test_a_symbol_with_no_calls_gets_the_location_only(indexed):
    repo, provider = indexed
    text = _context(nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "parse_header"}), graph_provider=provider))
    assert text.startswith("[auryn] `parse_header` is at pkg/svc.py:60 (0 callers, 0 callees). More from Bash")


def test_bash_grep_and_find_and_glob_files_are_nudged(indexed):
    repo, provider = indexed
    out = nudge_hook.pre_tool_use(
        _event(repo, "Bash", {"command": "cd x && grep -rn 'sanitize_label' pkg/ | head"}, session="b"),
        graph_provider=provider)
    assert "`sanitize_label` is at pkg/util.py:7" in _context(out)

    out = nudge_hook.pre_tool_use(
        _event(repo, "Bash", {"command": "find . -name svc.py"}, session="f"), graph_provider=provider)
    assert _context(out).startswith("[auryn] pkg/svc.py is in the code graph.")

    out = nudge_hook.pre_tool_use(
        _event(repo, "Glob", {"pattern": "**/util.py"}, session="g"), graph_provider=provider)
    assert _context(out).startswith("[auryn] pkg/util.py is in the code graph.")


def test_each_agent_gets_up_to_three_answers_and_a_session_six(indexed):
    repo, provider = indexed
    symbols = ("sanitize_label", "save", "load", "parse_header")
    got = [nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": s}), graph_provider=provider)
           for s in symbols]
    assert [bool(o) for o in got] == [True, True, True, False]  # the per-agent cap (3)
    # a subagent has its own three...
    got = [nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": s}, agent="sub-1"), graph_provider=provider)
           for s in symbols]
    assert [bool(o) for o in got] == [True, True, True, False]
    # ...and the session cap (6) applies across agents
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "read_body"}, agent="sub-2"), graph_provider=provider) == ""
    # a different session starts over
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": "save"}, session="s2"), graph_provider=provider)


def test_an_agent_that_already_used_auryn_still_gets_answers(indexed):
    repo, provider = indexed
    assert nudge_hook.pre_tool_use(
        _event(repo, "mcp__auryn__related", {"node_id": "save"}), graph_provider=provider) == ""
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider)
    state = json.loads((nudge_hook._state_dir() / "s1.json").read_text())
    assert state["agents"]["main"]["used"] is True


def test_a_state_file_from_the_old_one_shot_hook_still_works(indexed):
    repo, provider = indexed
    d = nudge_hook._state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "s1.json").write_text(json.dumps(
        {"nudges": 1, "agents": {"main": {"nudged": True, "tries": 1, "used": False}}}))
    # the old nudge counts as one answer: two more come
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider)
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": "save"}), graph_provider=provider)
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": "load"}), graph_provider=provider) == ""


def test_only_the_first_few_searches_are_looked_up(indexed):
    repo, provider = indexed
    for i in range(nudge_hook.MAX_TRIES_PER_AGENT):  # searches the graph can't answer
        assert nudge_hook.pre_tool_use(
            _event(repo, "Grep", {"pattern": f"frobnicate{i}x"}), graph_provider=provider) == ""
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider) == ""


def test_a_slow_graph_is_abandoned_within_the_budget(indexed):
    repo, provider = indexed

    def slow(name):
        time.sleep(3)
        return provider(name)

    t0 = time.monotonic()
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=slow, budget_s=0.3) == ""
    assert time.monotonic() - t0 < 1.5


def test_a_failing_graph_fails_open(indexed):
    repo, _ = indexed

    def broken(name):
        raise ConnectionError("down")

    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=broken) == ""


@pytest.mark.parametrize(("tool", "tool_input", "expected"), [
    ("Grep", {"pattern": r"def run_query\(", "path": "api/core"}, (["run_query"], ["api/core"])),
    ("Bash", {"command": 'grep -rn "run_completion" api/ | head'}, (["run_completion"], ["api/"])),
    ("Bash", {"command": "rg -t py GraphRAG.completion"}, (["GraphRAG.completion", "completion"], [])),
    ("Bash", {"command": "cd src && find . -name text2sql.py"}, ([], ["text2sql.py"])),
    ("Bash", {"command": "git grep -n load_to_graph"}, (["load_to_graph"], [])),
    ("Bash", {"command": "ls -la; cat x.py"}, None),
    ("Glob", {"pattern": "**/text2sql.py"}, ([], ["text2sql.py"])),
    ("Glob", {"pattern": "**/*.py"}, ([], [])),
    ("Read", {"file_path": "x.py"}, None),
])
def test_search_terms(tool, tool_input, expected):
    assert nudge_hook.search_terms(tool, tool_input) == expected
