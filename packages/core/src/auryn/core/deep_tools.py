"""The indexers a deep pass needs and Auryn doesn't ship: which of them a repo needs and this machine
lacks, and how each is installed. Without its indexer a language keeps the fast pass, which links calls
by name. So whoever builds a graph offers to install what is missing: `auryn ingest` and `auryn install`
ask in the terminal before they build it (cli._offer_deep_tools), and MCP `index_repository` tells the
agent, which asks in the chat (`for_agent`).

Only Go, Rust and TypeScript/JavaScript are here: their indexer is one command of a package manager their
developers have. Java's, C++'s and Lean's run the project's own build, so they stay an explicit opt-in
(AURYN_SCIP_JAVA, AURYN_SCIP_CLANG, AURYN_LEAN_LAKE), and C#'s is the .NET SDK, a large install of its own.

The core holds this list, as it holds plugins.PLUGIN_PACKAGES, because the question comes before the
ingest, and a first ingest is what installs the language's plugin.

SECURITY: the commands are constants. Nothing of the indexed repo goes into them, a program inside the
repo is never run as their installer, and none runs without a yes from the user."""

from __future__ import annotations

import filecmp
import functools
import logging
import math
import os
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path, PurePosixPath

import git

from auryn.core import generated, plugins
from auryn.core.dep_policy import effective_excluded_dirs
from auryn.core.git_source import refuse_option_like
from auryn.core.local_source import LocalDirectorySource, WorkingTreeSource
from auryn.core.scip_runner import find_on_path, go_bin_folders, is_inside
from auryn.core.source_filter import SourceFilter

logger = logging.getLogger("auryn.ingest")


@dataclass(frozen=True)
class DeepTool:
    """An indexer, and the command that installs it."""

    name: str
    language: str  # as the user is told it
    package: str  # the catalog plugin whose files it reads (plugins.PLUGIN_PACKAGES)
    install: tuple[str, ...]
    found: Callable[[str], bool]  # whether a deep pass over the repo at this path finds it
    in_repo: bool = False  # whether the install must run in the repo

    @property
    def command(self) -> str:
        """The install command, for the user's shell."""
        return plugins._shell_command(list(self.install))

    def installer(self, root: str) -> str | None:
        """The program that installs it, or None when this machine has none."""
        return _program(self.install[0], root)


def _program(which: str, root: str, folders: tuple[str, ...] = ()) -> str | None:
    """The absolute path of the program `which` (see find_on_path), or None: also when it is inside the repo
    at `root`, as the deep passes refuse one there. A relative PATH entry is only anchored, not normalized:
    `..` after a symlink keeps its meaning, so the path that is checked is the one that runs."""
    found = find_on_path(which, folders)
    if found and not os.path.isabs(found):
        try:
            found = os.path.join(os.getcwd(), found)
        except OSError:  # the working folder was deleted: what is relative to it can't be placed
            return None
    return found if found and not is_inside(found, root) else None


def _path_outside(root: str) -> str:
    """PATH without the folders inside the repo at `root`: an installer looks there for the programs it
    starts (npm for `node`), and a yes to the installer is none to a program of the repo's."""
    folders = (os.path.join(os.getcwd(), folder) for folder in os.environ.get("PATH", "").split(os.pathsep))
    return os.pathsep.join(folder for folder in folders if not is_inside(folder, root))


def _has_scip_go(root: str) -> bool:
    return bool(os.environ.get("AURYN_SCIP_GO") or _program("scip-go", root, go_bin_folders()))


def _has_scip_typescript(root: str) -> bool:
    return bool(os.environ.get("AURYN_SCIP_TYPESCRIPT") or _program("scip-typescript", root))


