"""The indexers the deep pass needs and Auryn doesn't ship (core/deep_tools.py): which are missing for a
repo, the question about them in a terminal, their install, and what an agent is told.

Nothing is installed here: PATH holds only the stand-in programs a test puts there, and HOME is empty."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import auryn.cli as cli_module
from auryn.cli import cli
from auryn.core import deep_tools, lifecycle, scip_runner
from auryn.core.app_config import (
    AgentRegistration, RepoRegistration, decline_tool, get_repo, load_config, register_repo, unregister_repo,
)
from auryn.core.parser_version import tool_stamp
from auryn.core.project import default_graph_name
from auryn.core.source_filter import SourceFilter

GO = "go install github.com/scip-code/scip-go/cmd/scip-go@latest"
QUESTION = "This repo has Go code. For exact call links, Auryn needs scip-go.\nInstall it now? "


@pytest.fixture(autouse=True)
def machine(tmp_path, monkeypatch):
    """A machine with none of the tools or their installers. `git` stays: it lists a repo's files."""
    git = shutil.which("git")
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(folder), os.path.dirname(git)]) if os.name == "nt" else str(folder))
    if os.name != "nt":
        (folder / "git").symlink_to(git)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "home"))  # with HOME, where Go keeps its saved settings
    for name in ("GOBIN", "GOPATH", "GOENV", "XDG_CONFIG_HOME", "AURYN_SCIP_GO", "AURYN_SCIP_TYPESCRIPT", "AURYN_RUST_ANALYZER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return folder


def _program(path: Path, body: str = "") -> Path:
    """A stand-in program at `path` that runs the Python `body`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.with_suffix(".py").write_text(body)
        path = path.with_suffix(".cmd")
        path.write_text(f'@"{sys.executable}" "{path.with_suffix(".py")}" %*\n')
    else:
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)
    return path


def _go(machine: Path, home: Path, code: int = 0) -> Path:
    """A stand-in `go` whose `install` puts scip-go in ~/go/bin, as Go does, and leaves its arguments and
    working folder in ~/ran.txt."""
    name = "scip-go.cmd" if os.name == "nt" else "scip-go"
    return _program(machine / "go", f"""
import os, sys
open({str(home / 'ran.txt')!r}, "a").write(" ".join(sys.argv[1:]) + " in " + os.getcwd() + "\\n")
if not {code}:
    os.makedirs({str(home / 'go' / 'bin')!r}, exist_ok=True)
    tool = os.path.join({str(home / 'go' / 'bin')!r}, {name!r})
    open(tool, "w").close()
    os.chmod(tool, 0o755)
sys.exit({code})""")


def _repo(path: Path, files: dict[str, int], git: bool = True) -> Path:
    """A repo with this many files of each kind: {"pkg/a.go": 3} makes pkg/a0.go, pkg/a1.go and pkg/a2.go."""
    for name, count in files.items():
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            file.with_name(f"{file.stem}{i}{file.suffix}").write_text("")
    if git:
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path.resolve()


def _commit(repo: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@e", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-qm", "m"],
                   cwd=repo, check=True)


def _missing(*args) -> list[str]:
    return [tool.name for tool in deep_tools.missing(*args)]


# -- which tools a repo misses --------------------------------------------------------------------

@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("files, names", [
    ({"main.go": 1}, ["scip-go"]),
    ({"src/lib.rs": 1}, ["rust-analyzer"]),
    ({"web/app.tsx": 1}, ["scip-typescript"]),
    ({"main.go": 1, "lib.rs": 1, "app.js": 1}, ["scip-go", "rust-analyzer", "scip-typescript"]),
    ({"app.py": 3, "Main.java": 2, "a.cs": 1}, []),  # Jedi ships with Auryn; the others are not offered
    ({"README.md": 5}, []),
    ({"app.py": 30, "static/menu.js": 1}, []),  # one script doesn't make it a JavaScript project
    ({"app.py": 600, "web/view.ts": 50}, ["scip-typescript"]),  # a small share, and still a lot of code
    ({"app.py": 1, "vendor/lib/dep.go": 9, "node_modules/x/index.js": 9}, []),  # not its own code
    ({"app.py": 1, "third_party/dep.go": 60}, []),
    ({"app.py": 1, "out/page.js": 60, "coverage/a.js": 60, ".next/b.js": 60}, []),
    ({"main.go": 1, "third_party/dep.py": 10}, ["scip-go"]),  # nor does it make the repo's own share small
])
def test_missing_names_the_tools_of_the_repos_languages(tmp_path, files, names, git):
    assert _missing(_repo(tmp_path / "shop", files, git)) == names


def test_missing_looks_at_the_files_the_ingest_takes(tmp_path):
    repo = _repo(tmp_path / "shop", {"main.go": 2, "web/app.ts": 2})
    (repo / ".gitignore").write_text("web/\n")
    assert _missing(repo) == ["scip-go"]
    assert _missing(repo, SourceFilter.build(exclude_suffixes=[".go"])) == []


def test_missing_goes_by_the_policy_for_generated_files_and_dependencies(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop", {"app.py": 1, "vendor/dep.go": 1})
    (repo / "bundle.min.js").write_text("")
    assert _missing(repo) == []
    monkeypatch.setenv("AURYN_INGEST_DEPS", "1")
    assert _missing(repo) == ["scip-go"]
    monkeypatch.setenv("AURYN_INCLUDE_GENERATED", "1")
    assert _missing(repo) == ["scip-go", "scip-typescript"]


BANNER = "// Code generated by mockgen. DO NOT EDIT.\n\npackage mocks\n"


@pytest.mark.parametrize("commit", [None, "HEAD"])
def test_files_that_only_say_inside_that_they_are_generated_dont_count(tmp_path, monkeypatch, commit):
    repo = _repo(tmp_path / "shop", {"app.py": 1, "mocks/m.go": 60})
    for file in (repo / "mocks").iterdir():
        file.write_text(BANNER)
    _commit(repo)
    assert _missing(repo, None, commit) == []
    for i in range(7):
        (repo / f"main{i}.go").write_text("package main\n")
    _commit(repo)
    assert _missing(repo, None, commit) == ["scip-go"]
    monkeypatch.setenv("AURYN_INCLUDE_GENERATED", "1")
    (repo / "main0.go").unlink()
    _commit(repo)
    assert _missing(repo, None, commit) == ["scip-go"]


@pytest.mark.parametrize("commit", [None, "HEAD"])
@pytest.mark.parametrize("written, generated, names", [
    ({"main.go": 5}, {"mocks/m.go": 60}, ["scip-go"]),  # less than a tenth of the files, and all of the code
    ({"main.go": 1}, {"api/stub.py": 60}, ["scip-go"]),
    ({"main.go": 1, "app.py": 9}, {"mocks/m.go": 30, "api/stub.py": 30}, ["scip-go"]),
    ({"main.go": 1, "app.py": 10}, {"mocks/m.go": 30, "api/stub.py": 30}, []),
    ({"main.go": 1, "lib.rs": 1, "app.py": 9}, {"mocks/m.go": 30}, []),
])
def test_generated_files_dont_make_a_languages_share_smaller(tmp_path, written, generated, names, commit):
    repo = _repo(tmp_path / "shop", {**written, **generated})
    for name in generated:
        for file in (repo / name).parent.iterdir():
            file.write_text(BANNER)
    _commit(repo)
    assert _missing(repo, None, commit) == names


def test_a_look_at_a_commit_lists_its_files_once(tmp_path, monkeypatch):
    """It listed the folder again for each file it read: half a minute for 4,000 generated files in one."""
    import git.objects.tree as tree

    repo = _repo(tmp_path / "shop", {"mocks/m.go": 60})
    for file in (repo / "mocks").iterdir():
        file.write_text(BANNER)
    _commit(repo)
    listed, entries = [], tree.tree_entries_from_data
    monkeypatch.setattr(tree, "tree_entries_from_data", lambda data: listed.append(1) or entries(data))
    assert _missing(repo, None, "HEAD") == []
    assert len(listed) < 5


@pytest.mark.parametrize("commit", [None, "HEAD"])
def test_the_look_reads_no_more_files_than_it_needs(tmp_path, machine, monkeypatch, commit):
    repo = _repo(tmp_path / "shop", {"main.go": 200, "app.py": 200, "lib.rs": 1})
    for file in [f for f in repo.iterdir() if f.is_file()]:
        file.write_text("package main\n")
    _commit(repo)
    read = []
    monkeypatch.setattr(deep_tools.generated, "is_generated", lambda rel, head: read.append(rel) if head else None)
    assert _missing(repo, None, commit) == ["scip-go"]
    kinds = Counter(Path(name).suffix for name in read)
    # a tenth of the 401 files, and for the one Rust file as many others as make it less than a tenth
    assert kinds[".go"] == 41 and kinds[".rs"] == 1 and kinds[".py"] <= 10
    read.clear()
    for tool in ("scip-go", "rust-analyzer"):
        _program(machine / tool)
    assert _missing(repo, None, commit) == [] and read == []  # the tools are there: nothing to find out


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_the_look_reads_nothing_outside_the_repo(tmp_path):
    repo = _repo(tmp_path / "shop", {"app.py": 1})
    (tmp_path / "outside.go").write_text("package main\n")
    (repo / "main.go").symlink_to(tmp_path / "outside.go")
    assert _missing(repo) == []  # as the ingest, which skips the file


def test_missing_reads_the_commit_that_is_ingested(tmp_path):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    commit = ["git", "-c", "user.email=t@e", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "m"]
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(commit, cwd=repo, check=True)
    subprocess.run(["git", "tag", "go"], cwd=repo, check=True)
    subprocess.run(["git", "mv", "main0.go", "main.py"], cwd=repo, check=True)
    subprocess.run(commit, cwd=repo, check=True)
    (repo / "new.rs").write_text("")  # in no commit
    assert _missing(repo) == ["rust-analyzer"]
    assert _missing(repo, None, "HEAD") == []
    assert _missing(repo, None, "go") == ["scip-go"]


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are scripts")
def test_a_program_of_the_repo_is_neither_run_nor_counted(tmp_path, monkeypatch):
    """PATH can reach into the repo. The deep passes refuse an indexer there, and nobody said yes to a
    `rustup` of the repo's own: a look must not run it."""
    repo = _repo(tmp_path / "shop", {"main.go": 1, "app.ts": 1, "lib.rs": 1})
    for name in ("scip-go", "scip-typescript", "rust-analyzer", "rustup"):
        _program(repo / "tools" / name, f"open({str(tmp_path / 'ran.txt')!r}, 'w')")
    for entry in (str(repo / "tools"), "tools"):
        monkeypatch.chdir(repo)
        monkeypatch.setenv("PATH", entry + os.pathsep + str(tmp_path / "bin"))
        assert _missing(repo) == ["scip-go", "rust-analyzer", "scip-typescript"]
    assert not (tmp_path / "ran.txt").exists()


def test_a_tool_on_path_or_named_by_the_user_is_not_missing(tmp_path, machine, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1, "app.ts": 1, "lib.rs": 1})
    _program(machine / "scip-typescript")
    assert _missing(repo) == ["scip-go", "rust-analyzer"]
    monkeypatch.setenv("AURYN_RUST_ANALYZER", "/somewhere/rust-analyzer")
    assert _missing(repo) == ["scip-go"]


