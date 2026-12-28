"""The index `auryn install` starts for the git repository it runs in (cli.install,
lifecycle.index_command, index_in_background and BackgroundIndex.follow): which folder, on whose
word, with which command, how long it is waited for -- and that it leaves the repo registered,
which is what the SessionStart hook waits for before it speaks. Before that index, `install`
fetches the local backend's database when it is missing (cli._install_local_database), or has uv
add it to the tool Auryn runs from: tested here with a stand-in for the installer and one for
uv, so nothing is downloaded.

conftest's `background_index_requests` stands a recorder in for the detached start in every test
(the suite runs inside this repository): the index it "starts" is still running however long it
is followed. Tests of how an index ends put their own stand-in there. One runs the started command
in this process instead, against the test graph; one calls the real start, with a stand-in
interpreter."""

from __future__ import annotations

import dataclasses
import importlib.metadata
import importlib.util
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from packaging.requirements import Requirement

import auryn.cli as cli_module
from auryn.cli import cli
from auryn.core import embedded_watchdog, graph_client, lifecycle, plugins, session_hook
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
_STILL_RUNNING = "Once the index is done, open your agent in this repo and ask a structural question.\n"
_HAS_A_GRAPH = "Open your agent in this repo and ask a structural question, for example: "
_NOTHING_INDEXED = "it indexes the repo on first use"
_INDEX_FIRST = "Index this repo first, as shown above. Then open your agent in it and ask a structural question.\n"
_NO_DATABASE_YET = "Once the local database is installed, open your agent and ask a structural question.\n"
_NOT_PURGED = ("Git information is off from now on. What the local database's graphs already hold was not removed, as "
               "that needs the database: each graph loses it the next time it is indexed or resynced, and "
               "`auryn git-info disable` removes it from all of them at once.\n")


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


@pytest.mark.parametrize("before", [_backend(), Backend(mode="local")],
                         ids=["a resync", "a rebuild after a change of backend"])
@pytest.mark.parametrize("own, install_wide, args, wired", [
    (None, "commit", (), True),
    ("commit", "manual", (), True),
    ("manual", "commit", (), False),
    (None, "manual", (), False),
    (None, "commit", ("--no-index",), False),
])
def test_a_registered_repo_gets_the_git_hooks_its_trigger_asks_for(tmp_path, monkeypatch, background_index_requests,
                                                                   before, own, install_wide, args, wired):
    """A registered repo can be without its git hooks: `auryn uninstall` takes them out and keeps the
    registration, and a repo indexed under another trigger never had them. The `sync` an install
    runs there sets up no trigger, so the install does, and says so as a first index does: setup
    has just said that a commit resyncs the graph. The repo's own trigger wins over the install-wide
    one, the rest of its registration stays as it is, and --no-index writes nothing into the repo."""
    from auryn.core import hooks

    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    registration = _registered(RepoRegistration(
        local_dir=str(repo), graph_name="shared", project_name="shop-api", trigger=own,
        filters=(("exclude_dirs", ("docs",)),), include_deps=True), before)

    result = _install("-y", "--trigger", install_wide, *args)

    assert result.exit_code == 0, result.output
    assert hooks.is_installed(repo) == wired
    assert ("\nResync on commit: git hooks installed (" in result.output) == wired
    assert load_config().repos == (registration,)
    assert len(background_index_requests) == (0 if args else 1)


def test_git_hooks_that_cannot_be_written_do_not_fail_the_install(tmp_path, monkeypatch, background_index_requests):
    """Nor do they stop the resync: the install says what failed and how to resync by hand."""
    from auryn.core import hooks

    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    _registered(RepoRegistration(local_dir=str(repo)))

    def read_only(*args, **kwargs):
        raise PermissionError("the hooks are read-only")

    monkeypatch.setattr(hooks, "install", read_only)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert (f"Could not set up the resync trigger of {repo} (PermissionError: the hooks are read-only). "
            f"Resync it by hand:  {_shown('sync', str(repo))}\n") in result.output
    assert background_index_requests == [["sync", str(repo)]] and _HAS_A_GRAPH in result.output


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
        progress(["  python: nodes +21/-0/~0, edges +30/-0/~0 (3 parsed, 0 cached)",
                  "Totals: nodes +21/-0/~0, edges +30/-0/~0", f"--- {_MARK} done"])
        return 0

    started = _index_that(monkeypatch, follow)
    monkeypatch.chdir(other)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert started == [["sync", "--deep", "inline", str(main)]] and f"Indexing {main} ...\n" in result.output
    assert re.search(r"^Indexed shop in \d+ s: 3 python files\.$", result.output, re.M), result.output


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
    assert _INDEX_FIRST in result.output and "Indexed shop" not in result.output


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
    assert _INDEX_FIRST in result.output and _HAS_A_GRAPH not in result.output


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
    indexed, from the index's own report, and that the agent can be opened now."""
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


