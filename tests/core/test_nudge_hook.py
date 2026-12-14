"""The Claude Code PreToolUse nudge (core/nudge_hook.py): on an agent's first search that names a
symbol or file in the repo's graph, one `additionalContext` pointer to `related` -- once per agent, at
most twice per session, never blocking, silent without a graph, and robust to any payload."""

from __future__ import annotations

import io
import json
import os
import runpy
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
               (a:Function {id:'a', name:'save', qualified_name:'pkg.svc.save', line_start:20}),
               (b:Function {id:'b', name:'load', qualified_name:'pkg.svc.load', line_start:40}),
               (p:Parameter {id:'p', name:'label'})
        CREATE (m)-[:HAS_FUNCTION]->(t), (m2)-[:HAS_FUNCTION]->(a), (m2)-[:HAS_FUNCTION]->(b),
               (a)-[:CALLS]->(t), (b)-[:CALLS]->(t)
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


_HEAVY = {"auryn.cli", "click", "redis", "falkordb"}


def _hook_imports(stdin: str, home: Path) -> tuple[subprocess.CompletedProcess, set[str]]:
    """Run the hook command `auryn install` registers, under `-X importtime`: the finished process
    and the modules it imported."""
    from auryn.core.install import default_server_command
    from auryn.core.session_hook import hook_command

    cmd = hook_command(default_server_command(), nudge_hook.HOOK_ARGS)
    proc = subprocess.run([cmd[0], "-X", "importtime", *cmd[1:]], input=stdin, capture_output=True,
                          text=True, env=_hook_env(home), timeout=30)
    return proc, {line.rsplit("|", 1)[-1].strip() for line in proc.stderr.splitlines()
                  if line.startswith("import time:")}


def test_a_call_with_nothing_to_say_loads_neither_the_cli_nor_the_graph_client(tmp_path):
    """Claude Code runs the hook before every Grep, Glob, Bash and auryn tool call, and most calls
    never reach the graph lookup. Deciding that must not import the CLI or the FalkorDB client: they
    cost several times the hook's own work. Regression: `python -m auryn hook pre-tool-use` loaded
    the whole CLI."""
    repo = tmp_path / "plain"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    states = nudge_hook._state_dir()
    states.mkdir(parents=True)
    (states / "spent.json").write_text(json.dumps({"nudges": nudge_hook.MAX_NUDGES_PER_SESSION, "agents": {}}))
    grep = {"command": "grep -rn sanitize_label ."}
    for event in (
        _event(repo, "Bash", {"command": "ls -la"}),                     # not a search
        _event(repo, "Bash", grep, session="nograph"),                   # no graph: found out once,
        _event(repo, "Bash", grep, session="nograph"),                   # then read from the state
        _event(repo, "Grep", {"pattern": "sanitize_label"}, session="spent"),  # hint budget spent
        _event(repo, "mcp__auryn__ask", {"question": "who calls save"}, session="used"),
    ):
        proc, mods = _hook_imports(json.dumps(event), tmp_path / "auryn-home")
        assert proc.returncode == 0 and proc.stdout == ""
        assert not mods & _HEAVY, (event["session_id"], event["tool_name"], sorted(mods & _HEAVY))
    if os.name == "nt":
        pytest.skip("the per-session state needs fcntl, so on Windows the hook fails open before "
                    "writing it; the imports were checked above")

    def state(session: str) -> dict:
        return json.loads((states / f"{session}.json").read_text())

    assert not (states / "s1.json").exists()
    assert state("nograph")["graph"] == ""
    assert state("spent")["agents"] == {"main": {"nudged": False, "tries": 0, "used": False}}
    assert state("used")["agents"]["main"]["used"] is True


def test_a_search_the_graph_may_answer_still_reaches_the_lookup(tmp_path, indexed):
    # the other side: in an indexed repo the search goes on to the lookup, which loads the graph
    # client first (no server is running here, so the lookup ends silent)
    repo, _ = indexed
    proc, mods = _hook_imports(json.dumps(_event(repo, "Grep", {"pattern": "sanitize_label"})),
                               tmp_path / "auryn-home")
    assert proc.returncode == 0 and proc.stdout == ""
    assert "auryn.core.graph_client" in mods and "auryn.cli" not in mods
    assert json.loads((nudge_hook._state_dir() / "s1.json").read_text())["agents"]["main"]["tries"] == 1


def test_the_lookup_budget_is_not_spent_loading_the_graph_client(tmp_path, indexed):
    # without the CLI, nothing loads redis before the lookup; it must be loaded before the
    # deadline's thread starts, or on a slow machine the import alone could use up the budget
    repo, _ = indexed
    script = ("import json, sys, threading, types\n"
              "from auryn.core import nudge_hook\n"
              "started = []\n"
              "class Clock(threading.Thread):\n"
              "    def start(self):\n"
              "        started.append('redis' in sys.modules)\n"
              "        super().start()\n"
              "nudge_hook.threading = types.SimpleNamespace(Thread=Clock)\n"
              "nudge_hook.pre_tool_use(json.loads(sys.stdin.read()), graph_provider=lambda name: None)\n"
              "print(json.dumps(started))\n")
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30,
                          input=json.dumps(_event(repo, "Grep", {"pattern": "sanitize_label"})),
                          env=_hook_env(tmp_path / "auryn-home"))
    assert json.loads(proc.stdout) == [True]  # one lookup, started with redis already loaded


