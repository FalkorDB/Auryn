"""The index `auryn install` starts for the git repository it runs in (cli.install,
lifecycle.index_command, index_in_background and BackgroundIndex.follow): which folder, on whose
word, with which command, how long it is waited for -- and that it leaves the repo registered,
which is what the SessionStart hook waits for before it speaks. Before that index, `install`
fetches the local backend's database when it is missing (cli._install_local_database): tested
here with a stand-in for the installer, so nothing is downloaded.

conftest's `background_index_requests` stands a recorder in for the detached start in every test
(the suite runs inside this repository): the index it "starts" is still running however long it
is followed. Tests of how an index ends put their own stand-in there. One runs the started command
in this process instead, against the test graph; one calls the real start, with a stand-in
interpreter."""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import auryn.cli as cli_module
from auryn.cli import cli
from auryn.core import graph_client, lifecycle, plugins, session_hook
from auryn.core.app_config import (
    AgentRegistration, Backend, RepoRegistration, load_config, register_repo, save_config,
)
from auryn.core.home import index_log_path
from auryn.core.lifecycle import BackgroundIndex
from auryn.core.lifecycle import index_in_background  # the real one: see conftest's background_index_requests

# Every option an interactive `install` would otherwise prompt for, so the one prompt left is the index's.
_ANSWERED = ("--host", "db", "--port", "6400", "--username", "u", "--password", "p", "--git-info", "off")
_MANUAL = (*_ANSWERED, "--trigger", "manual")

_MARK = "index 0a1b2c"  # the mark of a stand-in index's run in the log (conftest's has the same)
_STILL_RUNNING = "Restart your agent once the index is done, then ask a structural question."
_HAS_A_GRAPH = "Restart your agent, then ask a structural question, for example: "
_NOTHING_INDEXED = "it indexes the repo on first use"
_NO_DATABASE_YET = "Once the local database is installed, restart your agent, then ask a structural question.\n"


class _Agent:
    """A detected agent that registers without touching any real agent's config."""

    name = "fake"

    def detect(self):
        return True

    def register(self, server_command):
        return AgentRegistration(name=self.name, scope="user", server_name="auryn")

    def deregister(self, reg):
        pass


@pytest.fixture(autouse=True)
def _machine(tmp_path, monkeypatch):
    """One detected agent, no repository above the test's folder (wherever pytest keeps it), so a
    plain folder in it is outside every work tree, and no database to read a finished index's
    function count from: the closing line then leaves that number out."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [_Agent()])

    def no_database(config):
        raise ConnectionError("no database in this test")

    monkeypatch.setattr("auryn.cli.connect", no_database)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "billing.py").write_text("def charge(amount):\n    return amount\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path.resolve()


def _install(*args: str, input: str | None = None):
    # --backend remote: native Windows has no local backend for -y to pick
    return CliRunner().invoke(cli, ["install", "--backend", "remote", *args], input=input)


def _backend(host: str = "localhost", port: int = 6379) -> Backend:
    """A remote backend: by default the server `_install("-y")` picks."""
    return Backend(mode="remote", host=host, port=port)


def _registered(registration: RepoRegistration, backend: Backend | None = None) -> RepoRegistration:
    """Put a repo on record as an earlier index left it: registered, with the backend its graph is
    in saved as the machine's. By default that is the server `_install("-y")` picks, so the install
    under test changes no backend."""
    save_config(dataclasses.replace(load_config(), backend=backend or _backend()))
    register_repo(registration)
    return registration


def _shown(*args: str) -> str:
    """An `auryn` command as `install` prints it for the user to run."""
    return plugins._shell_command(["auryn", *args])


def _index_that(monkeypatch, follow) -> list[list[str]]:
    """Stand an index in for the one `install` starts: `follow(seconds, progress)` is how it goes
    while it is watched. Returns the list the started commands are recorded in."""
    started: list[list[str]] = []

    def start(args):
        started.append(args)
        return SimpleNamespace(follow=follow, mark=_MARK)

    monkeypatch.setattr(lifecycle, "index_in_background", start)
    return started


# -- which folder, on whose word ------------------------------------------------------------------

def test_yes_indexes_the_work_tree_it_runs_in(tmp_path, monkeypatch, background_index_requests):
    """With `-y`, `install` starts an index of the repo it runs in: its top folder, from any folder inside it."""
    repo = _repo(tmp_path / "shop")
    (repo / "pkg").mkdir()
    monkeypatch.chdir(repo / "pkg")

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert background_index_requests == [["ingest", "dir", str(repo)]]
    assert f"Indexing {repo} ...\n" in result.output


@pytest.mark.parametrize("args, answer, indexed", [
    (("-y",), None, True),
    (("-y", "--no-index"), None, False),
    (("-y", "--no-agents"), None, False),  # no agent session is being set up: only when asked to
    (("-y", "--no-agents", "--index"), None, True),
    (_MANUAL, "\n", True),  # the prompt's default
    (_MANUAL, "n\n", False),
    ((*_MANUAL, "--index"), None, True),
    ((*_MANUAL, "--no-index"), None, False),
])
def test_the_index_is_the_users_call(tmp_path, monkeypatch, background_index_requests, args, answer, indexed):
    """One question, default yes; `-y` answers it; `--index/--no-index` answer it up front."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli_module, "_can_ask", lambda: answer is not None)  # a terminal, where it is answered

    result = _install(*args, input=answer)

    assert result.exit_code == 0, result.output
    assert background_index_requests == ([["ingest", "dir", str(repo)]] if indexed else [])
    assert (f"Index this repo now ({repo})?" in result.output) == (answer is not None)
    if not indexed and "--no-agents" not in args:  # nothing was started: the agent still indexes it
        assert _NOTHING_INDEXED in result.output