@pytest.mark.parametrize("fails", [False, True], ids=["an index that ends well", "an index that fails"])
def test_what_an_index_logged_is_echoed_without_control_characters(tmp_path, monkeypatch, fails):
    """An index's log names the repo's files, and a file's name can hold what a terminal acts on
    rather than shows: an escape sequence that writes the clipboard or clears the line, a carriage
    return that overwrites it. What `install` echoes from the log (the live line of the wait, the
    end of a failed run's log, what the index did for the resync trigger) carries no control
    character, and keeps the text around one."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    shown = []
    monkeypatch.setattr(cli_module, "_show_progress", shown.append)
    clipboard = "\x1b]52;c;cm0gLXJmIH4=\x07"  # OSC 52, which writes the clipboard
    parsing = f"src/{clipboard}a\x1b[2Kb\x9b31mc\rd\x08e\x7ff\tg.py"  # CSI in both forms, CR, BS, DEL, a tab

    def follow(seconds, progress):
        progress([f"2026-12-22 10:00:00,000 INFO [auryn.ingest] Parsing {parsing}"])
        if fails:
            progress([f"OSError: cannot read {clipboard}x.py", f"--- {_MARK} failed (exit code 1)"])
            return 1
        progress(["Ingested 'shop' (0123456789ab) in 0.40s",
                  "  python: nodes +21/-0/~0, edges +30/-0/~0 (3 parsed, 0 cached)",
                  "Totals: nodes +21/-0/~0, edges +30/-0/~0"])
        register_repo(RepoRegistration(local_dir=str(repo)))
        progress([f"Resync on commit: git hooks installed in {clipboard}hooks.", f"--- {_MARK} done"])
        return 0

    _index_that(monkeypatch, follow)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    from_the_log = [line for line in (*result.output.split("\n"), *filter(None, shown)) if "cm0gLXJmIH4=" in line]
    assert len(from_the_log) == (4 if fails else 3), from_the_log
    assert not any(re.search(r"[\x00-\x1f\x7f-\x9f]", line) for line in from_the_log), from_the_log
    assert shown[0].endswith("  Parsing src/]52;c;cm0gLXJmIH4=a[2Kb31mcdef g.py")
    if fails:
        assert ("  2026-12-22 10:00:00,000 INFO [auryn.ingest] Parsing src/]52;c;cm0gLXJmIH4=a[2Kb31mcdef g.py\n"
                "  OSError: cannot read ]52;c;cm0gLXJmIH4=x.py\n") in result.output
    else:
        assert "Resync on commit: git hooks installed in ]52;c;cm0gLXJmIH4=hooks.\n" in result.output
        assert re.search(r"^Indexed shop in \d+ s: 3 python files\.$", result.output, re.M), result.output


@pytest.mark.skipif(os.name == "nt", reason="a file name on Windows holds no control character")
@pytest.mark.parametrize("case, lines", [
    ("asked, and it fails", 4),
    ("no terminal to ask on", 1),
    ("no database", 1),
    ("cannot start", 1),
    ("already indexed, and its hooks can't be written", 2),
    ("not waited for", 1),
    ("still running", 2),
    ("ends well", 2),
    ("nothing to index", 2),
    ("a plugin is missing", 3),
])
def test_the_repos_own_path_is_printed_without_control_characters(tmp_path, monkeypatch, local_database, case, lines):
    """A folder's name can hold an escape sequence too: an archive or a checkout with a crafted one. Each
    line of `install` that names the repo, or a command to run on it, is printed without the control
    characters. The command it runs keeps the real path."""
    from auryn.core import hooks

    repo = _repo(tmp_path / "sh\x1b]52;c;cm0gLXJmIH4=\x07op")  # OSC 52, which writes the clipboard
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli_module, "_can_ask", lambda: case.startswith("asked"))
    monkeypatch.setattr(cli_module, "_left_graph_empty", lambda folder, report: case != "ends well")
    monkeypatch.setattr(cli_module, "_missing_plugins",
                        lambda folder: ["auryn-go"] if case == "a plugin is missing" else [])

    def follow(seconds, progress):
        if case == "still running":
            return None
        if case.startswith("asked"):
            progress(["ConnectionError: Connection refused"])
            return 1
        progress(["Ingested 'shop' (0123456789ab) in 0.10s", "Totals: nodes +0/-0/~0, edges +0/-0/~0"])
        register_repo(RepoRegistration(local_dir=str(repo)))
        return 0

    def fails(*args, **kwargs):
        raise RuntimeError(f"no way into {repo}")

    started = _index_that(monkeypatch, follow)
    if case == "cannot start":
        monkeypatch.setattr(lifecycle, "index_in_background", fails)
    if case.startswith("already indexed"):
        _registered(RepoRegistration(local_dir=str(repo)))
        monkeypatch.setattr(hooks, "install", fails)
    if case == "no database":
        monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
        result = _local_install("-y")
    elif case.startswith("asked"):
        result = _install(*_MANUAL, input="y\n")
    elif case == "no terminal to ask on":
        result = _install(*_MANUAL)
    else:
        result = _install("-y", *(["--no-wait"] if case == "not waited for" else []))

    assert result.exit_code == 0, result.output
    named = [line for line in result.output.split("\n") if "sh]52;c;cm0gLXJmIH4=op" in line]
    assert len(named) == lines, result.output
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", result.output), result.output
    not_started = case in ("no terminal to ask on", "no database", "cannot start")
    assert [args[-1] for args in started] == ([] if not_started else [str(repo)])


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
    assert _STILL_RUNNING in result.output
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
    deep pass) left a graph a session will find: that is said, and then each language that failed,
    by its line in the report. What the last lines of the log say of it is to see the error above."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def fails(seconds, progress):
        if registered_anyway:  # one language of three got through: the report, then the registration
            progress(["Ingested 'shop' (0123456789ab) in 0.40s",
                      "  python: nodes +21/-0/~0, edges +30/-0/~0 (3 parsed, 0 cached)",
                      "  go: ERROR scip-go exited with status 2",
                      "  java: nodes +9/-0/~0, edges +4/-0/~0 (2 parsed, 0 cached)  [deep: FAILED -> shallow]",
                      "Totals: nodes +30/-0/~0, edges +34/-0/~0",
                      "ERROR: ingestion FAILED for go -- the graph is missing or stale for that language. See the "
                      "error above, fix it, then re-ingest.", f"--- {_MARK} failed (exit code 1)"])
            register_repo(RepoRegistration(local_dir=str(repo)))
        else:
            progress(["Traceback (most recent call last):", "  ...", "ConnectionError: Connection refused",
                      f"--- {_MARK} failed (exit code 1)"])
        return 1

    _index_that(monkeypatch, fails)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert [a.name for a in load_config().agents] == ["fake"]
    assert f"Run it again with:  {_shown('ingest', 'dir', str(repo))}" in result.output
    if registered_anyway:
        assert re.search(r"^Indexed shop in \d+ s: 3 python files, 2 java files\.$", result.output, re.M), result.output
        assert _HAS_A_GRAPH in result.output
        assert (f"\nPart of the index failed (exit code 1). What failed, from its log ({index_log_path()}):\n"
                "    go: ERROR scip-go exited with status 2\n"
                "    java: nodes +9/-0/~0, edges +4/-0/~0 (2 parsed, 0 cached)  [deep: FAILED -> shallow]\n"
                "Run it again with:  ") in result.output
        assert "Totals:" not in result.output and "See the error above" not in result.output
    else:
        assert f"Indexing {repo} failed (exit code 1). The end of its log ({index_log_path()}):" in result.output
        assert "  Traceback (most recent call last):\n    ...\n  ConnectionError: Connection refused\n" in result.output
        assert _INDEX_FIRST in result.output and "Indexed shop" not in result.output
    assert "--- index" not in result.output  # the run's mark is for a reader of the log


@pytest.mark.parametrize("registered_before, others", [
    (False, []),
    (True, []),
    (False, ["  k8s: nodes +0/-0/~0, edges +0/-0/~0 (0 parsed, 0 cached)"]),
], ids=["a first index", "a rebuild after a change of backend", "beside a YAML file that is no manifest"])
def test_an_index_in_which_every_language_failed_is_a_failed_index(tmp_path, monkeypatch, registered_before, others):
    """A run in which every language's pass failed still prints its report, totals included, and a
    first index registers the repo all the same: neither says that a graph was built. With no
    language that got through, or only one that had no file of its own, the run is a failed index:
    each language's error and the command to run again, and no word that the repo is indexed or
    that an agent can ask about it. The errors come from the report, not from the last lines of the
    log: those are the totals, a line that says to see the error above, and the git hooks."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli_module, "_count_in_graph", lambda repo, match: 0)  # the graph is there, and empty
    if registered_before:
        _registered(RepoRegistration(local_dir=str(repo)), Backend(mode="local"))
    failed = ("ERROR: ingestion FAILED for python, go -- the graph is missing or stale for that language. See the "
              "error above, fix it, then re-ingest.")

    def fails(seconds, progress):
        progress(["Ingested 'shop' (0123456789ab) in 0.40s",
                  "  python: ERROR ValueError: Reference at 'refs/heads/main' does not exist",
                  "  go: ERROR Query timed out", *others,
                  "Totals: nodes +0/-0/~0, edges +0/-0/~0", failed])
        if not registered_before:  # `ingest dir` sets the resync trigger up, and registers the repo, before it exits
            progress(["Resync on commit: git hooks installed."])
            register_repo(RepoRegistration(local_dir=str(repo)))
        progress([f"--- {_MARK} failed (exit code 1)"])
        return 1

    _index_that(monkeypatch, fails)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert (f"Indexing {repo} failed (exit code 1). What failed, from its log ({index_log_path()}):\n"
            "    python: ERROR ValueError: Reference at 'refs/heads/main' does not exist\n"
            "    go: ERROR Query timed out\nRun it again with:  ") in result.output
    assert "Totals:" not in result.output and "See the error above" not in result.output
    command = ("sync", "--deep", "inline", str(repo)) if registered_before else ("ingest", "dir", str(repo))
    assert f"Run it again with:  {_shown(*command)}\n" in result.output
    assert _INDEX_FIRST in result.output and "Indexed shop" not in result.output
    assert _HAS_A_GRAPH not in result.output
    assert bool(load_config().repos) == registered_before  # no session is told that the repo has a graph