def _has_rust_analyzer(root: str) -> bool:
    """As the Rust deep pass finds it (rust_analyzer._tool_command), except that rustup's stand-in for a
    component that isn't installed doesn't count: it is on PATH, and it only prints an error."""
    if os.environ.get("AURYN_RUST_ANALYZER"):
        return True
    rustup = _program("rustup", root)
    if rustup:
        # In the repo: it may pin a toolchain, and a look must not download that one. No stdin: an MCP
        # server's is its client.
        try:
            got = subprocess.run([rustup, "which", "rust-analyzer"], cwd=root, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=30, check=False,
                                 env={**os.environ, "RUSTUP_AUTO_INSTALL": "0"})
            if got.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    found = _program("rust-analyzer", root)
    return bool(found) and not (rustup and filecmp.cmp(found, rustup, shallow=False))


TOOLS = (
    DeepTool("scip-go", "Go", "auryn-go",
             ("go", "install", "github.com/scip-code/scip-go/cmd/scip-go@latest"), _has_scip_go),
    # in the repo: rustup adds a component to one toolchain, and the deep pass uses the one the repo pins
    DeepTool("rust-analyzer", "Rust", "auryn-rust",
             ("rustup", "component", "add", "rust-analyzer"), _has_rust_analyzer, in_repo=True),
    DeepTool("scip-typescript", "TypeScript/JavaScript", "auryn-typescript",
             ("npm", "install", "-g", "@sourcegraph/scip-typescript"), _has_scip_typescript),
)

_NOT_ITS_CODE = frozenset({"node_modules", "vendor", "dist", "build", "target", "testdata"})
_BUILT_JAVASCRIPT = frozenset({"out", "coverage", ".next", ".nuxt", ".svelte-kit"})  # as auryn-typescript skips

_ONE_IN = 10
_MIN_FILES = 50
"""A language is worth a question when it is one in ten of the repo's code files, or this many of them:
a Python project with one script for its web page is not asked about a TypeScript indexer."""


def missing(root: str | Path, file_filter: SourceFilter | None = None, commit: str | None = None) -> list[DeepTool]:
    """The tools a deep pass over the repo at `root` needs and won't find. It goes by the names of the files
    an ingest with `file_filter` would take, those of `commit` when the ingest is of one and not of the
    folder. Only for a language whose tool is missing it reads the start of some files (see _is_enough). An
    indexer the user points Auryn at by an environment variable is theirs to set up, so it is never
    missing here."""
    root = str(Path(root).expanduser().resolve())
    file_filter = file_filter or SourceFilter()
    skipped = effective_excluded_dirs(_NOT_ITS_CODE)
    detect_generated = generated.detection_enabled()
    files: defaultdict[str, list[str]] = defaultdict(list)
    with _source(root, file_filter, commit) as (names, head):
        for rel in names:
            package = plugins.PLUGIN_PACKAGES.get(PurePosixPath(rel).suffix)
            folders = rel.split("/")[:-1]
            if not package or skipped.intersection(folders) or not file_filter.allows(rel):
                continue
            if package == "auryn-typescript" and _BUILT_JAVASCRIPT.intersection(folders):
                continue
            if detect_generated and generated.is_generated(rel, b""):  # by its name alone
                continue
            files[package].append(rel)

        @functools.cache
        def written(rel: str) -> bool:
            """Whether the file is not generated, going by its first lines too, as the ingest does."""
            if not detect_generated:
                return True
            start = head(rel)
            return start is not None and generated.is_generated(rel, start) is None

        return [tool for tool in TOOLS
                if files[tool.package] and not tool.found(root) and _is_enough(files, tool.package, written)]


def _is_enough(files: dict[str, list[str]], package: str, written: Callable[[str], bool]) -> bool:
    """Whether the repo has enough files of `package` for a question (_ONE_IN, _MIN_FILES). Only `written`
    files count, for the package and for the whole: five Go files beside sixty generated ones are all the
    code there is. It looks into no more files than that takes: the package's own first, and others only
    while they could still be too many."""
    own, others = files[package], [rel for name, names in files.items() if name != package for rel in names]
    needed = min(_MIN_FILES, math.ceil((len(own) + len(others)) / _ONE_IN))  # enough even if none is generated
    found = _count(own, written, needed)
    if found == needed:
        return True
    room = found * _ONE_IN - found
    return found > 0 and _count(others, written, room + 1) <= room