@pytest.mark.parametrize("trigger, said, unsaid", [
    ("commit", "It builds the repo's code graph and adds Auryn's resync block to the repo's git hooks. [Y/n]",
     "watcher"),
    ("save", "It builds the repo's code graph; a background watcher then resyncs it when its files change. [Y/n]",
     "git hooks"),
    ("manual", "It builds the repo's code graph. [Y/n]", "git hooks"),
])
def test_the_question_says_what_a_yes_does_to_the_repo(tmp_path, monkeypatch, trigger, said, unsaid):
    """An index wires the resync trigger, and with `commit` that writes into the repo's git hooks:
    the question says so before the yes, for the trigger this install sets."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli_module, "_can_ask", lambda: True)

    result = _install(*_ANSWERED, "--trigger", trigger, input="n\n")

    assert result.exit_code == 0, result.output
    [question] = [line for line in result.output.splitlines() if line.startswith("Index this repo now")]
    assert question.startswith(f"Index this repo now ({repo})? {said}") and unsaid not in question


def test_with_no_terminal_to_ask_on_the_install_goes_on_without_the_index(tmp_path, monkeypatch,
                                                                         background_index_requests):
    """A script, CI or an agent's shell that passes every other answer as an option, but neither
    `-y` nor `--index`: there is nobody to ask, and the end of the input would read as an abort
    before anything is installed. The install goes on as it did before the index existed, and one
    line says how to get the index."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    result = _install(*_MANUAL, input="")  # the input is at its end, and is no terminal

    assert result.exit_code == 0, result.output
    assert [a.name for a in load_config().agents] == ["fake"]
    assert background_index_requests == []
    assert "Index this repo now" not in result.output and "Aborted" not in result.output
    assert f"{repo} was not indexed: there is no terminal to ask on. Add --index to index it" in result.output
    assert _NOTHING_INDEXED in result.output


def test_outside_a_repository_nothing_is_indexed_and_one_line_says_how_to(tmp_path, monkeypatch,
                                                                         background_index_requests):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)

    result = _install(*_MANUAL, input="")  # no question either: there is nothing to ask about

    assert result.exit_code == 0, result.output
    assert background_index_requests == []
    assert "Index this repo now" not in result.output
    assert "No repo indexed: this folder is not inside a project's git repository." in result.output
    assert "auryn ingest dir PATH" in result.output and _NOTHING_INDEXED in result.output


def test_the_home_folder_is_never_the_repo(tmp_path, monkeypatch, background_index_requests):
    """Dotfiles kept in git make the home directory a work tree, and every folder below it that
    has no repository of its own a part of it. `install` run there indexes nothing, rather than
    the whole home."""
    home = _repo(tmp_path / "home")
    (home / "notes").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # what Path.home() reads on Windows
    monkeypatch.chdir(home / "notes")

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert background_index_requests == []
    assert "auryn ingest dir PATH" in result.output


# -- with which command ---------------------------------------------------------------------------

def test_a_repo_without_a_graph_gets_the_agents_own_index(tmp_path):
    repo = _repo(tmp_path / "shop")

    assert lifecycle.index_command(repo) == ("index", str(repo), ["ingest", "dir", str(repo)])


def test_a_registered_repo_is_resynced_where_it_is_registered(tmp_path, monkeypatch):
    """A repo ingested into a graph of its own choosing keeps it: a second install runs `sync`,
    which reads the registration, where `ingest dir` would build a second graph under the default
    name and re-register the repo to it. A linked worktree reads its main checkout's graph, so
    that checkout is what gets resynced. Its graph is there already: nothing is asked, and nothing
    is waited for."""
    main = _repo(tmp_path / "shop")
    other = (tmp_path / "shop-wt").resolve()
    _git(main, "worktree", "add", "-q", "-b", "wt", str(other))
    registration = _registered(RepoRegistration(local_dir=str(main), graph_name="shared", project_name="shop-api"))

    for work_tree in (main, other):
        assert lifecycle.index_command(work_tree) == ("resync", str(main), ["sync", str(main)])

    def never_followed(seconds, progress):
        raise AssertionError("a resync is not waited for")

    started = _index_that(monkeypatch, never_followed)
    monkeypatch.chdir(other)
    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert started == [["sync", str(main)]]
    assert f"{main} is already indexed: resyncing it in the background (log: {index_log_path()})." in result.output
    assert _shown("sync", str(main)) in result.output
    assert _HAS_A_GRAPH in result.output
    assert load_config().repos == (registration,)

    # the same server with other credentials is the same database: still no change of backend
    save_config(dataclasses.replace(load_config(), backend=_backend("db", 6400)))
    result = _install(*_MANUAL, input="")  # an interactive install: no question to answer

    assert result.exit_code == 0, result.output
    assert started == [["sync", str(main)]] * 2 and "Index this repo now" not in result.output