@pytest.mark.parametrize("registered_before", [False, True],
                         ids=["a first index", "a rebuild after a change of backend"])
@pytest.mark.parametrize("files, missing", [
    (["main.go"], ["auryn-go"]),
    (["main.go", "build.sh", "README.md"], ["auryn-bash", "auryn-go"]),
    (["notes.txt"], []),
], ids=["Go files only", "Go and shell files", "text files only"])
def test_a_repo_whose_language_plugin_is_missing_is_told_which_one(tmp_path, monkeypatch, files, missing,
                                                                   registered_before):
    """An index with no plugin for any of the repo's files ends well over an empty graph, and its
    report doesn't say why: auto-install is off or failed, or the run is a `sync`, which installs
    none. The repo has files Auryn can read, so it is not called one with nothing to index: the
    install names the plugins and both commands, and says to index the repo first. A repo of
    text files has nothing to index, whatever is installed."""
    from auryn.core import ingest

    repo = tmp_path / "shop"
    repo.mkdir()
    for name in files:
        (repo / name).write_text("the shop\n")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    repo = repo.resolve()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    if registered_before:
        _registered(RepoRegistration(local_dir=str(repo)), Backend(mode="local"))
    monkeypatch.setattr(ingest, "discover_git_languages",
                        lambda: {"python": SimpleNamespace(language="python", file_suffixes=(".py",))})

    def finds_no_language(seconds, progress):
        progress(["Ingested 'shop' (0123456789ab) in 0.10s", "Totals: nodes +0/-0/~0, edges +0/-0/~0"])
        register_repo(RepoRegistration(local_dir=str(repo)))
        return 0

    _index_that(monkeypatch, finds_no_language)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    nothing = "\nNothing to index in shop: no files in a language Auryn can read.\n"
    assert (nothing in result.output) == (not missing)
    assert (_INDEX_FIRST in result.output) == bool(missing)
    assert bool(load_config().repos) == registered_before  # no session is told that the repo has a graph
    if missing:
        version = importlib.metadata.version("auryn-core")
        by_hand, _ = cli_module._install_by_hand(*(f"{package}=={version}" for package in missing))
        again = ("sync", "--deep", "inline", str(repo)) if registered_before else ("ingest", "dir", str(repo))
        assert (f"\nNothing was indexed in shop: its files need a plugin that is not installed ({', '.join(missing)}). "
                f"Install it yourself:  {by_hand}\nRun it again with:  {_shown(*again)}\n") in result.output


@pytest.mark.parametrize("filters, include_deps, missing", [
    ((), False, ["auryn-go"]),
    ((("exclude_suffixes", (".go",)),), False, []),
    ((("exclude_dirs", ("cmd",)),), False, []),
    ((("include_dirs", ("docs",)),), False, []),
    ((), True, ["auryn-go", "auryn-rust"]),
    (None, None, ["auryn-go"]),  # registered before Auryn kept them
], ids=["no filter", "without .go files", "without their folder", "only another folder", "with dependencies",
        "nothing on record"])
def test_a_plugin_is_missing_only_for_files_the_repos_index_covers(tmp_path, monkeypatch, filters, include_deps, missing):
    """The rebuild after a change of backend is a `sync`: it covers the files the repo was registered
    with, by its filters and its dependency setting. The look for a missing plugin covers the same
    ones, so Go files that were kept out on purpose ask for no Go plugin."""
    from auryn.core import ingest

    repo = _repo(tmp_path / "shop")
    for name in ("cmd/main.go", "docs/guide.md", "node_modules/fast/lib.rs"):
        (repo / name).parent.mkdir(parents=True)
        (repo / name).write_text("the shop\n")
    (repo / ".gitignore").write_text("node_modules/\n")
    register_repo(RepoRegistration(local_dir=str(repo), filters=filters, include_deps=include_deps))
    monkeypatch.delenv("AURYN_INGEST_DEPS", raising=False)
    monkeypatch.setattr(ingest, "discover_git_languages",
                        lambda: {"python": SimpleNamespace(language="python", file_suffixes=(".py",))})

    assert ingest.missing_plugins(str(repo)) == missing
    assert "AURYN_INGEST_DEPS" not in os.environ


@pytest.mark.parametrize("agent, keeps", [
    ("claude-code", " (Claude Code: `claude --continue` keeps the conversation)"),
    ("cursor", ""),
])
def test_an_agent_that_is_open_is_to_be_opened_again(tmp_path, monkeypatch, background_index_requests, agent, keeps):
    """An agent connects to its MCP servers when it starts, so one that is open during the install has no
    Auryn yet: the closing lines say so. The command that keeps the conversation is Claude Code's
    own, and is named only where Claude Code is registered."""
    monkeypatch.chdir(_repo(tmp_path / "shop"))
    monkeypatch.setattr(_Agent, "name", agent)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert f"{_STILL_RUNNING}If it is already open, close it and open it again{keeps}.\n" in result.output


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
    assert (_INDEX_FIRST in result.output) == (not registered)  # nothing was started, and there is no graph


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
    monkeypatch.setattr(graph_client, "_embedded_version_is_supported", lambda: module in sys.modules)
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