def _count(names: list[str], written: Callable[[str], bool], enough: int) -> int:
    """How many of the files `names` are `written`, counted no further than `enough`."""
    return sum(1 for _ in islice(filter(written, names), enough))


@contextmanager
def _source(root: str, file_filter: SourceFilter,
            commit: str | None) -> Iterator[tuple[Iterable[str], Callable[[str], bytes | None]]]:
    """The names of the repo's files, in `commit` if given, and what reads the first bytes of one: None for
    a file that can't be read, or that a symlink puts outside the repo. The ingest doesn't take it either."""
    if commit is None:
        source = (WorkingTreeSource if WorkingTreeSource.is_git_worktree(root) else LocalDirectorySource)(root, file_filter)

        def head(rel: str) -> bytes | None:
            path = os.path.join(root, rel)
            try:
                if is_inside(path, root):
                    with open(path, "rb") as file:
                        return file.read(generated.HEAD_BYTES)
            except OSError:
                pass
            return None

        yield [path.relative_to(root).as_posix() for path in source._iter_candidate_files()], head
        return
    refuse_option_like(commit)
    with git.Repo(root) as repo:
        # The ids come with the names: looking a file up by its name (`tree / name`) parses the listing
        # of its folder each time.
        blobs = {}
        for entry in repo.git.ls_tree("-r", "-z", commit).split("\0"):
            about, _, name = entry.partition("\t")  # "<mode> <type> <id>", a tab and the name
            if " blob " in about:  # a submodule's folder can be called `three.js`
                blobs[name] = about.split()[2]
        yield blobs, lambda rel: repo.odb.stream(bytes.fromhex(blobs[rel])).read(generated.HEAD_BYTES)


def install(tool: DeepTool, root: str | Path) -> str | None:
    """Install `tool` for the repo at `root`, with its installer's output shown to the user. Returns why
    the deep pass still can't use it, or None when it can."""
    root = str(root)
    program = tool.installer(root)
    if program is None:
        return f"`{tool.install[0]}` is not on PATH"
    try:
        # Not in the repo, whose own settings could change what is installed.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty:
            code = subprocess.run([program, *tool.install[1:]], cwd=root if tool.in_repo else empty, check=False,
                                  env={**os.environ, "PATH": _path_outside(root)}).returncode
    except OSError as e:
        return f"could not run `{tool.install[0]}`: {e}"
    if code:
        return f"`{tool.command}` ended with exit code {code}"
    return None if tool.found(root) else "it was installed, but its folder is not on PATH"


def for_agent(root: str) -> dict | None:
    """What an agent that just indexed the repo at `root` is told about the tools the deep pass misses there:
    None when it misses none, the user said no to them in a terminal, or the look failed."""
    from auryn.core.app_config import load_config

    try:
        declined = load_config().declined_tools
        listed = []
        for tool in missing(root):
            if (root, tool.name) in declined:
                continue
            entry = {"language": tool.language, "tool": tool.name, "install": tool.command,
                     "run_in": "the repository" if tool.in_repo else "an empty folder"}  # as `install` does
            if tool.installer(root) is None:
                entry["needs_first"] = tool.install[0]
            listed.append(entry)
    except Exception:  # noqa: BLE001 -- the graph is built: a hint must not turn that into an error
        logger.debug("could not look for the deep pass's tools", exc_info=True)
        return None
    if not listed:
        return None
    return {
        "ask_user": ("Calls in these languages are linked by name only, so some callers can be missing. Ask the user "
                     "whether to install these tools for exact links, and install nothing without a yes. After a yes, "
                     "run each `install` command in the folder its `run_in` says, and call index_repository again. "
                     "After a no, go on: the graph works as it is. Auryn itself remembers only a no given in a "
                     "terminal, so don't ask again in this conversation."),
        "tools": listed,
    }