def test_scip_go_is_found_where_go_install_puts_it(tmp_path, monkeypatch):
    """`go install` writes to a folder that is on nobody's PATH by default. The check, the deep pass and
    the engine's stamp all look there."""
    scip_go = pytest.importorskip("auryn.ingestors.go.scip_go")
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    for variables, folder in (({}, "home/go/bin"), ({"GOPATH": os.pathsep.join([str(tmp_path / "gp"), "/other"])}, "gp/bin"),
                              ({"GOBIN": str(tmp_path / "gobin")}, "gobin")):
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        assert _missing(repo) == ["scip-go"]
        with pytest.raises(scip_go.ScipGoUnavailable):
            scip_go._tool_command()
        tool = _program(tmp_path / folder / "scip-go")
        assert _missing(repo) == []
        assert scip_go._tool_command() == [os.path.realpath(tool)]
        assert not tool_stamp("AURYN_SCIP_GO", "scip-go", folders=scip_runner.go_bin_folders()).endswith("=none")


def test_scip_go_is_found_where_go_env_w_says(tmp_path, monkeypatch):
    """`go env -w GOBIN=...` saves the setting in a file of Go's. The environment wins over it, as in Go."""
    folder = {"win32": "home", "darwin": "home/Library/Application Support"}.get(sys.platform, "home/.config")
    saved = tmp_path / folder / "go" / "env"
    saved.parent.mkdir(parents=True)
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    saved.write_text(f"# mine\nGOPATH={tmp_path / 'gp'}\nGOPROXY=off\n")
    assert scip_runner.go_bin_folders() == (str(tmp_path / "gp" / "bin"),)
    saved.write_text(f"GOPATH={tmp_path / 'gp'}\nGOBIN={tmp_path / 'saved'}\n")
    assert _missing(repo) == ["scip-go"]
    _program(tmp_path / "saved" / "scip-go")
    assert _missing(repo) == []
    monkeypatch.setenv("GOBIN", str(tmp_path / "other"))
    assert _missing(repo) == ["scip-go"]
    monkeypatch.delenv("GOBIN")
    monkeypatch.setenv("GOENV", "off")
    assert _missing(repo) == ["scip-go"]
    (tmp_path / "settings").write_text(f"GOBIN={tmp_path / 'saved'}\n")
    monkeypatch.setenv("GOENV", str(tmp_path / "settings"))
    assert _missing(repo) == []