def test_after_a_change_of_backend_a_registered_repo_is_indexed_there_and_followed(tmp_path, monkeypatch):
    """The registry is the machine's and a graph is the database's, and an install that changes the
    backend keeps the registry. A registered repo's graph is then in the database used before, and
    its resync builds it in the new one. That run is followed and summed up like a first index:
    "already indexed", and "ask your agent now" while the graph is being built, would be untrue. It
    is still `sync`, which reads the registration, so the graph and project names stay. And it
    runs the deep pass, which a plain `sync` (the freshness path) leaves out: the graph is built
    from nothing here, and is left as a first index leaves one."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    registration = _registered(RepoRegistration(local_dir=str(repo), graph_name="shared"), Backend(mode="local"))

    def follow(seconds, progress):
        assert seconds == 60
        progress(["Ingested 'shop' (0123456789ab) in 0.40s",
                  "  python: nodes +21/-0/~0, edges +30/-0/~0 (3 parsed, 0 cached)",
                  "Totals: nodes +21/-0/~0, edges +30/-0/~0", f"--- {_MARK} done"])
        return 0

    started = _index_that(monkeypatch, follow)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert started == [["sync", "--deep", "inline", str(repo)]]
    assert "already indexed" not in result.output and f"Indexing {repo} ...\n" in result.output
    assert re.search(r"^Indexed shop in \d+ s: 3 python files\.$", result.output, re.M), result.output
    assert _HAS_A_GRAPH in result.output
    assert load_config().repos == (registration,)


def test_after_a_change_of_backend_a_linked_worktree_is_summed_up_as_the_checkout_that_was_indexed(tmp_path,
                                                                                                 monkeypatch):
    """From a linked worktree the run is on its main checkout, where the graph is registered: the
    line before the wait and the line that sums it up name that one folder."""
    main = _repo(tmp_path / "shop")
    other = (tmp_path / "shop-wt").resolve()
    _git(main, "worktree", "add", "-q", "-b", "wt", str(other))
    _registered(RepoRegistration(local_dir=str(main), graph_name="shared"), Backend(mode="local"))

    def follow(seconds, progress):
        progress(["Totals: nodes +21/-0/~0, edges +30/-0/~0", f"--- {_MARK} done"])
        return 0

    started = _index_that(monkeypatch, follow)
    monkeypatch.chdir(other)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert started == [["sync", "--deep", "inline", str(main)]] and f"Indexing {main} ...\n" in result.output
    assert re.search(r"^Indexed shop in \d+ s\.$", result.output, re.M), result.output


def test_only_the_install_that_changed_the_backend_runs_the_deep_sync(tmp_path, monkeypatch):
    """The deep run is for the install that changed the backend: it builds the graph. The next
    install finds the graph in its database, and runs what a commit there runs: the plain `sync`,
    the fast pass alone, in the background."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    _registered(RepoRegistration(local_dir=str(repo)), Backend(mode="local"))
    started = _index_that(monkeypatch, lambda seconds, progress: progress(["Totals: nodes +21/-0/~0"]) or 0)

    assert _install("-y", "--index").exit_code == 0  # from the local backend to a server: a change
    result = _install("-y", "--index")  # the same server again: none

    assert result.exit_code == 0, result.output
    assert started == [["sync", "--deep", "inline", str(repo)], ["sync", str(repo)]]
    assert f"{repo} is already indexed: resyncing it in the background" in result.output


@pytest.mark.parametrize("wait", [True, False])
def test_after_a_change_of_backend_the_agent_waits_for_a_run_that_is_still_going(tmp_path, monkeypatch,
                                                                                background_index_requests, wait):
    """While that run goes on (the wait ran out, or --no-wait), the closing line says to wait for
    it and how to tell that it is done, as for a first index."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    _registered(RepoRegistration(local_dir=str(repo)), Backend(mode="local"))

    result = _install("-y", *(() if wait else ("--no-wait",)))

    assert result.exit_code == 0, result.output
    assert background_index_requests == [["sync", "--deep", "inline", str(repo)]]
    said = ("Still indexing after 60 s: it goes on in the background." if wait
            else f"Indexing {repo} in the background.")
    assert (f"{said} It is done when the log ({index_log_path()}) shows `{_MARK} done`; if it shows `{_MARK} failed`, "
            f"run it again with:  {_shown('sync', '--deep', 'inline', str(repo))}\n") in result.output
    assert _STILL_RUNNING in result.output and "already indexed" not in result.output


def test_after_a_change_of_backend_a_run_that_fails_is_a_failed_index(tmp_path, monkeypatch):
    """The repo is registered whether or not that run gets anywhere, so here the registration is no
    sign that the graph was built: the run's report is. A run that dies before its report (the new
    server can't be reached) is shown as a failed index, with the command to run again."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    _registered(RepoRegistration(local_dir=str(repo)), Backend(mode="local"))

    def fails(seconds, progress):
        progress(["Traceback (most recent call last):", "  ...", "ConnectionError: Connection refused",
                  f"--- {_MARK} failed (exit code 1)"])
        return 1

    _index_that(monkeypatch, fails)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert f"Indexing {repo} failed (exit code 1). The end of its log ({index_log_path()}):" in result.output
    assert f"Run it again with:  {_shown('sync', '--deep', 'inline', str(repo))}\n" in result.output
    assert _NOTHING_INDEXED in result.output and "Indexed shop" not in result.output