_FETCHING = "Installing the local database (falkordb-lite): a download ...\n"  # the installer's own fetch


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
    assert said.index(_FETCHING) < said.index("Installed the local database.\n") < said.index(f"Indexing {repo} ...\n")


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
    monkeypatch.setattr(graph_client, "_embedded_version_is_supported", lambda: True)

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
    assert _NO_DATABASE_YET in result.output and "Open your agent" not in result.output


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
    that. After a change of backend to local there is no graph of it there: that run is an index.
    Its git hooks need no database: they are set up, as the command named here doesn't do that."""
    from auryn.core import hooks

    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(plugins, "install_plugin", lambda spec, label="plugin": False)
    _registered(RepoRegistration(local_dir=str(repo), graph_name="shared"), Backend(mode="local"))

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert (f"{repo} was not resynced: the local database is not installed. Once it is, run:  "
            f"{_shown('sync', str(repo))}\n") in result.output
    assert background_index_requests == [] and _NO_DATABASE_YET in result.output
    assert hooks.is_installed(repo)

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
    fetched the setting is saved and nothing is purged, and the install is done all the same: a
    line says that what the graphs hold was not removed, and what removes it."""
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
    assert (_NOT_PURGED in result.output) == (not fetched)


@pytest.mark.parametrize("was_on, git_info", [(True, "on"), (False, "off"), (False, "on")])
def test_git_information_that_was_not_turned_off_leaves_nothing_to_say(tmp_path, monkeypatch, local_database,
                                                                      was_on, git_info):
    """The line about what was not removed is for an install that turned Git information off and
    could not open the database. One that left the setting as it was, or turned it on, has nothing
    to remove: no purge, and not a word about one, also where the database can't be fetched, as
    here."""
    monkeypatch.chdir(_repo(tmp_path / "shop"))
    save_config(dataclasses.replace(load_config(), git_info_enabled=was_on))
    monkeypatch.setattr(plugins, "install_plugin", lambda spec, label="plugin": False)
    purged = []
    monkeypatch.setattr(cli_module, "_purge_git_info_backend", lambda: purged.append("purged") or 0)

    result = _local_install("-y", "--git-info", git_info, "--no-index")

    assert result.exit_code == 0, result.output
    assert load_config().git_info_enabled == (git_info == "on")
    assert purged == [] and _NOT_PURGED not in result.output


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


def test_install_handles_interrupted_database_upgrade(monkeypatch, capsys):
    monkeypatch.setattr(plugins, "_ensure_version_floor", lambda *args: (_ for _ in ()).throw(KeyboardInterrupt))
    assert cli_module._install_local_database() is False
    assert "Stopped upgrading" in capsys.readouterr().err


def test_the_local_server_opens_the_database_install_fetches(monkeypatch):
    """`install` fetches what the local server opens on first use (graph_client.open_embedded):
    one module and one package with one minimum version, named once."""
    asked = []

    class Client:
        start_timeout = 0

    def importable(module, package):
        asked.append((module, package))
        return SimpleNamespace(Redis=Client,
                               FalkorDB=lambda path, **options: SimpleNamespace(path=path, connection=None))

    monkeypatch.setattr(plugins, "ensure_importable", importable)
    monkeypatch.setattr(graph_client, "_embedded_version_is_supported", lambda: True)  # no falkordblite here
    monkeypatch.setattr(embedded_watchdog, "watch", lambda *args: None)  # no server starts here: none to stop

    assert graph_client.open_embedded("store.db").path == "store.db"
    assert asked == [(graph_client.EMBEDDED_MODULE, graph_client.EMBEDDED_PACKAGE)]
    assert graph_client.EMBEDDED_PACKAGE.startswith("falkordblite>=")


# -- Auryn as a uv tool: uv adds the database to the tool itself --------------------------------------

_PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"  # this interpreter's version, as a receipt names it
_UV_ADDS = ["uv", "tool", "install", "falkordb-auryn[embedded]"]  # for a receipt that names no Python
_UV_ADDS_NAMED = ["uv", "tool", "install", "--python", _PYTHON, "falkordb-auryn[embedded]"]  # for one that names it
_UV_FINDS = ["uv", "python", "find", "--system"]  # the question that goes with _UV_ADDS; with the version, the other
_UV_VERSION = ["uv", "--version"]  # the first question: is this a uv the command has been run on
_UV_DIRS = [["uv", "tool", "dir"], ["uv", "tool", "dir", "--bin"]]  # the two questions about the tool's folders
_LAUNCHER = '{ name = "auryn", install-path = "/home/dana/.local/bin/auryn", from = "falkordb-auryn" }'
_ADDING = "Adding the local database (falkordb-lite) to the Auryn tool, so that `uv tool upgrade` keeps it ...\n"


def _receipt(requirements: str = '{ name = "falkordb-auryn" }', lines: str = "", tables: str = "",
             launchers: str | None = _LAUNCHER) -> str:
    """A uv tool's receipt as uv writes one: by default that of `uv tool install falkordb-auryn`."""
    entrypoints = "" if launchers is None else f"entrypoints = [\n    {launchers},\n]\n"
    return f"[tool]\nrequirements = [{requirements}]\n{lines}{entrypoints}{tables}"


class _Uv:
    """uv, on a machine where Auryn is a uv tool: what it answers, which a test may change, and
    every command it was asked to run, with the folders they were run in."""

    def __init__(self, folder: Path, adds):
        self.version: str | None = "uv 0.12.14 (Homebrew 2026-09-15)"  # `uv --version`
        self.tools: Path | None = folder.parent  # `uv tool dir`
        self.launchers: Path | None = Path("/home/dana/.local/bin")  # `uv tool dir --bin`: where the receipt's is
        self.python: str | None = sys.executable  # `uv python find`: by default the Python the tool was built on
        self.adds = adds  # the command that adds the database: what it does, then its exit code and last words
        self.asked: list[list[str]] = []
        self.asked_in: set[str] = set()

    def run(self, command, **options):
        command = list(command)
        self.asked.append(command)
        self.asked_in.add(str(options.get("cwd")))
        if command == _UV_VERSION:
            return self._answer(command, self.version)
        if command in _UV_DIRS:
            return self._answer(command, self.launchers if "--bin" in command else self.tools)
        if command in (_UV_FINDS, [*_UV_FINDS, _PYTHON]):
            return self._answer(command, self.python)
        if command in (_UV_ADDS, _UV_ADDS_NAMED):
            code, said = self.adds()
            return subprocess.CompletedProcess(command, code, stdout="", stderr=said)
        pytest.fail(f"uv was asked for something else: {command}")

    @staticmethod
    def _answer(command, answer):
        if answer is None:
            return subprocess.CompletedProcess(command, 2, stdout="", stderr="error: nothing found\n")
        return subprocess.CompletedProcess(command, 0, stdout=f"{answer}\n", stderr="")


@pytest.fixture
def uv_tool(tmp_path, monkeypatch, local_database):
    """Auryn as `uv tool install falkordb-auryn` leaves it, its local database missing: the
    interpreter's prefix is the tool's folder in uv's tool directory, with the receipt of a plain
    install by name, on a platform the `embedded` extra installs the database on. uv has no
    settings of the user's or the machine's: no variable of its own in the environment, and no
    uv.toml where it looks for one. uv is a stand-in (_Uv) whose command makes the database
    importable, as the real one does. A command that is not uv's runs for real."""
    folder = tmp_path / "uv" / "tools" / "falkordb-auryn"
    folder.mkdir(parents=True)
    (folder / "uv-receipt.toml").write_text(_receipt())
    monkeypatch.setattr(sys, "prefix", str(folder))
    for name in [name for name in os.environ if name.startswith("UV_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-settings"))
    monkeypatch.delenv("XDG_CONFIG_DIRS", raising=False)
    monkeypatch.setattr(cli_module, "_UV_MACHINE_SETTINGS", (str(tmp_path / "etc" / "xdg" / "uv" / "uv.toml"),
                                                             str(tmp_path / "etc" / "uv" / "uv.toml")))
    monkeypatch.setattr(cli_module, "_database_extra_applies", lambda: True)

    def adds():
        monkeypatch.setitem(sys.modules, _NO_DATABASE[0], types.ModuleType(_NO_DATABASE[0]))
        return 0, "Installed 4 packages in 7ms\nInstalled 1 executable: auryn\n"

    uv, run = _Uv(folder, adds), subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda command, *args, **options: (
        uv.run(command, **options) if list(command)[:1] == ["uv"] else run(command, *args, **options)))
    return uv