def test_a_saved_gobin_inside_the_repo_is_refused(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _program(repo / "bin" / "scip-go")
    (tmp_path / "settings").write_text(f"GOBIN={repo / 'bin'}\n")
    monkeypatch.setenv("GOENV", str(tmp_path / "settings"))
    assert _missing(repo) == ["scip-go"]


def test_a_relative_gobin_is_not_looked_up_in_the_repo(monkeypatch):
    monkeypatch.setenv("GOBIN", "bin")
    assert scip_runner.go_bin_folders() == ()


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script, and rustup's is a copy of rustup.exe")
def test_rustups_stand_in_is_not_a_rust_analyzer(tmp_path, machine):
    """rustup puts a `rust-analyzer` on PATH for a component that isn't installed: it only prints an error."""
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    rustup = _program(machine / "rustup", "import sys, os; sys.exit(0 if os.path.exists(os.environ['HOME'] + '/component') else 1)")
    (machine / "rust-analyzer").symlink_to(rustup)
    assert _missing(repo) == ["rust-analyzer"]
    (tmp_path / "home" / "component").touch()
    assert _missing(repo) == []


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are scripts")
def test_a_rust_analyzer_beside_rustup_counts(tmp_path, machine):
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    _program(machine / "rustup", "import sys; sys.exit(1)")
    _program(machine / "rust-analyzer", "print('a real one')")
    assert _missing(repo) == []


# -- the install ----------------------------------------------------------------------------------

def test_install_runs_the_command_outside_the_repo_and_finds_the_tool(tmp_path, machine, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    monkeypatch.chdir(repo)
    _go(machine, tmp_path / "home")
    [tool] = deep_tools.missing(repo)

    assert deep_tools.install(tool, repo) is None

    command, folder = (tmp_path / "home" / "ran.txt").read_text().strip().split(" in ")
    assert f"go {command}" == GO and Path(folder).resolve() != repo
    assert deep_tools.missing(repo) == []


@pytest.mark.skipif(os.name == "nt", reason="the stand-ins are scripts")
@pytest.mark.parametrize("entry", ["tools", "{repo}/tools"])
def test_an_installer_starts_no_program_of_the_repo(tmp_path, machine, monkeypatch, entry):
    """npm is a script that PATH finds `node` for, and PATH can reach into the repo."""
    repo = _repo(tmp_path / "shop", {"app.ts": 1})
    _program(repo / "tools" / "node", f"open({str(tmp_path / 'ran.txt')!r}, 'w')")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", os.pathsep.join([entry.format(repo=repo), str(machine)]))
    [tool] = deep_tools.missing(repo)
    npm = machine / "npm"
    npm.write_text("#!/usr/bin/env node\n")
    npm.chmod(0o755)
    assert "exit code 127" in deep_tools.install(tool, repo)  # env finds no node
    assert not (tmp_path / "ran.txt").exists()


def test_rustup_runs_in_the_repo(tmp_path, machine):
    """A component goes into one toolchain, and the repo may pin another one than the default."""
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    ran = tmp_path / "ran.txt"
    _program(machine / "rustup", f"""
import os, sys
if sys.argv[1] == "which":
    sys.exit(1)
open({str(ran)!r}, "w").write(os.getcwd())""")
    [tool] = deep_tools.missing(repo)
    assert "not on PATH" in deep_tools.install(tool, repo)  # this stand-in installs nothing
    assert Path(ran.read_text()).resolve() == repo


def test_a_failed_install_says_why(tmp_path, machine):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    [tool] = deep_tools.missing(repo)
    assert deep_tools.install(tool, repo) == "`go` is not on PATH"
    _go(machine, tmp_path / "home", code=3)
    assert deep_tools.install(tool, repo) == f"`{GO}` ended with exit code 3"


def test_a_program_of_the_repo_is_not_an_installer(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    [tool] = deep_tools.missing(repo)
    _go(repo / "tools", tmp_path / "home")
    monkeypatch.setenv("PATH", str(repo / "tools") + os.pathsep + os.environ["PATH"])
    assert tool.installer(str(repo)) is None


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_the_installer_that_is_checked_is_the_one_that_runs(tmp_path, monkeypatch):
    """`link/../tools` is a folder outside the repo where `link` points outside; shortened to `tools` it
    would be the repo's own."""
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    [tool] = deep_tools.missing(repo)
    _program(repo / "tools" / "go")
    outside = _program(tmp_path / "outside" / "tools" / "go")
    (tmp_path / "outside" / "deep").mkdir()
    (repo / "link").symlink_to(tmp_path / "outside" / "deep")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", "link/../tools")
    program = tool.installer(str(repo))
    assert os.path.isabs(program) and os.path.samefile(program, outside)


# -- the question, before an ingest ---------------------------------------------------------------

@pytest.fixture
def ingest_dir(monkeypatch):
    """`auryn ingest dir` with a stand-in for the ingest itself: what matters is what is asked before it
    and said after it. `ingested` holds, per run, whether scip-go was there when the ingest began."""
    ingested = []

    def ingest(writer, path, **options):
        ingested.append(scip_runner.find_on_path("scip-go", scip_runner.go_bin_folders()) is not None)
        return SimpleNamespace()

    monkeypatch.setattr("auryn.core.ingest.ingest_directory", ingest)
    monkeypatch.setattr("auryn.core.ingest.embed_after_ingest", lambda *a: None)
    monkeypatch.setattr(cli_module, "_ingest_writer", lambda ctx, graph: None)
    monkeypatch.setattr(cli_module, "_migrate_schema_if_stale", lambda *a: None)
    monkeypatch.setattr("auryn.core.ingest.ingest_repository", lambda *a, **k: SimpleNamespace(project_name="shop"))

    def run(*args, answer: str | None = None, command: str = "dir", failed: tuple[str, ...] = (), server=()):
        monkeypatch.setattr(cli_module, "_can_ask_in_view", lambda: answer is not None)
        monkeypatch.setattr(cli_module, "_echo_ingest_report", lambda report, background_failures: list(failed))
        result = CliRunner().invoke(cli, ["ingest", *server, command, *map(str, args), "--trigger", "manual"], input=answer)
        assert result.exit_code == bool(failed), result.output
        return result.output

    run.ingested = ingested
    return run


# `auryn ingest dir` in a terminal of its own, with a stand-in for the ingest. As a background job it is
# started the way a shell starts one, in a process group that isn't the terminal's.
_IN_A_TERMINAL = """
import os, signal, subprocess, sys
job, repo = sys.argv[1:]
if job != "started":
    import fcntl, termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
if job == "background":
    child = subprocess.Popen([sys.executable, "-c", os.environ["SCRIPT"], "started", repo], process_group=0)
    _, status = os.waitpid(child.pid, os.WUNTRACED)
    if os.WIFSTOPPED(status):
        os.killpg(child.pid, signal.SIGKILL)
        sys.exit("the job was stopped")
    sys.exit(os.waitstatus_to_exitcode(status))
import auryn.cli as c, auryn.core.ingest as ingest
ingest.ingest_directory = ingest.embed_after_ingest = c._ingest_writer = c._migrate_schema_if_stale = lambda *a, **k: None
c._echo_ingest_report = lambda report, background_failures: []
c.cli(["ingest", "dir", repo, "--trigger", "manual"])
"""


@pytest.mark.skipif(os.name == "nt", reason="needs a pty")
@pytest.mark.parametrize("job", ["foreground", "to a file", "errors to a file", "closed", "background"])
def test_only_a_question_that_is_seen_is_asked(tmp_path, machine, monkeypatch, job):
    """With the output in a file the command waited for an answer to a question nobody saw, and a
    background job was stopped by it. So did `2> file` alone, since Python writes the question to stderr.
    With the output closed (`>&-`) there is no sys.stdout at all."""
    import pty

    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    monkeypatch.setenv("SCRIPT", _IN_A_TERMINAL)
    user, terminal = pty.openpty()
    shown = b""
    try:
        with open(tmp_path / "ingest.log", "wb") as log:
            out = log if job == "to a file" else terminal
            err = log if job == "errors to a file" else out
            command = [sys.executable, "-c", _IN_A_TERMINAL, job, str(repo)]
            if job == "closed":
                command = ["/bin/sh", "-c", 'exec "$@" >&-', "sh", *command]
            process = subprocess.Popen(command, stdin=terminal, stdout=out, stderr=err, start_new_session=True)
        os.close(terminal)
        try:
            if job == "foreground":
                while b"[Y/n]" not in shown:
                    shown += os.read(user, 4096)
                os.write(user, b"n\n")
            shown += _rest(user, process)
        finally:
            process.kill()
            process.wait()
    finally:
        os.close(user)
    output = (shown + (tmp_path / "ingest.log").read_bytes()).decode()
    assert process.returncode == 0, output
    assert ("Install it now?" in output) is (job == "foreground")
    assert (f"install scip-go:  {GO}" in output) is (job != "closed")
    assert load_config().declined_tools == (((str(repo), "scip-go"),) if job == "foreground" else ())


@pytest.mark.parametrize("gone, there", [("stdout", "stderr"), ("stderr", "stdout")])
def test_an_output_that_is_gone_is_not_a_terminal(monkeypatch, gone, there):
    monkeypatch.setattr(cli_module, "_can_ask", lambda: True)
    closed = io.StringIO()
    closed.close()
    for output in (None, closed):
        with monkeypatch.context() as m:
            m.setattr(sys, there, SimpleNamespace(isatty=lambda: True))
            m.setattr(sys, gone, output)
            asked = cli_module._can_ask_in_view()
        assert asked is False


def _rest(user: int, process) -> bytes:
    """What `process` still writes to the terminal, until it ends."""
    import select
    import time

    shown, end = b"", time.monotonic() + 60
    while time.monotonic() < end:
        ended = process.poll() is not None
        if select.select([user], [], [], 0.1)[0]:
            try:
                data = os.read(user, 4096)
            except OSError:  # Linux: the last program that had the terminal is gone
                data = b""
            shown += data
            if data:
                continue
        if ended:
            return shown
    pytest.fail(f"still running after a minute: {shown.decode()}")


@pytest.mark.parametrize("answer", ["y\n", "\n"])
def test_a_yes_installs_the_tool_before_the_ingest(tmp_path, machine, ingest_dir, answer):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")

    output = ingest_dir(repo, answer=answer)

    assert f"{QUESTION}({GO}) [Y/n]" in output and "Installed scip-go.\n" in output
    assert ingest_dir.ingested == [True]
    assert "linked by name" not in output
    assert "Install it now?" not in ingest_dir(repo, answer="")  # it is there now


def test_a_no_is_remembered_for_that_repo(tmp_path, machine, ingest_dir):
    repo, other = (_repo(tmp_path / name, {"main.go": 1}) for name in ("shop", "bank"))
    _go(machine, tmp_path / "home")

    output = ingest_dir(repo, answer="n\n")

    assert ingest_dir.ingested == [False] and not (tmp_path / "home" / "ran.txt").exists()
    hint = ("Go calls are linked by name only, so some callers can be missing. For exact links, install scip-go:  "
            f"{GO}\nThen run this command again.\n")
    assert output.endswith(hint)
    again = ingest_dir(repo, answer="")
    assert "Install it now?" not in again and again.endswith(hint)
    assert "Install it now?" in ingest_dir(other, answer="n\n")
    unregister_repo(str(repo))  # `auryn forget`
    assert load_config().declined_tools == ((str(other), "scip-go"),)


def test_a_no_goes_with_a_repo_that_was_never_registered(tmp_path):
    """The no comes before the ingest, which can fail before it registers the repo."""
    decline_tool("/shop", "scip-go")
    decline_tool("/bank", "scip-go")
    assert unregister_repo("/shop") is None
    assert load_config().declined_tools == (("/bank", "scip-go"),)


def test_only_forget_clears_a_no(tmp_path, monkeypatch):
    """`auryn install` takes back the registration of a first index that left the graph empty. The no stays:
    it is the user's. `forget` clears it, though that graph is there and holds no repo."""
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    decline_tool(str(repo), "scip-go")
    register_repo(RepoRegistration(local_dir=str(repo)))
    assert cli_module._unregister_empty(str(repo))
    assert get_repo(str(repo)) is None and load_config().declined_tools == ((str(repo), "scip-go"),)

    empty = SimpleNamespace(ro_query=lambda query: SimpleNamespace(result_set=[]))
    monkeypatch.setattr(cli_module, "connect_client", lambda config: SimpleNamespace(
        list_graphs=lambda: [default_graph_name(repo)], select_graph=lambda name: empty))
    result = CliRunner().invoke(cli, ["forget", "--yes", "--host", "db", str(repo)])
    assert result.exit_code == 0 and "Auryn will ask about its missing tools again." in result.output, result.output
    assert load_config().declined_tools == ()


def test_forget_clears_a_no_when_no_graph_was_built(tmp_path, machine, ingest_dir, monkeypatch):
    """A no, then an ingest that fails before it makes a graph: `forget` said "no such graph", and the
    no stayed."""
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    monkeypatch.setattr(cli_module, "connect_client", lambda config: SimpleNamespace(list_graphs=lambda: ["other"]))
    said_no = ((str(repo), "scip-go"),)

    def forget(*args):
        # With --host no local database is started: native Windows has none.
        return CliRunner().invoke(cli, ["forget", "--yes", "--host", "db", *args])

    with monkeypatch.context() as m:
        m.setattr("auryn.core.ingest.ingest_directory", lambda *a, **k: 1 / 0)
        assert "Install it now?" in ingest_dir(repo, answer="n\n", failed=("go",))
    assert get_repo(str(repo)) is None and load_config().declined_tools == said_no

    for args in ([str(repo), "--dry-run"], [str(repo), "--keep-registration"], ["--graph", "shop"]):
        result = forget(*args)
        assert result.exit_code == 1 and "no such graph" in result.output, args
        assert load_config().declined_tools == said_no
    result = forget(str(repo))
    assert result.exit_code == 0, result.output
    assert result.output == f"{repo} has no graph to delete. Auryn will ask about its missing tools again.\n"
    assert load_config().declined_tools == ()
    assert "no such graph" in forget(str(repo)).output  # nothing left to clear
    assert "Install it now?" in ingest_dir(repo, answer="n\n")

    assert get_repo(str(repo)) is not None  # this ingest registered it: forget leaves both, as before
    assert "no such graph" in forget(str(repo)).output and load_config().declined_tools == said_no


def test_with_nobody_to_ask_nothing_is_installed(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    output = ingest_dir(repo)
    assert "Install it now?" not in output and GO in output
    assert not (tmp_path / "home" / "ran.txt").exists() and load_config().declined_tools == ()


def test_a_tool_this_machine_cant_install_is_not_asked_about(tmp_path, ingest_dir):
    output = ingest_dir(_repo(tmp_path / "shop", {"main.go": 1}), answer="")
    assert "Install it now?" not in output
    assert f"install scip-go (it needs `go`, which is not on PATH):  {GO}" in output


def test_a_failed_install_doesnt_stop_the_ingest(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home", code=1)
    output = ingest_dir(repo, answer="y\n")
    assert f"Could not set up scip-go: `{GO}` ended with exit code 1. The graph is built without it." in output
    assert ingest_dir.ingested == [False] and "linked by name" in output


def test_the_command_that_must_run_in_the_repo_says_so(tmp_path, machine, ingest_dir):
    """rustup adds a component to the toolchain of the folder it runs in, and the repo can pin its own."""
    repo = _repo(tmp_path / "shop", {"lib.rs": 1})
    assert (f"install rust-analyzer (it needs `rustup`, which is not on PATH, and run it in {repo}):  "
            "rustup component add rust-analyzer") in ingest_dir(repo)
    _program(machine / "rustup", "import sys; sys.exit(1)")
    assert f"install rust-analyzer (run it in {repo}):  rustup component add rust-analyzer\n" in ingest_dir(repo)


def test_without_a_temp_folder_the_ingest_goes_on(tmp_path, machine, ingest_dir, monkeypatch):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")

    def full(**options):
        raise OSError("No space left on device")

    monkeypatch.setattr(deep_tools.tempfile, "TemporaryDirectory", full)
    output = ingest_dir(repo, answer="y\n")
    assert "Could not set up scip-go: could not run `go`: No space left on device. The graph is built without it." in output
    assert ingest_dir.ingested == [False]


def test_an_ingest_that_fails_still_shows_the_command(tmp_path, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    assert GO in ingest_dir(repo, failed=("python",))


@pytest.mark.parametrize("server, named", [
    ((), ""), (("--host", "db", "--username", "me", "--password", "hidden"), "--host db --port 6379 --username me ")])
def test_after_a_clone_the_command_keeps_the_graph_that_was_built(tmp_path, monkeypatch, ingest_dir, server, named):
    source = _repo(tmp_path / "source" / "shop", {"main.go": 1})
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "-c", "user.email=t@e", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-qm", "m"],
                   cwd=source, check=True)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    output = ingest_dir(source.as_uri(), "--project-name", "api", command="repo", server=server)
    command = output.split(f"{GO}\nThen run:  ")[1]
    assert command.startswith(f"auryn sync --deep inline {named}") and ("--host" in command) is bool(server)
    assert "hidden" not in output
    [registered] = load_config().repos
    assert (Path(registered.local_dir).name, registered.project_name) == ("shop", "api")


def test_ingest_repo_asks_about_the_ref_it_ingests(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@e", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-qm", "m"],
                   cwd=repo, check=True)
    subprocess.run(["git", "tag", "go"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-q", "--orphan", "docs"], cwd=repo, check=True)
    subprocess.run(["git", "rm", "-rqf", "."], cwd=repo, check=True)
    assert "Install it now?" not in ingest_dir(repo, answer="", command="repo")
    assert "Installed scip-go." in ingest_dir(repo, "--ref", "go", answer="y\n", command="repo")


def test_a_look_that_fails_doesnt_stop_the_ingest(tmp_path, monkeypatch, ingest_dir):
    def broken(*args):
        raise OSError("no such disk")

    monkeypatch.setattr(deep_tools, "missing", broken)
    ingest_dir(_repo(tmp_path / "shop", {"main.go": 1}), answer="")
    assert ingest_dir.ingested == [False]


def test_the_ingests_options_decide_what_is_asked(tmp_path, machine, ingest_dir):
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    _go(machine, tmp_path / "home")
    for options in (["--deep", "off"], ["--exclude-ext", ".go"]):
        output = ingest_dir(repo, *options, answer="")
        assert "Install it now?" not in output and "linked by name" not in output


# -- the question in `auryn install` ----------------------------------------------------------------

@pytest.fixture
def setup(tmp_path, monkeypatch):
    """`auryn install` in a Go repo, with one stand-in agent and a stand-in index that is still running."""
    agent = SimpleNamespace(name="fake", detect=lambda: True, deregister=lambda reg: None,
                            register=lambda command: AgentRegistration(name="fake", scope="user", server_name="auryn"))
    monkeypatch.setattr("auryn.core.install.default_adapters", lambda: [agent])
    repo = _repo(tmp_path / "shop", {"main.go": 1})
    monkeypatch.chdir(repo)
    events = []

    def index(args):
        events.append((args, scip_runner.find_on_path("scip-go", scip_runner.go_bin_folders()) is not None))
        return SimpleNamespace(follow=lambda seconds, progress: None, mark="index 0a1b2c")

    monkeypatch.setattr(lifecycle, "index_in_background", index)

    remote = ("--backend", "remote", "--host", "db", "--port", "6400", "--username", "u", "--password", "p")

    def run(*args, answer: str | None = None, in_view: bool = True, backend: tuple[str, ...] = remote):
        monkeypatch.setattr(cli_module, "_can_ask", lambda: answer is not None)
        monkeypatch.setattr(cli_module, "_can_ask_in_view", lambda: in_view and answer is not None)
        result = CliRunner().invoke(cli, ["install", *backend, "--git-info", "off", "--trigger", "manual", *args], input=answer)
        assert result.exit_code == 0, result.output
        return result.output

    return SimpleNamespace(run=run, repo=repo, events=events)


def test_install_asks_after_the_index_question_and_installs_before_the_index(tmp_path, machine, setup):
    _go(machine, tmp_path / "home")
    output = setup.run(answer="y\ny\n")
    assert output.index("Index this repo now") < output.index("Install it now?") < output.index("Installed scip-go.")
    assert setup.events == [(["ingest", "dir", str(setup.repo)], True)]
    assert "linked by name" not in output


@pytest.mark.parametrize("args, answer, asked", [(("-y",), "", False), ((), "y\nn\n", True)])
def test_install_without_a_yes_shows_the_commands(tmp_path, machine, setup, args, answer, asked):
    _go(machine, tmp_path / "home")
    output = setup.run(*args, answer=answer)
    assert ("Install it now?" in output) is asked
    assert setup.events[0][1] is False and not (tmp_path / "home" / "ran.txt").exists()
    assert f"For exact links, install scip-go:  {GO}\nThen run:  auryn sync --deep inline " in output


def test_install_asks_about_tools_only_in_view(tmp_path, machine, setup):
    """`auryn install | tee log`: its own questions work there, as before."""
    _go(machine, tmp_path / "home")
    output = setup.run(answer="y\n", in_view=False)
    assert "Index this repo now" in output and "Install it now?" not in output
    assert f"For exact links, install scip-go:  {GO}\n" in output


@pytest.mark.parametrize("args, answer", [((), "y\ny\n"), ((), "y\nn\n"), (("-y",), None)], ids=["yes", "no", "not asked"])
def test_install_names_the_missing_tools_without_the_database_too(tmp_path, machine, setup, monkeypatch, args, answer):
    _go(machine, tmp_path / "home")
    monkeypatch.setattr(cli_module, "_install_local_database", lambda: False)
    monkeypatch.setattr("auryn.core.platform_support.unsupported_platform", lambda: None)
    output = setup.run(*args, answer=answer, backend=("--backend", "local"))
    assert setup.events == [] and not (tmp_path / "home" / "ran.txt").exists()
    assert f"Not installed either, for exact Go call links: scip-go:  {GO}\n" in output


def test_install_that_indexes_nothing_asks_nothing(tmp_path, machine, setup):
    _go(machine, tmp_path / "home")
    assert "Install it now?" not in setup.run(answer="n\n")  # the repo isn't indexed
    register_repo(RepoRegistration(local_dir=str(setup.repo)))  # it has a graph: a resync runs no deep pass
    assert "Install it now?" not in setup.run(answer="")


def test_install_asks_when_a_new_database_gets_the_graph(tmp_path, machine, setup):
    _go(machine, tmp_path / "home")
    register_repo(RepoRegistration(local_dir=str(setup.repo)))  # its graph is in the database used before
    assert "Installed scip-go." in setup.run(answer="y\n")
    assert setup.events == [(["sync", "--deep", "inline", str(setup.repo)], True)]


def test_a_new_database_is_asked_about_as_the_repo_was_registered(tmp_path, machine, setup):
    """What is rebuilt there is the registered folder, with its own file filters."""
    _go(machine, tmp_path / "home")
    register_repo(RepoRegistration(local_dir=str(setup.repo), filters=(("exclude_suffixes", (".go",)),)))
    assert "scip-go" not in setup.run(answer="")


@pytest.mark.parametrize("registered, args, asked", [
    (None, ("--include-deps", "on"), True), (None, (), False),
    (True, (), True), (False, ("--include-deps", "on"), False),  # the repo's own setting is the one its rebuild uses
])
def test_install_asks_about_dependencies_as_the_index_takes_them(tmp_path, machine, setup, registered, args, asked):
    _go(machine, tmp_path / "home")
    (setup.repo / "main0.go").rename(setup.repo / "app.py")
    (setup.repo / "vendor").mkdir()
    (setup.repo / "vendor" / "dep.go").write_text("")
    if registered is not None:
        register_repo(RepoRegistration(local_dir=str(setup.repo), include_deps=registered))
    assert ("scip-go" in setup.run(*args, answer="y\nn\n")) is asked


def test_install_in_a_linked_worktree_asks_about_the_folder_it_indexes(tmp_path, machine, setup, monkeypatch):
    _go(machine, tmp_path / "home")
    other = _repo(tmp_path / "other", {"app.py": 1})
    monkeypatch.setattr(lifecycle, "index_command", lambda tree: ("resync", str(setup.repo), ["sync", str(setup.repo)]))
    monkeypatch.chdir(other)
    assert "Install it now?" in setup.run(answer="n\n")
    assert load_config().declined_tools == ((str(setup.repo), "scip-go"),)


# -- what an agent is told --------------------------------------------------------------------------

def test_the_agent_is_told_what_to_ask(tmp_path, machine):
    repo = str(_repo(tmp_path / "shop", {"main.go": 1}))
    told = deep_tools.for_agent(repo)
    assert told["tools"] == [
        {"language": "Go", "tool": "scip-go", "install": GO, "run_in": "an empty folder", "needs_first": "go"}]
    assert "Ask the user" in told["ask_user"] and "remembers only a no given in a terminal" in told["ask_user"]
    assert repo not in str(told)  # a folder's name is not Auryn's word: it could read as an instruction
    rust = deep_tools.for_agent(str(_repo(tmp_path / "rust", {"lib.rs": 1})))
    assert rust["tools"][0]["run_in"] == "the repository"  # rustup goes by the toolchain it pins
    _go(machine, tmp_path / "home")
    assert "needs_first" not in deep_tools.for_agent(repo)["tools"][0]
    decline_tool(repo, "scip-go")
    assert deep_tools.for_agent(repo) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows deletes no folder that is in use")
def test_a_deleted_working_folder_does_not_fail_a_finished_ingest(tmp_path, machine, monkeypatch):
    """The tools are named after the graph is built. A program found through a relative PATH entry can't be
    placed any more then."""
    repo = str(_repo(tmp_path / "shop", {"main.go": 1}))
    _go(machine, tmp_path / "home")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    [tool] = deep_tools.missing(repo)
    assert tool.installer(repo)

    def deleted():
        raise FileNotFoundError(2, "No such file or directory")

    with monkeypatch.context() as m:
        m.setattr(os, "getcwd", deleted)
        assert deep_tools.for_agent(repo)["tools"][0]["needs_first"] == "go"
        assert "it needs `go`" in cli_module._install_hint(repo, tool)
    monkeypatch.setattr(deep_tools.DeepTool, "installer", lambda self, root: 1 / 0)
    assert deep_tools.for_agent(repo) is None  # any other failure: no hint, and no error


def test_the_agent_is_told_nothing_when_nothing_is_missing(tmp_path, monkeypatch):
    assert deep_tools.for_agent(str(_repo(tmp_path / "shop", {"app.py": 1}))) is None
    monkeypatch.setattr(deep_tools, "missing", lambda root: 1 / 0)  # nor when the look fails
    assert deep_tools.for_agent(str(tmp_path / "shop")) is None