def test_the_hook_command_prints_the_hint(indexed, monkeypatch, capsys):
    # `python -m auryn hook pre-tool-use` prints what the hook returns, as the CLI did; the tests
    # above only see calls that print nothing
    repo, provider = indexed
    monkeypatch.setattr(nudge_hook, "_live_graph", provider)
    monkeypatch.setattr(sys, "argv", ["auryn", "hook", "pre-tool-use"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_event(repo, "Grep", {"pattern": "sanitize_label"}))))
    with pytest.raises(SystemExit) as done:
        runpy.run_module("auryn", run_name="__main__")
    assert done.value.code == 0
    assert _context(capsys.readouterr().out).startswith("[auryn] `sanitize_label` is at pkg/util.py:7")


# -- the nudge ---------------------------------------------------------------------------------


def test_first_search_naming_a_graph_symbol_gets_one_nudge(indexed):
    repo, provider = indexed
    text = _context(nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": r"def sanitize_label\("}), graph_provider=provider))
    assert text.startswith("[auryn] `sanitize_label` is at pkg/util.py:7 (2 callers, 0 callees)")
    assert 'mcp__auryn__related("sanitize_label"' in text
    assert "ToolSearch select:mcp__auryn__locate,mcp__auryn__related,mcp__auryn__get_entities" in text
    assert len(text) <= 550

    # once per session for the main agent, however many more searches follow
    for tin in ({"pattern": "sanitize_label"}, {"pattern": "save"}):
        assert nudge_hook.pre_tool_use(_event(repo, "Grep", tin), graph_provider=provider) == ""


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


def test_each_subagent_gets_its_own_nudge_up_to_two_per_session(indexed):
    repo, provider = indexed
    grep = {"pattern": "sanitize_label"}
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", grep), graph_provider=provider)
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", grep, agent="sub-1"), graph_provider=provider)
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", grep, agent="sub-1"), graph_provider=provider) == ""
    # the session cap (2) applies across agents
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", grep, agent="sub-2"), graph_provider=provider) == ""
    # a different session starts over
    assert nudge_hook.pre_tool_use(_event(repo, "Grep", grep, session="s2"), graph_provider=provider)


def test_an_agent_that_already_used_auryn_is_not_nudged(indexed):
    repo, provider = indexed
    assert nudge_hook.pre_tool_use(
        _event(repo, "mcp__auryn__related", {"node_id": "save"}), graph_provider=provider) == ""
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}), graph_provider=provider) == ""
    # ...but a subagent that hasn't is
    assert nudge_hook.pre_tool_use(
        _event(repo, "Grep", {"pattern": "sanitize_label"}, agent="sub"), graph_provider=provider)


def test_only_the_first_few_searches_are_looked_up(indexed):
    repo, provider = indexed
    for word in ("frobnicate", "quuxify", "zorblat"):  # searches the graph can't answer
        assert nudge_hook.pre_tool_use(_event(repo, "Grep", {"pattern": word}), graph_provider=provider) == ""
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


def test_a_folder_of_repos_sharing_the_graph_is_nudged_with_repo_relative_paths(tmp_path, graph):
    # The agent starts in a plain folder above several repos ingested into one graph (a multi-repo
    # workspace). The graph is found from the folder, and an absolute path inside one repo is matched
    # against the graph's repo-relative paths, not against the folder.
    ws = tmp_path / "ws"
    for name in ("r0", "r1"):
        repo = ws / "repos" / "eco" / name
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        register_repo(RepoRegistration(local_dir=str(repo.resolve()), graph_name=graph.name))
    _seed(graph)
    provider = lambda name: graph if name == graph.name else None  # noqa: E731

    out = nudge_hook.pre_tool_use(_event(ws, "Grep", {"pattern": "sanitize_label"}, session="w1"),
                                  graph_provider=provider)
    assert "`sanitize_label` is at pkg/util.py:7" in _context(out)
    target = (ws / "repos" / "eco" / "r0" / "pkg" / "util.py").resolve()
    out = nudge_hook.pre_tool_use(_event(ws, "Glob", {"pattern": str(target)}, session="w2"),
                                  graph_provider=provider)
    assert _context(out).startswith("[auryn] pkg/util.py is in the code graph.")
    # a path relative to the folder, not to any repo, is made repo-relative the same way
    out = nudge_hook.pre_tool_use(_event(ws, "Glob", {"pattern": "repos/eco/r0/pkg/util.py"}, session="w3"),
                                  graph_provider=provider)
    assert _context(out).startswith("[auryn] pkg/util.py is in the code graph.")