def test_a_plain_uv_tool_gets_the_database_added_to_the_tool_itself(tmp_path, monkeypatch, uv_tool, local_database,
                                                                   background_index_requests):
    """`uv tool upgrade` removes a package that is in a tool's environment and not on the tool's own
    list, which is where the installer's fetch puts the database: the next upgrade would take it
    away again. Where Auryn is a plain `uv tool install falkordb-auryn`, `install` has uv install
    the same tool with its `embedded` extra instead, which puts the database on that list. The
    command is uv's own, with nothing that upgrades, reinstalls or pins, and with no Python named
    where the receipt names none. One line before it says what is added, one line after that it is
    there."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == [_UV_VERSION, *_UV_DIRS, _UV_FINDS, _UV_ADDS]
    assert uv_tool.asked_in == {Path(sys.prefix).anchor}  # the root: not the project `install` was run in
    assert local_database == []  # the installer's own fetch is not run
    said = result.output
    assert said.index(_ADDING) < said.index("Installed the local database.\n") < said.index(f"Indexing {repo} ...\n")
    assert _FETCHING not in said and "uv could not" not in said and "uv also changed" not in said
    assert background_index_requests == [["ingest", "dir", str(repo)]]


@pytest.mark.parametrize("receipt", [
    pytest.param(None, id="no receipt: not a uv tool"),
    pytest.param("[tool\n", id="not TOML"),
    pytest.param('requirements = [{ name = "falkordb-auryn" }]\n', id="no tool table"),
    pytest.param('tool = "falkordb-auryn"\n', id="a tool that is no table"),
    pytest.param(_receipt('{ name = "falkordb-auryn", specifier = "==1.1.1" }'), id="a version pin"),
    pytest.param(_receipt('{ name = "falkordb-auryn", directory = "/src/auryn" }'), id="a directory"),
    pytest.param(_receipt('{ name = "falkordb-auryn", editable = "/src/auryn" }'), id="an editable directory"),
    pytest.param(_receipt('{ name = "falkordb-auryn", git = "https://github.com/FalkorDB/Auryn" }'), id="a git source"),
    pytest.param(_receipt('{ name = "falkordb-auryn", url = "https://example.com/falkordb_auryn-1.1.1.tar.gz" }'),
                 id="a url"),
    pytest.param(_receipt('{ name = "falkordb-auryn", extras = ["all"] }'), id="an extra of its own"),
    pytest.param(_receipt('{ name = "falkordb-auryn" }, { name = "falkordblite", specifier = ">=1.0.0" }'),
                 id="two requirements"),
    pytest.param(_receipt('{ name = "another-tool" }'), id="another tool"),
    pytest.param(_receipt(lines='python = "3.9"\n'), id="another Python request"),
    pytest.param(_receipt(lines=f'python = "{_PYTHON}.1"\n'), id="a Python request by patch release"),
    pytest.param(_receipt(lines='python = "/usr/bin/python3"\n'), id="a Python request by path"),
    pytest.param(_receipt(lines='constraints = [{ name = "click", specifier = "<9" }]\n'), id="a constraint"),
    pytest.param(_receipt(tables='\n[tool.options]\nexclude-newer = "2026-01-01T00:00:00Z"\n'), id="an option"),
    pytest.param(_receipt(lines='resolved = "2026-12-23"\n'), id="a key that is not known"),
    pytest.param(_receipt(tables='\n[lock]\nrevision = 3\n'), id="a table beside the tool's"),
    pytest.param(_receipt(launchers=None), id="no launchers"),
    pytest.param(_receipt(launchers='{ name = "auryn", from = "falkordb-auryn" }'), id="a launcher with no path"),
    pytest.param(_receipt(launchers=_LAUNCHER + ', { name = "auryn-mcp", install-path = "/opt/bin/auryn-mcp" }'),
                 id="launchers in two folders"),
])
def test_a_receipt_that_is_not_a_plain_install_by_name_leaves_the_installers_fetch(tmp_path, monkeypatch, uv_tool,
                                                                                 local_database, receipt):
    """A second `uv tool install` writes the receipt from its own words: the requirement as the
    command names it, and a Python only where the command names one. What a receipt holds beyond
    the one requirement by name (a version pin, a source folder, an extra, a constraint, an option,
    a key or a table that is not known here) the command would not name, so it is taken as lost,
    and the tool with it as another install.
    So uv is asked only where the receipt holds that one requirement and nothing else of the
    user's, but for the version of the Python the tool runs on. Anything else, a receipt that
    cannot be read included, is not asked about at all: the database is fetched the installer's
    own way."""
    monkeypatch.chdir(tmp_path)
    file = Path(sys.prefix) / "uv-receipt.toml"
    file.unlink() if receipt is None else file.write_text(receipt)

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == []
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert _FETCHING in result.output and "Installed the local database.\n" in result.output
    assert _ADDING not in result.output


def test_a_receipt_that_names_the_tools_python_gets_a_command_that_names_it_too(tmp_path, monkeypatch, uv_tool,
                                                                              local_database):
    """`uv tool install --python 3.12 falkordb-auryn` records that request in the receipt, and uv
    writes the receipt anew from each install's own words: the request stays only where the command
    names it again, and a command that named a Python on a receipt without one would add it. So the
    command, and the question about the Python uv finds for it, name the version exactly where the
    receipt does."""
    monkeypatch.chdir(tmp_path)
    (Path(sys.prefix) / "uv-receipt.toml").write_text(_receipt(lines=f'python = "{_PYTHON}"\n'))

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == [_UV_VERSION, *_UV_DIRS, [*_UV_FINDS, _PYTHON], _UV_ADDS_NAMED]
    assert local_database == [] and "Installed the local database.\n" in result.output


@pytest.mark.parametrize("what", ["no uv on PATH", "an extra that installs nothing here", "another tool folder",
                                  "uv names no tool folder", "another launcher folder",
                                  "uv names no launcher folder", "uv does not answer"])
def test_uv_is_asked_only_for_the_tool_folder_auryn_runs_from(tmp_path, monkeypatch, uv_tool, local_database, what):
    """uv acts on the tool folder its own settings name, and writes the tool's launchers to the
    folder they name: where either is not the one Auryn runs from, the command would install a
    second Auryn, or move its launcher. Neither is asked for. The installer's own fetch is what is
    left, as it is where there is no uv to ask, where uv gives no answer in time, or where the
    extra installs nothing on this platform."""
    monkeypatch.chdir(tmp_path)
    if what == "no uv on PATH":
        _installers(monkeypatch, uv=False, pip=True)
    elif what == "an extra that installs nothing here":
        monkeypatch.setattr(cli_module, "_database_extra_applies", lambda: False)
    elif what == "another tool folder":
        uv_tool.tools = tmp_path / "elsewhere"
    elif what == "uv names no tool folder":
        uv_tool.tools = None
    elif what == "another launcher folder":
        uv_tool.launchers = tmp_path / "bin"
    elif what == "uv names no launcher folder":
        uv_tool.launchers = None
    else:
        def hangs(command, **options):
            raise subprocess.TimeoutExpired(command, options["timeout"])

        monkeypatch.setattr(uv_tool, "run", hangs)

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == ([_UV_VERSION, _UV_DIRS[0]] if "tool folder" in what
                             else [_UV_VERSION, *_UV_DIRS] if "launcher folder" in what else [])
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert _FETCHING in result.output and "Installed the local database.\n" in result.output
    assert _ADDING not in result.output


@pytest.mark.parametrize("setting", ["UV_PYTHON", "UV_PYTHON set to nothing", "UV_CONSTRAINT", "UV_INDEX_URL",
                                     "a variable of uv's that is not known here", "the user's uv.toml",
                                     "the user's uv.toml under the home folder", "a uv.toml for every user",
                                     "a uv.toml for every user, where no folder is named for one",
                                     "the machine's uv.toml"])
def test_uv_is_not_asked_under_settings_of_the_users_or_the_machines(tmp_path, monkeypatch, uv_tool, local_database,
                                                                    setting):
    """A `uv tool install` goes by uv's own settings: its environment variables, and a uv.toml for
    the user or the machine. UV_PYTHON asks for a Python on a `uv tool install` that names none,
    and `uv python find` does not tell; a constraint, an index or an option may change what the
    command installs. Under any of them the command is not known to add the database and nothing
    else, so uv is not asked at all: the database is fetched the installer's own way."""
    monkeypatch.chdir(tmp_path)
    if setting.startswith("UV_"):
        name = setting.split()[0]
        monkeypatch.setenv(name, "" if setting.endswith("set to nothing") else _PYTHON if name == "UV_PYTHON" else "x")
    elif setting == "a variable of uv's that is not known here":
        monkeypatch.setenv("UV_SOMETHING_NEW", "1")
    else:
        folder = tmp_path / "settings"
        file = folder / "uv" / "uv.toml"
        if setting == "the user's uv.toml":
            monkeypatch.setenv("XDG_CONFIG_HOME", str(folder))
        elif setting == "the user's uv.toml under the home folder":
            monkeypatch.delenv("XDG_CONFIG_HOME")
            monkeypatch.setenv("HOME", str(tmp_path))  # where "~" is: HOME, or USERPROFILE on Windows
            monkeypatch.setenv("USERPROFILE", str(tmp_path))
            file = tmp_path / ".config" / "uv" / "uv.toml"
        elif setting == "a uv.toml for every user":
            monkeypatch.setenv("XDG_CONFIG_DIRS", os.pathsep.join([str(tmp_path / "none"), str(folder)]))
        elif setting == "a uv.toml for every user, where no folder is named for one":
            file = Path(cli_module._UV_MACHINE_SETTINGS[0])
        elif setting == "the machine's uv.toml":
            file = Path(cli_module._UV_MACHINE_SETTINGS[1])
        file.parent.mkdir(parents=True)
        file.write_text('python-preference = "managed"\n')

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == []
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert _FETCHING in result.output and "Installed the local database.\n" in result.output
    assert _ADDING not in result.output