def test_after_a_change_of_backend_a_run_that_cannot_start_leaves_no_graph_to_ask_about(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    _registered(RepoRegistration(local_dir=str(repo)), Backend(mode="local"))

    def no_process(args):
        raise OSError("Resource temporarily unavailable")

    monkeypatch.setattr(lifecycle, "index_in_background", no_process)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert f"Could not start indexing {repo} (OSError: Resource temporarily unavailable)" in result.output
    assert _shown("sync", "--deep", "inline", str(repo)) in result.output
    assert _NOTHING_INDEXED in result.output and _HAS_A_GRAPH not in result.output


def test_a_backend_is_another_database_by_its_mode_or_its_server():
    local, server = Backend(mode="local"), _backend("db", 6379)

    assert cli_module._same_database(local, Backend(mode="local"))
    assert cli_module._same_database(server, dataclasses.replace(server, username="u", password="p", ssl=True))
    assert not cli_module._same_database(local, server) and not cli_module._same_database(server, local)
    assert not cli_module._same_database(server, _backend("db", 6400))
    assert not cli_module._same_database(server, _backend("other", 6379))


# -- how long it is waited for, and what is said when it ends ---------------------------------------

def test_an_index_that_ends_in_time_is_summed_up_and_the_agent_can_start(tmp_path, monkeypatch):
    """The usual run: the index ends while `install` follows it. `install` then says what was
    indexed, from the index's own report, and that the agent can be restarted now."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    shown = []
    monkeypatch.setattr(cli_module, "_show_progress", shown.append)
    hooks_line = "Resync on commit: git hooks installed (a failed resync is logged to /h/.auryn/run/resync.log)."

    def follow(seconds, progress):
        assert seconds == 60
        progress(["2026-12-22 10:00:00,000 INFO [auryn.ingest] Detected 3 python file(s) -- ingesting"])
        progress([])
        progress(["Ingested 'shop' (0123456789ab) in 0.40s",
                  "  python: nodes +21/-0/~0, edges +30/-0/~0 (3 parsed, 0 cached)  [deep: async]",
                  "  docker: nodes +2/-0/~0, edges +1/-0/~0 (1 parsed, 0 cached)",
                  "Totals: nodes +23/-0/~0, edges +31/-0/~0"])
        register_repo(RepoRegistration(local_dir=str(repo)))  # an index's last step
        progress([hooks_line, f"--- {_MARK} done"])
        return 0

    started = _index_that(monkeypatch, follow)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert started == [["ingest", "dir", str(repo)]]
    assert re.search(r"^Indexed shop in \d+ s: 3 python files, 1 docker file\.$", result.output, re.M), result.output
    assert _HAS_A_GRAPH + '"Which functions in this repo are called from the most places?"\n' in result.output
    assert "Another repo: run `auryn ingest dir .` in it" in result.output
    # `-y` asked no question, so this is where the user learns that the repo's git hooks were written to
    assert hooks_line + "\n" in result.output and "--- index" not in result.output
    # the live line: the time so far and the log's latest message, without the logger's prefix; cleared at the end
    assert re.fullmatch(r"  \d+ s  Detected 3 python file\(s\) -- ingesting", shown[0]) and shown[1] == shown[0]
    assert shown[2].endswith("Totals: nodes +23/-0/~0, edges +31/-0/~0") and shown[-1] is None


def test_an_index_still_running_when_the_wait_ends_is_left_to_finish(tmp_path, monkeypatch,
                                                                    background_index_requests):
    """A big repo: `install` stops following after a minute and returns, the index runs on. A
    session opened before the index registers the repo gets no word from the hooks, so the closing
    line says to wait for the index, and how to tell that it is done."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert background_index_requests == [["ingest", "dir", str(repo)]]
    assert ("Still indexing after 60 s: it goes on in the background. "
            f"It is done when the log ({index_log_path()}) shows `{_MARK} done`; if it shows `{_MARK} failed`, "
            f"run it again with:  {_shown('ingest', 'dir', str(repo))}\n") in result.output
    assert _STILL_RUNNING + " A session opened earlier may never be reminded to use the graph.\n" in result.output
    assert "Indexed shop" not in result.output


def test_ctrl_c_stops_the_wait_not_the_index_or_the_install(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def interrupted(seconds, progress):
        raise KeyboardInterrupt

    _index_that(monkeypatch, interrupted)

    result = _install("-y")

    assert result.exit_code == 0, result.output  # the install was done before the wait began
    assert f"Stopped waiting: the index goes on in the background. It is done when the log ({index_log_path()}) " \
           f"shows `{_MARK} done`" in result.output
    assert _STILL_RUNNING in result.output and "Aborted" not in result.output


def test_ctrl_c_once_the_index_has_ended_does_not_fail_the_install_either(tmp_path, monkeypatch):
    """Ctrl-C can also land after the wait, while `install` reads what was indexed. The install
    is as done then as during the wait: no abort, and the log's sign of the end is still named."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def interrupted(cwd):
        raise KeyboardInterrupt

    def ends(seconds, progress):
        monkeypatch.setattr(session_hook, "registered_graph", interrupted)  # the summary's first read
        return 0

    _index_that(monkeypatch, ends)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert f"Stopped before the summary: the index has ended. It is done when the log ({index_log_path()}) " \
           f"shows `{_MARK} done`" in result.output
    assert _STILL_RUNNING in result.output and "Aborted" not in result.output


def test_no_wait_starts_the_index_and_returns(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def never_followed(seconds, progress):
        raise AssertionError("--no-wait follows nothing")

    started = _index_that(monkeypatch, never_followed)

    result = _install("-y", "--no-wait")

    assert result.exit_code == 0, result.output
    assert started == [["ingest", "dir", str(repo)]]
    assert (f"Indexing {repo} in the background. It is done when the log ({index_log_path()}) shows `{_MARK} done`; "
            f"if it shows `{_MARK} failed`, run it again with:  {_shown('ingest', 'dir', str(repo))}\n"
            ) in result.output
    assert _STILL_RUNNING in result.output


@pytest.mark.parametrize("registered_anyway", [False, True])
def test_a_failed_index_does_not_fail_the_install(tmp_path, monkeypatch, registered_anyway):
    """The agents are registered by the time the index runs, so an index that fails leaves the
    install done: exit code 0, the agent on record, the end of the index's log and the command to
    run again. An index that registered the repo before it failed (one language of several, or its
    deep pass) left a graph a session will find: that is said, with the failure."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def fails(seconds, progress):
        progress(["Traceback (most recent call last):", "  ...", "ConnectionError: Connection refused",
                  f"--- {_MARK} failed (exit code 1)"])
        if registered_anyway:
            register_repo(RepoRegistration(local_dir=str(repo)))
        return 1

    _index_that(monkeypatch, fails)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert [a.name for a in load_config().agents] == ["fake"]
    assert f"Run it again with:  {_shown('ingest', 'dir', str(repo))}" in result.output
    if registered_anyway:
        assert "Indexed shop in " in result.output and _HAS_A_GRAPH in result.output
        assert f"Part of the index failed (exit code 1): see {index_log_path()}." in result.output
    else:
        assert f"Indexing {repo} failed (exit code 1). The end of its log ({index_log_path()}):" in result.output
        assert "  Traceback (most recent call last):\n    ...\n  ConnectionError: Connection refused\n" in result.output
        assert _NOTHING_INDEXED in result.output and "Indexed shop" not in result.output
    assert "--- index" not in result.output  # the run's mark is for a reader of the log


@pytest.mark.parametrize("registered", [False, True])
def test_an_index_that_cannot_start_does_not_fail_the_install(tmp_path, monkeypatch, registered):
    """A start that fails leaves the install done too: exit code 0, the agent on record, and the
    command to run by hand -- the one that would have been started. A registered repo has its graph
    whether or not the resync started, so the closing line there is the one for a repo with a graph."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    if registered:
        _registered(RepoRegistration(local_dir=str(repo), graph_name="shared"))

    def no_process(args):
        raise OSError("Resource temporarily unavailable")

    monkeypatch.setattr(lifecycle, "index_in_background", no_process)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert [a.name for a in load_config().agents] == ["fake"]
    doing = "resyncing" if registered else "indexing"
    assert f"Could not start {doing} {repo} (OSError: Resource temporarily unavailable)" in result.output
    assert (_shown("sync", str(repo)) if registered else _shown("ingest", "dir", str(repo))) in result.output
    assert (_HAS_A_GRAPH in result.output) == registered
    assert (_NOTHING_INDEXED in result.output) == (not registered)  # nothing was started, and there is no graph


def test_the_live_line_is_drawn_on_a_terminal_only(monkeypatch):
    """The wait's live line rewrites one terminal line, cut to the terminal's width, and is wiped
    when the wait ends. Output that is not a terminal (a pipe, an agent's shell, CI) gets none of it."""
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((20, 24)))
    terminal = Terminal()
    monkeypatch.setattr(sys, "stdout", terminal)
    cli_module._show_progress("  3 s  Detected 60 python file(s) -- ingesting")
    cli_module._show_progress(None)
    # 19 columns of a 20-column terminal, so the cursor never wraps to the next line
    assert terminal.getvalue() == "\r" + "  3 s  Detected 60 " + "\r" + " " * 19 + "\r"

    piped = io.StringIO()
    monkeypatch.setattr(sys, "stdout", piped)
    cli_module._show_progress("  3 s  Detected 60 python file(s) -- ingesting")
    cli_module._show_progress(None)
    assert piped.getvalue() == ""


# -- the local database: fetched by install, in front of the user ------------------------------------

# A module that is not installed, and the package that would provide it.
_NO_DATABASE = ("auryn_no_such_database.client", "no-such-database>=1.0")


@pytest.fixture
def local_database(monkeypatch):
    """A machine where the local backend can run and its database is not installed yet, with a
    stand-in for the installer: this fixture is the list of what it was asked to install. The
    stand-in makes the module importable, as an install does; nothing is downloaded."""
    module, package = _NO_DATABASE
    monkeypatch.setattr("auryn.core.platform_support.unsupported_platform", lambda: None)
    monkeypatch.setattr(graph_client, "EMBEDDED_MODULE", module)
    monkeypatch.setattr(graph_client, "EMBEDDED_PACKAGE", package)
    monkeypatch.delenv("AURYN_AUTO_INSTALL", raising=False)  # conftest turns it off for the whole suite
    _installers(monkeypatch, uv=True, pip=False)  # as after `uv tool install`, in a shell that has uv
    asked: list[tuple[str, str]] = []

    def install(spec, label="plugin"):
        asked.append((spec, label))
        monkeypatch.setitem(sys.modules, module, types.ModuleType(module))
        return True

    monkeypatch.setattr(plugins, "install_plugin", install)
    return asked


def _installers(monkeypatch, *, uv: bool, pip: bool) -> None:
    """What the machine has to install a package with: uv on PATH, pip in this interpreter."""
    which, find_spec = shutil.which, importlib.util.find_spec
    monkeypatch.setattr(shutil, "which", lambda name, *args, **options: (
        ("/opt/uv/bin/uv" if uv else None) if name == "uv" else which(name, *args, **options)))
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *args, **options: (
        (object() if pip else None) if name == "pip" else find_spec(name, *args, **options)))


def _local_install(*args: str):
    return CliRunner().invoke(cli, ["install", "--backend", "local", *args])


def _by_hand() -> str:
    """The command `install` names for installing the database by hand: the installer's own."""
    return "Install it yourself:  " + plugins._shell_command(plugins._install_command(_NO_DATABASE[1]))


def test_install_fetches_the_local_database_before_it_indexes(tmp_path, monkeypatch, local_database,
                                                             background_index_requests):
    """The local backend's database is a package of its own, fetched on first use: by the detached
    local server, which the index (or an agent's first question) starts, where a download shows
    nowhere. `install` fetches it itself, says so, and only then starts the index. Every answer is
    saved and the agent registered by then, so a download that is stopped loses neither."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    install, at_the_fetch = plugins.install_plugin, []

    def fetch(spec, label="plugin"):
        config = load_config()
        at_the_fetch.append((config.backend.mode, [a.name for a in config.agents], list(background_index_requests)))
        return install(spec, label)

    monkeypatch.setattr(plugins, "install_plugin", fetch)

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert at_the_fetch == [("local", ["fake"], [])]  # the backend saved, the agent registered, no index yet
    assert background_index_requests == [["ingest", "dir", str(repo)]]
    said = result.output
    assert (said.index("Installing the local database (falkordb-lite): a one-time download ...\n")
            < said.index("Installed the local database.\n") < said.index(f"Indexing {repo} ...\n")), said


@pytest.mark.parametrize("args, in_a_repo", [
    (("-y", "--no-index"), True),
    (("-y", "--no-agents"), True),  # CI, a scratch home: the backend is set up all the same
    (("-y",), False),
])
def test_the_local_database_is_fetched_whether_or_not_a_repo_is_indexed(tmp_path, monkeypatch, local_database,
                                                                        background_index_requests, args, in_a_repo):
    """Choosing the local backend is what fetches its database, not the index: an agent's first
    question needs it as much."""
    folder = _repo(tmp_path / "shop") if in_a_repo else tmp_path / "plain"
    folder.mkdir(exist_ok=True)
    monkeypatch.chdir(folder)

    result = _local_install(*args)

    assert result.exit_code == 0, result.output
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert "Installed the local database.\n" in result.output
    assert background_index_requests == []


@pytest.mark.parametrize("backend, module", [
    ("local", "json"),  # installed: a module that is always there stands in for it
    ("remote", _NO_DATABASE[0]),  # missing, and not needed
])
def test_nothing_is_fetched_for_a_database_that_is_there_or_for_a_remote_backend(tmp_path, monkeypatch,
                                                                              local_database,
                                                                              background_index_requests,
                                                                              backend, module):
    """The fetch is for a local backend whose database is missing. One that is installed is left
    as it is, and a remote backend needs none: `install` says nothing about it and goes on to
    the index."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(graph_client, "EMBEDDED_MODULE", module)

    result = CliRunner().invoke(cli, ["install", "--backend", backend, "-y", "--index"])

    assert result.exit_code == 0, result.output
    assert local_database == [] and "the local database" not in result.output
    assert background_index_requests == [["ingest", "dir", str(repo)]]


@pytest.mark.parametrize("failure, said", [
    ("turned off", "The local database (falkordb-lite) is not installed, and AURYN_AUTO_INSTALL=0 keeps Auryn from "
                   "installing it. "),
    ("the installer fails", "Could not install the local database (falkordb-lite). "),
    ("the installer cannot run", "Could not run the installer for the local database (falkordb-lite): no uv. "),
    ("stopped", "Stopped: the local database (falkordb-lite) is not installed. "),
])
def test_a_local_database_that_cannot_be_fetched_does_not_fail_the_install(tmp_path, monkeypatch, local_database,
                                                                           background_index_requests, failure, said):
    """Offline, no installer, auto-install turned off, or Ctrl-C during the download: the install
    is done all the same (exit code 0, the agent on record), and it says what is missing and the
    command that installs it into this environment. The index needs the database, so none is
    started: one line says so, with the command to run once the database is there."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def fails(spec, label="plugin"):
        if failure == "turned off":
            pytest.fail("nothing is installed when auto-install is turned off")
        if failure == "the installer cannot run":
            raise FileNotFoundError("no uv")
        if failure == "stopped":
            raise KeyboardInterrupt
        return False

    monkeypatch.setattr(plugins, "install_plugin", fails)
    if failure == "turned off":
        monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert load_config().backend.mode == "local" and [a.name for a in load_config().agents] == ["fake"]
    assert said + _by_hand() + "\n" in result.output and "Aborted" not in result.output
    assert "Installed the local database" not in result.output
    assert background_index_requests == []
    assert (f"{repo} was not indexed: the local database is not installed. Once it is, run:  "
            f"{_shown('ingest', 'dir', str(repo))}\n") in result.output
    # no question is answered before the database is there: the closing line does not send the user to ask one
    assert _NO_DATABASE_YET in result.output and "Restart your agent" not in result.output


def test_with_no_uv_on_path_the_command_named_is_one_that_can_run(tmp_path, monkeypatch, local_database,
                                                                 background_index_requests):
    """An environment made by `uv tool install` has no pip, so with no uv on PATH the installer has
    nothing to run: its fallback is pip's command, which cannot work there. `install` says so in
    one line, starts no installer, and names uv's command, the one that installs into this
    environment. Where pip is there, the installer runs with it as before."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    uvs = _by_hand()  # the command as the installer builds it with uv on PATH

    _installers(monkeypatch, uv=False, pip=False)
    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert local_database == [] and "Installing the local database" not in result.output
    assert ("The local database (falkordb-lite) is not installed, and Auryn has nothing to install it with: uv was "
            f"not found on PATH, and this Python has no pip. {uvs}\n") in result.output
    assert uvs.startswith("Install it yourself:  uv pip install --python ")
    assert background_index_requests == []
    assert f"{repo} was not indexed: the local database is not installed." in result.output

    _installers(monkeypatch, uv=False, pip=True)
    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert local_database == [(_NO_DATABASE[1], "dependency")] and "Installed the local database.\n" in result.output
    assert background_index_requests == [["ingest", "dir", str(repo)]]


def test_a_registered_repo_whose_database_is_missing_is_not_called_unindexed(tmp_path, monkeypatch, local_database,
                                                                            background_index_requests):
    """A registered repo's graph is in the local database's file. With the package gone and not
    fetched the repo is indexed all the same: what cannot run is its resync, and the line says
    that. After a change of backend to local there is no graph of it there: that run is an index."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(plugins, "install_plugin", lambda spec, label="plugin": False)
    _registered(RepoRegistration(local_dir=str(repo), graph_name="shared"), Backend(mode="local"))

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert (f"{repo} was not resynced: the local database is not installed. Once it is, run:  "
            f"{_shown('sync', str(repo))}\n") in result.output
    assert background_index_requests == [] and _NO_DATABASE_YET in result.output

    save_config(dataclasses.replace(load_config(), backend=_backend()))  # the graph is on a server: local is a change
    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert (f"{repo} was not indexed: the local database is not installed. Once it is, run:  "
            f"{_shown('sync', '--deep', 'inline', str(repo))}\n") in result.output
    assert background_index_requests == []


@pytest.mark.parametrize("fetched", [True, False])
def test_git_information_is_purged_once_the_local_database_is_there(tmp_path, monkeypatch, local_database,
                                                                    background_index_requests, fetched):
    """Turning Git information off removes what was collected, which opens the database: the first
    thing in an install to do so. It comes after the fetch, then. Where the database could not be
    fetched the setting is saved and nothing is purged, and the install is done all the same."""
    monkeypatch.chdir(_repo(tmp_path / "shop"))
    save_config(dataclasses.replace(load_config(), git_info_enabled=True))
    if not fetched:
        monkeypatch.setattr(plugins, "install_plugin", lambda spec, label="plugin": False)
    purged = []
    monkeypatch.setattr(cli_module, "_purge_git_info_backend", lambda: purged.append(list(local_database)) or 0)

    result = _local_install("-y", "--git-info", "off", "--no-index")

    assert result.exit_code == 0, result.output
    assert not load_config().git_info_enabled
    assert purged == ([[(_NO_DATABASE[1], "dependency")]] if fetched else [])  # asked for by the time of the purge


def test_git_information_is_purged_on_a_server_with_nothing_to_fetch(tmp_path, monkeypatch, local_database):
    """A server is opened as it is: the purge runs, and nothing is fetched for it."""
    monkeypatch.chdir(_repo(tmp_path / "shop"))
    save_config(dataclasses.replace(load_config(), git_info_enabled=True))
    purged = []
    monkeypatch.setattr(cli_module, "_purge_git_info_backend", lambda: purged.append("purged") or 0)

    result = _install("-y", "--git-info", "off", "--no-index")

    assert result.exit_code == 0, result.output
    assert not load_config().git_info_enabled
    assert purged == ["purged"] and local_database == []


@pytest.mark.parametrize("args, typed", [
    (("-y", "--no-index"), None),  # -y picks the local backend where it can run
    (("--trigger", "manual", "--git-info", "off", "--no-index"), "1\n"),  # the Local answer to the question
])
def test_the_local_backend_fetches_its_database_however_it_was_chosen(tmp_path, monkeypatch, local_database,
                                                                      args, typed):
    """--backend local, -y where the local backend can run, and the Local answer are one choice."""
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["install", *args], input=typed)

    assert result.exit_code == 0, result.output
    assert load_config().backend.mode == "local" and local_database == [(_NO_DATABASE[1], "dependency")]


def test_the_local_server_opens_the_database_install_fetches(monkeypatch):
    """`install` fetches what the local server opens on first use (graph_client.open_embedded):
    one module and one package with one minimum version, named once."""
    asked = []

    class Client:
        start_timeout = 0

    def importable(module, package):
        asked.append((module, package))
        return SimpleNamespace(Redis=Client, FalkorDB=lambda path, **options: path)

    monkeypatch.setattr(plugins, "ensure_importable", importable)

    assert graph_client.open_embedded("store.db") == "store.db"
    assert asked == [(graph_client.EMBEDDED_MODULE, graph_client.EMBEDDED_PACKAGE)]
    assert graph_client.EMBEDDED_PACKAGE.startswith("falkordblite>=")


# -- the index itself: followed, started, and what it leaves behind ----------------------------------

class _Process:
    """A process that writes to `log` as it is polled: one entry of `steps` per poll, each the
    text it appends and the exit code it then has (None while it runs)."""

    def __init__(self, log: Path, steps):
        self.log, self.steps = log, iter(steps)

    def poll(self):
        text, code = next(self.steps)
        with open(self.log, "a") as log:
            log.write(text)
        return code


def test_following_an_index_hands_over_its_lines_until_it_ends(tmp_path):
    """Following an index reads what it wrote after its own start in the log: whole lines only while
    it runs (the half-written one comes with the rest of it), then everything once it has ended."""
    log = tmp_path / "index.log"
    log.write_text("--- an earlier run\nTotals: of the earlier run\n--- this run\n")
    index = BackgroundIndex(_Process(log, [("Detected 3 py", None), ("thon file(s)\nFinished\n", None),
                                           ("", None), ("Totals: nodes +5\nno line end", 3)]),
                            log, log_start=log.stat().st_size)
    seen = []

    assert index.follow(30, seen.append) == 3
    assert seen == [[], ["Detected 3 python file(s)", "Finished"], [], ["Totals: nodes +5", "no line end"]]


def test_following_an_index_gives_up_when_the_time_is_up(tmp_path):
    log = tmp_path / "index.log"
    log.write_text("")
    index = BackgroundIndex(SimpleNamespace(poll=lambda: None), log, log_start=0)
    began = time.monotonic()

    assert index.follow(0.3) is None
    assert 0.3 <= time.monotonic() - began < 5
    assert index.follow(0) is None  # no time to give: one look, no wait


@pytest.mark.skipif(os.name == "nt", reason="the stand-in interpreter is a shell script; sessions are POSIX")
def test_the_index_starts_in_a_session_of_its_own_with_its_output_in_the_index_log(tmp_path, monkeypatch):
    """The real start: this interpreter with `-P -m auryn` and the command, in a session of its
    own so it outlives `install` (and a Ctrl-C at the terminal), and whatever it prints in the index
    log, between a line naming the command and a line saying how it ended. Both lines carry a mark
    that is this run's own. The log is shared by every run, so `done` under another run's mark says
    nothing about this one, and a run that failed is told from one still running by its own line.

    The interpreter is a stand-in: the real one for the process that runs the command and marks
    its end, and for the command a script that prints its session, its pid and its arguments, then
    exits with the code in INDEX_EXIT. Two runs, one after the other in the same log."""
    args = ["ingest", "dir", str(tmp_path / "shop")]
    report = ("import json, os, sys; print(json.dumps([os.getsid(0), os.getpid(), sys.argv[1:]]), flush=True); "
              "sys.exit(int(os.environ['INDEX_EXIT']))")
    stand_in = tmp_path / "python"
    stand_in.write_text("#!/bin/sh\n"
                        f'if [ "$2" = -c ]; then exec {shlex.quote(sys.executable)} "$@"; fi\n'
                        f'exec {shlex.quote(sys.executable)} -c {shlex.quote(report)} "$@"\n')
    stand_in.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(stand_in))
    runs = []
    for code in (0, 3):
        monkeypatch.setenv("INDEX_EXIT", str(code))
        seen = []
        started = index_in_background(args)
        assert started.follow(60, seen.extend) == code
        runs.append((started, seen))

    (first, seen_first), (second, seen_second) = runs
    assert first.mark.startswith("index ") and first.mark != second.mark
    header, printed, ended, header2, printed2, ended2 = index_log_path().read_text().splitlines()
    assert header.startswith("--- ") and header.endswith(f" {first.mark}: auryn " + shlex.join(args))
    assert ended == f"--- {first.mark} done"
    assert seen_first == [printed, ended]  # its own output: the header is before where it starts in the log
    assert header2.endswith(f" {second.mark}: auryn " + shlex.join(args))
    assert ended2 == f"--- {second.mark} failed (exit code 3)" and seen_second == [printed2, ended2]
    session, pid, argv = json.loads(printed)
    assert argv == ["-P", "-m", "auryn", *args]
    # the session is led by the process that runs the command and marks its end: the one that is followed
    assert session == first.process.pid != os.getsid(0) and pid != session


def test_install_leaves_the_repo_indexed_and_registered_so_the_session_hook_speaks(tmp_path, monkeypatch, graph):
    """The point of it: before `install`, the SessionStart hook has nothing to say in a repo (no
    graph is registered for it); after it, the hook names the graph -- in the first session, where
    an agent used to index the repo only after its first question. The command `install` starts is
    run here in this process, against the test graph, with its output in the index log.

    The index is the agent's own: the folder's default graph, the folder's name as the project,
    the install-wide trigger wired. `install` sums it up from that output and from the graph. A
    second install resyncs it and changes nothing. The one function calls into code outside the
    repo, so that the count in the summary has a node to leave out."""
    from auryn.core import hooks
    from auryn.core.deepen import daemon as deepen_daemon
    from auryn.core.graph_client import FalkorDBConfig, GraphWriter
    from auryn.core.project import default_graph_name

    repo = _repo(tmp_path / "shop")
    # A call into code that is not the repo's: the graph keeps a placeholder Function for `dumps`.
    (repo / "billing.py").write_text("import json\n\n\ndef charge(amount):\n    return json.dumps(amount)\n")
    _git(repo, "commit", "-q", "-a", "-m", "an outside call")
    monkeypatch.chdir(repo)
    session = json.dumps({"session_id": "s", "cwd": str(repo), "source": "startup"})
    runs = []

    def run_here(args):
        ran = CliRunner().invoke(cli, args)
        runs.append((args, ran))
        log = index_log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as out:
            out.write(f"--- auryn {shlex.join(args)}\n".encode())
            start = out.tell()
            out.write(ran.output.encode())
        return BackgroundIndex(SimpleNamespace(poll=lambda: ran.exit_code), log, start)

    monkeypatch.setattr(lifecycle, "index_in_background", run_here)
    monkeypatch.setattr("auryn.cli._ingest_writer", lambda ctx, graph_name: GraphWriter(graph))  # `ingest dir`
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: FalkorDBConfig())  # `sync`, the count
    monkeypatch.setattr("auryn.cli.connect", lambda config: graph)
    monkeypatch.setattr("auryn.cli._migrate_schema_if_stale", lambda *a, **k: None)
    monkeypatch.setattr(deepen_daemon, "daemon_supported", lambda: False)  # deepen here, start no daemon

    assert session_hook.session_start(session) == ""

    result = _install("-y")

    assert result.exit_code == 0, result.output
    said = session_hook.session_start(session)
    assert said.startswith("[auryn] shop has an Auryn code graph."), [ran.output for _, ran in runs]
    [(args, indexed)] = runs
    assert args == ["ingest", "dir", str(repo)] and indexed.exit_code == 0, indexed.output
    assert graph.ro_query("MATCH (f:Function {name: 'charge'}) RETURN count(f)").result_set == [[1]]
    registration = RepoRegistration(local_dir=str(repo), graph_name=default_graph_name(repo), filters=(),
                                    include_deps=False)
    assert load_config().repos == (registration,)
    assert hooks.is_installed(repo)  # the `commit` trigger, as after an agent's `index_repository`
    # the functions counted are the repo's own: the placeholder for the outside one is a Function node too
    assert graph.ro_query("MATCH (f:Function) WHERE f.resolved = false RETURN f.name").result_set == [["dumps"]]
    assert re.search(r"^Indexed shop in \d+ s: 1 python file, 1 function\.$", result.output, re.M), result.output
    assert "\nResync on commit: git hooks installed (" in result.output  # the index's own line, passed on
    assert _HAS_A_GRAPH in result.output

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert f"{repo} is already indexed: resyncing it" in result.output
    args, resynced = runs[1]
    assert args == ["sync", str(repo)] and resynced.exit_code == 0, resynced.output
    assert "Totals: nodes +0/-0/~0, edges +0/-0/~0" in resynced.output
    assert load_config().repos == (registration,)
    assert session_hook.session_start(session) == said