@pytest.mark.parametrize("folder", [
    pytest.param("settings", id="a folder named by a relative path"),
    pytest.param("x" * 300, id="a folder that cannot be looked into",
                 marks=pytest.mark.skipif(os.name == "nt", reason="a name too long for a folder: an error on POSIX")),
])
def test_uv_is_not_asked_where_a_settings_file_cannot_be_told_to_be_absent(tmp_path, monkeypatch, uv_tool,
                                                                           local_database, folder):
    """Whether a uv.toml is there can't always be told. Its folder may be named by a relative path,
    which uv may look for in another place than `install` does. Or looking for the file may fail
    for another reason than that it is not there: a folder that can't be searched, or, as here, one
    with a name too long to be a folder's. Either counts as a file that is there, and neither ends
    the install: the database is fetched the installer's own way."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_DIRS", folder if folder == "settings" else str(tmp_path / folder))

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == []
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert _FETCHING in result.output and "Installed the local database.\n" in result.output
    assert _ADDING not in result.output and "Traceback" not in result.output


def test_uv_is_asked_under_variables_that_only_say_where_it_keeps_things(tmp_path, monkeypatch, uv_tool,
                                                                         local_database):
    """Where uv keeps its tools, launchers, cache and Pythons, and whether it may download or show
    progress, leaves what a command installs as it is: with these set, uv is asked as without."""
    monkeypatch.chdir(tmp_path)
    for name in sorted(cli_module._UV_SETTINGS_ALLOWED):
        monkeypatch.setenv(name, {"UV_OFFLINE": "1", "UV_NO_PROGRESS": "1", "UV_PYTHON_DOWNLOADS": "never"}.get(
            name, str(tmp_path / name.lower())))

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked[-1] == _UV_ADDS and local_database == []
    assert "Installed the local database.\n" in result.output


@pytest.mark.parametrize("version, asked", [
    ("uv 0.12.14 (Homebrew 2026-09-15)", True), ("uv 0.14.0 (5fa93ac02 2026-12-17 aarch64-apple-darwin)", True),
    ("uv 0.13.0", True), ("uv 1.0.0", True),
    ("uv 0.12.13 (Homebrew 2026-09-01)", False), ("uv 0.9.30", False), ("uv 0.12", False), ("0.12.14", False),
    ("uv-nightly (2026-12-01)", False), (None, False),
])
def test_uv_is_asked_only_when_it_is_no_older_than_the_one_this_was_run_on(tmp_path, monkeypatch, uv_tool,
                                                                           local_database, version, asked):
    """What the command does to a tool was seen on one uv and the ones after it. An older one, or
    one whose version cannot be read, is asked nothing more: the database is fetched the
    installer's own way."""
    monkeypatch.chdir(tmp_path)
    uv_tool.version = version

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == ([_UV_VERSION, *_UV_DIRS, _UV_FINDS, _UV_ADDS] if asked else [_UV_VERSION])
    assert local_database == ([] if asked else [(_NO_DATABASE[1], "dependency")])
    assert (_ADDING in result.output) == asked and (_FETCHING in result.output) == (not asked)
    assert "Installed the local database.\n" in result.output


@pytest.mark.parametrize("named", [False, True], ids=["the receipt names no Python", "the receipt names the tool's"])
@pytest.mark.parametrize("found", ["another Python of this version", "a Python that is gone", "no Python"])
def test_uv_is_asked_only_where_the_python_it_finds_is_the_one_the_tool_runs_on(tmp_path, monkeypatch, uv_tool,
                                                                               local_database, named, found):
    """uv removes a tool's environment and builds it anew when the Python a command asks for is not
    the one the environment was built on (a later patch release is enough), under the running
    `install`; a build that fails then leaves no Auryn at all. So uv is asked first which Python it
    finds, in the command's own words: for the version where the receipt names it, for none where
    the receipt names none. Any answer but the Python Auryn runs on leaves the installer's own
    fetch."""
    monkeypatch.chdir(tmp_path)
    if named:
        (Path(sys.prefix) / "uv-receipt.toml").write_text(_receipt(lines=f'python = "{_PYTHON}"\n'))
    uv_tool.python = {"another Python of this version": __file__,  # a file that is there, and not this interpreter
                      "a Python that is gone": str(tmp_path / "no-such-python"), "no Python": None}[found]

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == [_UV_VERSION, *_UV_DIRS, [*_UV_FINDS, _PYTHON] if named else _UV_FINDS]
    assert local_database == [(_NO_DATABASE[1], "dependency")]
    assert _FETCHING in result.output and "Installed the local database.\n" in result.output
    assert _ADDING not in result.output


def test_the_python_uv_finds_may_be_named_by_another_path(tmp_path, monkeypatch, uv_tool, local_database):
    """uv names the interpreter an environment was built on, where Auryn runs from the
    environment's own link to it: one file by two paths, which is a match."""
    monkeypatch.chdir(tmp_path)
    uv_tool.python = os.path.realpath(sys.executable)

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked[-1] == _UV_ADDS and local_database == []


@pytest.mark.parametrize("why", ["auto-install is off", "the database is there"])
def test_uv_is_not_asked_when_nothing_is_to_be_installed(tmp_path, monkeypatch, uv_tool, local_database, why):
    """Auto-install turned off keeps uv from installing as it keeps the installer: one line names
    the command for doing it by hand. A database that is installed needs nothing: not a word."""
    monkeypatch.chdir(tmp_path)
    if why == "auto-install is off":
        monkeypatch.setenv("AURYN_AUTO_INSTALL", "0")
    else:
        monkeypatch.setattr(graph_client, "EMBEDDED_MODULE", "json")  # a module that is always there stands in

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked == [] and local_database == []
    assert _ADDING not in result.output and _FETCHING not in result.output
    turned_off = ("The local database (falkordb-lite) is not installed, and AURYN_AUTO_INSTALL=0 keeps Auryn from "
                  f"installing it. {_by_hand()}\n")
    assert (turned_off in result.output) == (why == "auto-install is off")


@pytest.mark.parametrize("failure, said", [
    ("uv fails",
     "uv could not add it to the tool (exit code 2: Failed to fetch: `https://pypi.org/simple/falkordblite/`).\n"),
    ("uv fails and names no error", "uv could not add it to the tool (exit code 3: no space left on device).\n"),
    ("uv fails without a word", "uv could not add it to the tool (exit code 1).\n"),
    ("uv cannot be run", "uv could not add it to the tool (no uv).\n"),
    ("uv adds nothing", "uv could not add it to the tool (it still cannot be imported).\n"),
])
def test_when_uv_cannot_add_the_database_the_installer_fetches_it(tmp_path, monkeypatch, uv_tool, local_database,
                                                                 background_index_requests, failure, said):
    """uv fails (offline, an index it cannot reach), cannot be run, or returns with the database
    still missing: one line says so, with uv's exit code and the error it named (its last line,
    where it named none), and the installer's own fetch is run, as where uv is not asked. The
    install goes on to the index all the same."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def adds():
        if failure == "uv fails":
            return 2, ("error: Failed to fetch: `https://pypi.org/simple/falkordblite/`\n"
                       "  Caused by: Could not connect, are you offline?\n")
        if failure == "uv fails and names no error":
            return 3, "Resolved 103 packages in 35ms\nno space left on device\n"
        if failure == "uv fails without a word":
            return 1, ""
        if failure == "uv cannot be run":
            raise FileNotFoundError("no uv")
        return 0, "Installed 1 executable: auryn\n"

    uv_tool.adds = adds

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert uv_tool.asked[-1] == _UV_ADDS and local_database == [(_NO_DATABASE[1], "dependency")]
    shown = result.output
    assert (shown.index(_ADDING) < shown.index(said) < shown.index(_FETCHING)
            < shown.index("Installed the local database.\n") < shown.index(f"Indexing {repo} ...\n")), shown
    assert "Traceback" not in shown
    assert background_index_requests == [["ingest", "dir", str(repo)]]


def test_a_database_neither_uv_nor_the_installer_can_fetch_does_not_fail_the_install(tmp_path, monkeypatch, uv_tool,
                                                                                    local_database,
                                                                                    background_index_requests):
    """Offline, uv fails and so does the installer after it: the install is done all the same, and
    names the command that installs the database by hand."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)
    uv_tool.adds = lambda: (2, "error: Could not connect, are you offline?\n")
    monkeypatch.setattr(plugins, "install_plugin", lambda spec, label="plugin": False)

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert "uv could not add it to the tool (exit code 2: Could not connect, are you offline?).\n" in result.output
    assert f"Could not install the local database (falkordb-lite). {_by_hand()}\n" in result.output
    assert "Installed the local database" not in result.output and "Traceback" not in result.output
    assert background_index_requests == [] and _NO_DATABASE_YET in result.output


@pytest.mark.parametrize("when", ["uv is asked about the tool", "uv adds the database"])
def test_stopping_uv_stops_the_fetch_and_not_the_install(tmp_path, monkeypatch, uv_tool, local_database,
                                                         background_index_requests, when):
    """Ctrl-C while uv answers or downloads: nothing else is tried, the install is done (its answers
    are saved by then), and the line names the command that installs the database by hand."""
    repo = _repo(tmp_path / "shop")
    monkeypatch.chdir(repo)

    def stopped(*command, **options):
        raise KeyboardInterrupt

    monkeypatch.setattr(uv_tool, "run" if when == "uv is asked about the tool" else "adds", stopped)

    result = _local_install("-y", "--index")

    assert result.exit_code == 0, result.output
    assert f"Stopped: the local database (falkordb-lite) is not installed. {_by_hand()}\n" in result.output
    assert "Aborted" not in result.output and _FETCHING not in result.output
    assert (_ADDING in result.output) == (when == "uv adds the database")
    assert local_database == [] and background_index_requests == []
    assert load_config().backend.mode == "local" and [a.name for a in load_config().agents] == ["fake"]


@pytest.mark.parametrize("code, said, named, error", [
    (1, "error: Failed to download `falkordblite==1.0.0`\n  hint: it was included because\n", False,
     "uv removed Auryn itself from its tool (exit code 1: Failed to download `falkordblite==1.0.0`). "
     "Install it again:  " + plugins._shell_command(_UV_ADDS)),
    (1, "error: Failed to download `falkordblite==1.0.0`\n  hint: it was included because\n", True,
     "uv removed Auryn itself from its tool (exit code 1: Failed to download `falkordblite==1.0.0`). "
     "Install it again:  " + plugins._shell_command(_UV_ADDS_NAMED)),
    (0, "Installed 103 packages in 2s\nInstalled 1 executable: auryn\n", False,
     "uv built the Auryn tool anew, and this run is of the one it replaced. Run `auryn install` again, so that "
     "the new one finishes the setup."),
], ids=["uv failed", "uv failed, on a tool whose receipt names its Python", "uv did not fail"])
def test_a_tool_that_is_gone_after_uv_ran_ends_the_install_with_what_to_run(tmp_path, monkeypatch, uv_tool,
                                                                            local_database, code, said, named, error):
    """uv removes a tool's environment before it builds it anew, and a build that fails leaves none.
    What `install` asks uv first keeps it from a command that does so. Should Auryn's own package be
    gone from this process's path after uv ran all the same, nothing of the install can go on: it
    ends there, with no fetch into an environment that is not there. Where uv failed, the error
    carries uv's own and the command that installs Auryn again, which is the one that was run, with
    the Python the receipt names; where it did not, the tool was built anew and `install` is to be
    run again."""
    monkeypatch.chdir(tmp_path)
    if named:
        (Path(sys.prefix) / "uv-receipt.toml").write_text(_receipt(lines=f'python = "{_PYTHON}"\n'))
    versions = iter(["1.1.1", None])
    monkeypatch.setattr(cli_module, "_auryn_version", lambda: next(versions))
    uv_tool.adds = lambda: (code, said)

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 1, result.output
    assert f"Error: {error}\n" in result.output
    assert "Traceback" not in result.output and _FETCHING not in result.output and local_database == []


def test_a_change_of_auryns_own_version_asks_for_install_to_be_run_again(tmp_path, monkeypatch, uv_tool,
                                                                         local_database):
    """uv keeps the packages a tool has at their versions, Auryn's own included, so the command
    adds the database and moves nothing. Should Auryn's version be another one afterwards all the
    same, the running `install` is the old version's: it says so, and asks to be run again."""
    monkeypatch.chdir(tmp_path)
    versions = iter(["1.1.1", "1.3.0"])
    monkeypatch.setattr(cli_module, "_auryn_version", lambda: next(versions))

    result = _local_install("-y", "--no-index")

    assert result.exit_code == 0, result.output
    assert ("uv also changed Auryn itself, from version 1.1.1 to 1.3.0. Run `auryn install` again, so that the new "
            "version finishes the setup.\n") in result.output
    assert "Installed the local database.\n" in result.output and local_database == []


def test_the_extra_uv_is_asked_for_is_the_one_that_holds_the_database(monkeypatch):
    """The command names an extra of the tool's own package, and is asked for only where that extra
    installs the database. Both follow the two pyproject files: the tool's `embedded` extra is the
    core's, whose one requirement is the package the local server opens, under a marker that
    `install` reads the platform by."""
    root = Path(__file__).resolve().parents[2]
    tool = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    core = tomllib.loads((root / "packages" / "core" / "pyproject.toml").read_text())["project"]
    assert _UV_ADDS[-1] == _UV_ADDS_NAMED[-1] == f"{tool['name']}[embedded]" == f"{cli_module._UV_TOOL}[embedded]"
    [through] = map(Requirement, tool["optional-dependencies"]["embedded"])
    assert (through.name, through.extras) == (core["name"], {"embedded"})
    [database] = map(Requirement, core["optional-dependencies"]["embedded"])
    assert f"{database.name}{database.specifier}" == graph_client.EMBEDDED_PACKAGE

    for system, machine in [("linux", "x86_64"), ("linux", "aarch64"), ("darwin", "arm64"), ("darwin", "x86_64"),
                            ("win32", "AMD64")]:
        with monkeypatch.context() as on:
            on.setattr(sys, "platform", system)
            on.setattr(platform, "machine", lambda: machine)
            applies = cli_module._database_extra_applies()
        there = database.marker.evaluate({"sys_platform": system, "platform_machine": machine})
        assert applies == there, (system, machine)


def test_auryns_version_is_read_from_its_package_as_installed(monkeypatch):
    """The version `install` compares before and after uv is the one in the package's metadata. A
    package that is not installed (a source tree on PYTHONPATH, or a tool that is gone) has none."""
    import importlib.metadata

    try:
        installed = importlib.metadata.version("falkordb-auryn")
    except importlib.metadata.PackageNotFoundError:
        installed = None
    assert cli_module._auryn_version() == installed

    monkeypatch.setattr(cli_module, "_UV_TOOL", "no-such-package-of-auryns")
    assert cli_module._auryn_version() is None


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


@pytest.mark.skipif(os.name == "nt", reason="the stand-in interpreter is a shell script")
def test_a_command_that_cannot_be_started_ends_its_run_with_the_failed_mark(tmp_path, monkeypatch):
    """The process that runs the command writes the run's last line whatever becomes of the
    command, one that can't be started included: a reader of the log who waits for that line gets
    `failed`, after a line that says why, and no traceback.

    The interpreter is a stand-in that is gone by the time the command is to be started with it:
    it removes itself, then runs the real one."""
    stand_in = tmp_path / "python"
    stand_in.write_text(f'#!/bin/sh\nrm -- "$0"\nexec {shlex.quote(sys.executable)} "$@"\n')
    stand_in.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(stand_in))
    seen = []

    started = index_in_background(["ingest", "dir", str(tmp_path / "shop")])

    assert started.follow(60, seen.extend) == 1
    why, ended = seen
    assert why.startswith("Could not start the index: ") and str(stand_in) in why
    assert ended == f"--- {started.mark} failed (exit code 1)"
    assert "Traceback" not in index_log_path().read_text()


def _index_for_real(monkeypatch, graph) -> list:
    """Run the command `install` starts here in this process, against the test graph, with its
    output in the index log. Returns the list each run is recorded in, as (args, result)."""
    from auryn.core.deepen import daemon as deepen_daemon
    from auryn.core.graph_client import FalkorDBConfig, GraphWriter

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
    monkeypatch.setattr("auryn.cli._resolve_connection", lambda *a, **k: FalkorDBConfig())  # `sync`, the counts
    monkeypatch.setattr("auryn.cli.connect", lambda config: graph)
    monkeypatch.setattr("auryn.cli._migrate_schema_if_stale", lambda *a, **k: None)
    monkeypatch.setattr(deepen_daemon, "daemon_supported", lambda: False)  # deepen here, start no daemon
    return runs


def test_install_leaves_the_repo_indexed_and_registered_so_the_session_hook_speaks(tmp_path, monkeypatch, graph):
    """The point of it: before `install`, the SessionStart hook can only ask the agent to build the
    repo's graph (none is registered for it); after it, the hook names the graph -- in the first
    session, where an agent used to index the repo only after its first question.

    The index is the agent's own: the folder's default graph, the folder's name as the project,
    the install-wide trigger wired. `install` sums it up from its output and from the graph. A
    second install resyncs it and changes nothing. One that comes back to this database after a
    change of backend finds the graph up to date: the run then counts no file, as in a repo with
    nothing to index, and the graph says that this is not one. The one function calls into code
    outside the repo, so that the count in the summary has a node to leave out."""
    from auryn.core import hooks
    from auryn.core.project import default_graph_name

    repo = _repo(tmp_path / "shop")
    # A call into code that is not the repo's: the graph keeps a placeholder Function for `dumps`.
    (repo / "billing.py").write_text("import json\n\n\ndef charge(amount):\n    return json.dumps(amount)\n")
    _git(repo, "commit", "-q", "-a", "-m", "an outside call")
    monkeypatch.chdir(repo)
    session = json.dumps({"session_id": "s", "cwd": str(repo), "source": "startup"})
    runs = _index_for_real(monkeypatch, graph)

    assert "has no Auryn code graph yet" in session_hook.session_start(session)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    said = session_hook.session_start(session)
    assert said.startswith("[auryn] This repository has an Auryn code graph."), [ran.output for _, ran in runs]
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

    save_config(dataclasses.replace(load_config(), backend=Backend(mode="local")))  # changed, and now changed back

    result = _install("-y")

    args, up_to_date = runs[2]
    assert args == ["sync", "--deep", "inline", str(repo)] and "(0 parsed, 0 cached)" in up_to_date.output
    assert re.search(r"^Indexed shop in \d+ s: 1 function\.$", result.output, re.M), result.output
    assert _HAS_A_GRAPH in result.output


def test_a_repo_with_no_commit_yet_is_indexed(tmp_path, monkeypatch, graph):
    """A new user may run `install` right after `git init`. Python failed there, for want of a commit
    to record, so `install` said that the index had failed and took the repo off the registry again."""
    repo = tmp_path / "shop"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "billing.py").write_text("def charge(amount):\n    return amount\n")
    monkeypatch.chdir(repo)
    runs = _index_for_real(monkeypatch, graph)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    [(args, ran)] = runs
    assert args == ["ingest", "dir", str(repo.resolve())] and ran.exit_code == 0, ran.output
    assert re.search(r"^Indexed shop in \d+ s: 1 python file, 1 function\.$", result.output, re.M), result.output
    said = session_hook.session_start(json.dumps({"cwd": str(repo)}))
    assert said.startswith("[auryn] This repository has an Auryn code graph.")


@pytest.mark.parametrize("files", [
    {"notes.txt": "The shop\n"},
    {"notes.txt": "The shop\n", "mkdocs.yml": "site_name: The shop\n"},
], ids=["text files only", "text files and a YAML file that is no manifest"])
def test_a_repo_with_nothing_to_index_is_not_called_indexed(tmp_path, monkeypatch, graph, files):
    """An index of a repo of text files, or of a language Auryn doesn't know, ends well over an
    empty graph: it prints its report, registers the repo and writes to its git hooks. `install`
    says that there was nothing to index, takes both back, and proposes no question about this repo.
    The session hook would tell every session that a registered repo has a graph."""
    from auryn.core import hooks

    repo = tmp_path / "shop"
    repo.mkdir()
    for name, text in files.items():
        (repo / name).write_text(text)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    monkeypatch.chdir(repo)
    runs = _index_for_real(monkeypatch, graph)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    [(args, ran)] = runs
    assert args == ["ingest", "dir", str(repo.resolve())] and ran.exit_code == 0, ran.output
    assert "Totals: nodes +0/-0/~0, edges +0/-0/~0" in ran.output
    assert "\nResync on commit: git hooks installed (" in ran.output
    assert "\nNothing to index in shop: no files in a language Auryn can read.\n" in result.output
    assert "Resync on commit: git hooks" not in result.output
    assert load_config().repos == () and not hooks.is_installed(repo)
    assert session_hook.session_start(json.dumps({"cwd": str(repo)})) == ""
    assert ("\nOpen your agent in another repo and ask a structural question.\n"
            "If it is already open, close it and open it again.\n"
            "Another repo: run `auryn ingest dir .` in it") in result.output
    assert "Indexed shop" not in result.output and _HAS_A_GRAPH not in result.output


def test_a_repo_of_documents_alone_is_indexed(tmp_path, monkeypatch, graph):
    """Markdown is read as code is: the repo gets a graph, and stays registered."""
    repo = _repo(tmp_path / "shop")
    _git(repo, "rm", "-q", "billing.py")
    (repo / "README.md").write_text("# The shop\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "documents only")
    monkeypatch.chdir(repo)
    _index_for_real(monkeypatch, graph)

    result = _install("-y")

    assert result.exit_code == 0, result.output
    assert re.search(r"^Indexed shop in \d+ s: 1 docs file\.$", result.output, re.M), result.output
    assert [r.local_dir for r in load_config().repos] == [str(repo)]
