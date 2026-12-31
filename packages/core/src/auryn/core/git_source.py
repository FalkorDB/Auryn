"""Read-only access to a git repository's content, sourced entirely from a bare
local clone -- no working tree is ever materialized. Moving between any two
commits/branches is therefore the same operation (there's no working-tree state to
reconcile), which is what makes the sync mechanism in
ingestors/csharp/git_sync.py correct regardless of direction.

Every behavior here was confirmed empirically against a real local repo before
being relied on (this project's established practice of verifying third-party/
tool behavior rather than assuming it -- see e.g. the tree-sitter-c-sharp field-name
quirks documented in ingestors/csharp/file_parser.py). In particular:
- `git clone --bare` does NOT set up a `remote.origin.fetch` refspec the way a
  normal clone does, so a plain `fetch()` afterwards updates nothing under
  refs/heads/* (only FETCH_HEAD, a one-off ref). The refspec has to be set
  explicitly, and only *after* the initial clone completes -- setting it up front
  conflicts with bare clone's own ref-copying and the clone fails outright with
  "multiple updates for ref ... not allowed".
- The bare clone's own `HEAD` only reflects the remote's default branch as of
  clone time and never updates on fetch, even if the remote's actual default
  branch changes later. Resolving "the default branch" has to go straight to the
  remote via `git ls-remote --symref <uri> HEAD`, not the local clone's HEAD.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import subprocess
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import git
from auryn.core import generated, remote_guard
from auryn.core.dep_policy import effective_excluded_dirs
from auryn.core.local_source import log_skipped_generated
from auryn.core.source_filter import (
    SourceFilter,
    is_storable_path,
    log_skipped_unstorable,
)

logger = logging.getLogger(__name__)

_FETCH_REFSPEC = "+refs/heads/*:refs/heads/*"

DEFAULT_CACHE_ROOT = Path.home() / ".cache" / "auryn"


class UnknownRefError(ValueError):
    """A ref (branch, tag, sha) that matches nothing in the repository: the caller's input, not a fault."""


def cache_home() -> Path:
    """Root for all on-disk caches -- git clones (`repos/`) and the per-language parse caches. An
    explicit `cache_root` always wins; otherwise `$AURYN_CACHE_HOME`, else `~/.cache/auryn`. Resolved
    at CALL time (not import), so a parallel test worker -- or a daemon running concurrent ingests --
    can point its cache at an isolated directory via the env var with no import-order race, instead of
    several processes writing the one shared `~/.cache/auryn`."""
    env = os.environ.get("AURYN_CACHE_HOME")
    return Path(env) if env else DEFAULT_CACHE_ROOT


@functools.cache
def parser_tag(grammar: str) -> str:
    """The installed versions of a tree-sitter grammar and of the tree-sitter runtime, for a parse
    cache's folder name: a parse is only as good as the parser that made it, and another version of
    either can shape the same file differently. A distribution that isn't installed adds nothing."""
    from importlib.metadata import PackageNotFoundError, version

    tag = ""
    for prefix, dist in (("ts", grammar), ("rt", "tree-sitter")):
        try:
            tag += f"-{prefix}{version(dist)}"
        except PackageNotFoundError:
            pass
    return tag


def refuse_option_like(rev: str) -> None:
    """Refuse a revision git would read as an option -- `--output=<file>` makes `git diff`
    overwrite that file -- with the error git raises for any other bad revision. Checked here
    rather than with git's `--end-of-options`: that flag only exists from git 2.24, and this has
    to hold with whatever git is installed."""
    if rev.startswith("-"):
        raise git.GitCommandError(("git", "diff", rev), 129, f"fatal: bad revision '{rev}'")


def parse_name_status(out: str, suffix: str, exclude: Callable[[str], bool] | None = None) -> dict:
    """Parse `git diff -M --name-status -z` output into {modified, added, deleted, renamed} of
    `suffix` paths -- shared by GitRepoCache (commit-to-commit) and the working-tree source
    (worktree-vs-base). A rename crossing the suffix boundary degrades to add/delete of the
    matching side.

    `-z` because without it git C-quotes any path with a non-ASCII byte under the default
    core.quotePath (`café.ts` -> `"caf\\303\\251.ts"`), which then failed the suffix match: such
    files silently dropped out of every incremental change set. With `-z` paths come raw, NUL-
    separated: `STATUS\\0path\\0`, or `STATUS\\0old\\0new\\0` for a rename/copy. A path that can't be
    stored (a non-UTF-8 name, which the full listing skips too: see is_storable_path) is then left
    out here as well -- it would otherwise reach graph queries as an id the client can't encode.
    A path for which `exclude` returns True is left out the same way (a source's never-listed paths),
    so a rename out of or into such a path degrades to an add or a delete."""
    modified: list[str] = []
    added: list[str] = []
    deleted: list[str] = []
    renamed: list[tuple[str, str]] = []

    def keep(p: str) -> bool:
        return p.endswith(suffix) and is_storable_path(p) and not (exclude and exclude(p))

    tokens = out.split("\0")
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:  # trailing separator (or blank output)
            i += 1
            continue
        code = status[0]
        if code in ("R", "C"):
            old_p, new_p = (tokens[i + 1:i + 3] + ["", ""])[:2]
            i += 3
            if code == "R" and keep(old_p) and keep(new_p):
                renamed.append((old_p, new_p))
            elif code == "R" and keep(old_p):
                deleted.append(old_p)
            elif keep(new_p):  # a copy only adds its destination
                added.append(new_p)
            continue
        path = tokens[i + 1] if i + 1 < len(tokens) else ""
        i += 2
        if not keep(path):
            continue
        if code == "A":
            added.append(path)
        elif code == "D":
            deleted.append(path)
        else:  # M, T (type change) -> re-process content
            modified.append(path)
    return {"modified": modified, "added": added, "deleted": deleted, "renamed": renamed}


def repos_cache_dir(cache_root: Path | None = None) -> Path:
    """Where GitRepoCache's bare clones live -- shared by every git-based ingestor
    and by the viewer's read-only git-refs endpoint, so they all ever maintain only
    one local clone per repo, not one apiece. Lives here (next to GitRepoCache)
    rather than in any one ingestor so nothing in core has to import an ingestor to
    find it."""
    return (cache_root or cache_home()) / "repos"


def clean_git_env() -> dict:
    """The environment with Git's location overrides removed, so a `git` subprocess honors the repository
    and work tree it is given instead of an inherited GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE /
    GIT_OBJECT_DIRECTORY / GIT_COMMON_DIR / GIT_NAMESPACE -- all set inside a git hook, one of Auryn's
    triggers."""
    env = dict(os.environ)
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_COMMON_DIR", "GIT_NAMESPACE"):
        env.pop(var, None)
    return env


def local_repo_root(repo_uri: str) -> Path | None:
    """The repository at local path `repo_uri` (its top folder, or a bare repository's own), or
    None when `repo_uri` is a URL or a folder that isn't the top of a repository."""
    if not os.path.isdir(repo_uri):
        return None
    try:
        repo = git.Repo(repo_uri)  # no parent search: a subfolder is not the repository
    except (git.InvalidGitRepositoryError, git.NoSuchPathError):
        return None
    return Path(os.path.realpath(repo.working_tree_dir or repo.git_dir))


_HEX_OID_CHARS = frozenset("0123456789abcdefABCDEF")


def _close_cat_file_process(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


class _CatFileReader:
    """Persistent `git cat-file --batch` reader supporting both SHA-1 and SHA-256 object IDs."""

    def __init__(self, repo_path: Path) -> None:
        self._proc = subprocess.Popen(
            ["git", "-C", str(repo_path), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=clean_git_env(),
        )
        self._finalizer = weakref.finalize(self, _close_cat_file_process, self._proc)

    def read(self, sha: str, max_bytes: int | None = None) -> bytes:
        if not sha or any(ch not in _HEX_OID_CHARS for ch in sha):
            raise ValueError(f"Invalid git object id: {sha!r}")
        if self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("cat-file reader pipes are unavailable")
        self._proc.stdin.write(f"{sha}\n".encode("ascii"))
        self._proc.stdin.flush()
        header = self._proc.stdout.readline()
        if not header or header.endswith(b" missing\n"):
            raise KeyError(sha)
        parts = header.decode("ascii").split(" ", 2)
        if len(parts) != 3:
            raise ValueError(f"Failed to parse cat-file header: {header!r}")
        size = int(parts[2])
        if max_bytes is not None and size > max_bytes:
            data = self._read_exact(max_bytes)
            remaining = size - max_bytes
            while remaining > 0:
                chunk = self._proc.stdout.read(min(remaining, 65536))
                if not chunk:
                    raise EOFError(f"Unexpected EOF reading git object {sha}")
                remaining -= len(chunk)
        else:
            data = self._read_exact(size)
        self._read_exact(1)  # trailing LF emitted by cat-file --batch
        return data

    def _read_exact(self, count: int) -> bytes:
        assert self._proc.stdout is not None
        chunks: list[bytes] = []
        remaining = count
        while remaining > 0:
            chunk = self._proc.stdout.read(remaining)
            if not chunk:
                raise EOFError("Unexpected EOF from git cat-file --batch")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def close(self) -> None:
        self._finalizer()


class GitRepoCache:
    """Reads a repository's commits: a local repository in place, from its own object store (a CI
    checkout, a developer's clone -- no copy to keep in step); anything else through a bare local
    clone, cached under a path derived from the URI itself (so no separate uri-to-path mapping
    needs to be persisted anywhere)."""

    def __init__(self, repo_uri: str, cache_root: Path, file_filter: SourceFilter | None = None) -> None:
        local = local_repo_root(repo_uri)
        self._local = local is not None
        if local is not None:
            self._repo_uri = str(local)
            self._path = local
        else:
            # A local path keys the cache by where it really is: "." (or a relative path) names a
            # different folder from each working directory, and two must not share a clone.
            if os.path.isdir(repo_uri):
                repo_uri = os.path.realpath(repo_uri)
            self._repo_uri = repo_uri
            self._path = Path(cache_root) / hashlib.sha256(repo_uri.encode()).hexdigest()
        self._filter = file_filter or SourceFilter()
        self._blob_cache: dict[str, list[tuple[str, str]]] = {}  # sha -> all allowed (path, blob_sha)

    def fetch(self) -> None:
        """Clones (first time) or fetches (otherwise) into the local bare cache. A local repository
        is read in place: nothing to fetch."""
        if self._local:
            return
        if self._path.exists():
            # checked before every network operation: the URL the cached clone's origin really holds
            env = remote_guard.git_env(self._repo_uri, str(self._path), remote="origin")
            repo = git.Repo(str(self._path))
            with repo.git.custom_environment(**env):
                repo.remotes.origin.fetch()
            return

        env = remote_guard.git_env(self._repo_uri)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        repo = git.Repo.clone_from(self._repo_uri, str(self._path), bare=True, env=env or None)
        with repo.config_writer() as cw:
            cw.set_value('remote "origin"', "fetch", _FETCH_REFSPEC)

    def default_ref(self) -> str:
        """The remote's *current* default branch name -- queried live via
        ls-remote rather than the local clone's own HEAD, which only reflects the
        default branch as of whenever this repo was first cloned (see module
        docstring)."""
        repo = git.Repo(str(self._path))
        if self._local:  # read in place: no transport (git's insteadOf rules apply to local paths too)
            return repo.git.symbolic_ref("--short", "HEAD")
        env = remote_guard.git_env(self._repo_uri, str(self._path))
        with repo.git.custom_environment(**env):
            output = repo.git.ls_remote("--symref", self._repo_uri, "HEAD")
        symref_line = next(line for line in output.splitlines() if line.startswith("ref:"))
        ref = symref_line.split()[1]
        return ref.removeprefix("refs/heads/")

    def resolve_ref(self, ref: str | None) -> str:
        """Resolves a branch name, tag, or raw sha to a full commit sha.
        `ref=None` resolves the remote's current default branch. Raises
        ValueError (not GitPython's own BadName) for an unresolvable ref, so
        callers (the CLI, the viewer) don't need to know GitPython's exception
        types to handle "the user typed a ref that doesn't exist" gracefully."""
        # a local repository: what is checked out -- also a detached HEAD (a CI checkout), which has
        # no default branch to name
        target = ref or ("HEAD" if self._local else self.default_ref())
        try:
            refuse_option_like(target)
        except git.GitCommandError as e:
            raise UnknownRefError(f"{target!r} does not match any branch, tag, or commit in this repository") from e
        run = subprocess.run(
            ["git", "-C", str(self._path), "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"],
            env=clean_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        sha = run.stdout.strip()
        stderr = run.stderr.strip()
        if (run.returncode == 0 and not sha) or (
            run.returncode == 1 and (not stderr or "expected commit type" in stderr)
        ):
            raise UnknownRefError(f"{target!r} does not match any branch, tag, or commit in this repository")
        if run.returncode != 0:
            detail = stderr or f"exit status {run.returncode}"
            raise RuntimeError(f"git rev-parse failed for {target!r}: {detail}")
        return sha

    def list_refs(self) -> dict:
        """Every branch and tag currently on the remote, plus which branch is the
        remote's current default -- fetches first, so this reflects what's
        actually on the remote right now (e.g. a branch pushed five minutes ago),
        not just whatever this cache last had. Each list is newest-commit-first."""
        self.fetch()

        def by_recency(ref_prefix: str) -> list[str]:
            cmd = [
                "git", "-C", str(self._path), "for-each-ref",
                "--format=%(refname)\t%(*committerdate:unix)\t%(committerdate:unix)",
                ref_prefix,
            ]
            run = subprocess.run(cmd, env=clean_git_env(), capture_output=True, check=False)
            if run.returncode != 0:
                raise git.GitCommandError(cmd, run.returncode, run.stderr.decode("utf-8", "replace"), "")
            strip = f"{ref_prefix}/"
            rows: list[tuple[str, str]] = []
            for line in run.stdout.split(b"\n"):  # (only LF: a name may hold U+2028, never LF or TAB)
                if not line:
                    continue
                # a name that isn't UTF-8 kept as its bytes (surrogateescape), so resolve_ref finds it
                refname, peeled, direct = line.decode("utf-8", "surrogateescape").split("\t", 2)
                # An annotated tag has no committer date of its own: its commit's (`*`, one level
                # peeled). A tag of a tag peels further only in `git log` (older git stops `*` at one level).
                rows.append((refname, peeled or direct))
            late = self._commit_times([r for r, stamp in rows if not stamp])
            items = [(int(stamp or late.get(r) or "0"), r.removeprefix(strip)) for r, stamp in rows]
            items.sort(key=lambda item: item[0], reverse=True)
            return [name for _stamp, name in items]

        return {
            "branches": by_recency("refs/heads"),
            "tags": by_recency("refs/tags"),
            "default_branch": self.default_ref(),
        }

    def _commit_times(self, refnames: list[str]) -> dict[str, str]:
        """{refname: committer time} of the commit each full `refs/...` name leads to, through any
        number of tags -- one `git cat-file` for them all; a name leading to no commit (a tag of a
        tree) is left out."""
        if not refnames:
            return {}
        run = subprocess.run(["git", "-C", str(self._path), "cat-file", "--batch"], env=clean_git_env(),
                             input=b"".join(f"{r}^{{commit}}\n".encode("utf-8", "surrogateescape") for r in refnames),
                             capture_output=True, check=False)
        out, data, at = {}, run.stdout, 0
        for r in refnames:  # one answer each, in order: "<oid> commit <size>\n<body>\n", or "<name> missing\n"
            end = data.find(b"\n", at)
            if end < 0:
                break
            header = data[at:end].split(b" ")
            at = end + 1
            if len(header) != 3 or not header[2].isdigit():
                continue
            body = data[at:at + int(header[2])]
            at += int(header[2]) + 1
            for line in body.split(b"\n"):
                if not line:  # the headers end
                    break
                if line.startswith(b"committer "):
                    parts = line.rsplit(b" ", 2)
                    if len(parts) == 3 and parts[1].isdigit():
                        out[r] = parts[1].decode()
        return out

    def _all_files(self, sha: str) -> list[tuple[str, str]]:
        """Every allowed (path, blob_sha) at `sha`, computed by ONE tree traversal and cached.
        The whole tree walk (+ user filter + the generated/vendored head-read) is suffix- and
        excluded-dir-independent, so it's done once per sha rather than once per language-suffix --
        list_files() below is then a cheap in-memory filter. This is the difference between a
        commit resync spending ~1.3s re-walking the tree ~45× (once per registered language's
        suffixes) and doing it once.

        INVALIDATION: the cache key is a resolved COMMIT SHA, which is content-addressed and
        immutable -- a file add/delete/rename/edit is a different commit and therefore a different
        sha, i.e. a cache miss and a fresh traversal. So there is nothing to invalidate; there is no
        path where a given sha's tree can change under a cached entry. (Callers always pass a
        resolved sha, never a mutable ref/branch -- the ingest resolves the ref up front -- which is
        what makes this safe; do not key this by a branch name.)"""
        cached = self._blob_cache.get(sha)
        if cached is not None:
            return cached
        refuse_option_like(sha)
        cmd = ["git", "-C", str(self._path), "ls-tree", "-r", "-z", sha]
        run = subprocess.run(cmd, env=clean_git_env(), capture_output=True, check=False)
        if run.returncode != 0:
            raise git.GitCommandError(cmd, run.returncode, run.stderr.decode("utf-8", "replace"), "")
        detect_generated = generated.detection_enabled()
        files: list[tuple[str, str]] = []
        skipped: list[tuple[str, str]] = []
        unstorable: list[str] = []
        reader = self._reader() if detect_generated else None
        for entry in run.stdout.split(b"\0"):
            if not entry:
                continue
            meta, sep, raw_path = entry.partition(b"\t")
            if not sep:
                continue
            parts = meta.decode("ascii").split(" ", 2)
            if len(parts) != 3 or parts[1] != "blob":
                continue
            obj_sha = parts[2]
            path = raw_path.decode("utf-8", "surrogateescape")
            if not self._filter.allows(path):  # user include/exclude (dirs + suffixes)
                continue
            if not is_storable_path(path):  # a non-UTF-8 name (surrogateescape)
                unstorable.append(path)
                continue
            if reader is not None:
                # Read only the head -- a generator banner is at the top -- so this stays cheap.
                try:
                    head = reader.read(obj_sha, generated.HEAD_BYTES)
                except KeyError as e:  # a broken object store: an error the CLI reports, not a traceback
                    raise RuntimeError(f"git object {obj_sha} of {path!r} is missing from {self._path}") from e
                except EOFError as e:
                    raise RuntimeError(f"git object {obj_sha} of {path!r} is incomplete in {self._path}") from e
                reason = generated.is_generated(path, head)
                if reason:
                    skipped.append((path, reason))
                    continue
            files.append((path, obj_sha))
        if skipped:
            log_skipped_generated(sorted(skipped))
        log_skipped_unstorable(sorted(unstorable))
        self._blob_cache[sha] = files
        return files

    def list_files(self, sha: str, suffix: str, excluded_dir_names: set[str]) -> list[tuple[str, str]]:
        """Every blob at `sha` whose path ends with `suffix`, excluding anything under a directory
        named in `excluded_dir_names` -- returns (relative_path, blob_sha) pairs. A cheap suffix/dir
        filter over the cached one-time tree traversal (`_all_files`). With dependency ingestion on
        (AURYN_INGEST_DEPS), dependency dirs (vendor, node_modules, ...) are kept."""
        excluded_dir_names = effective_excluded_dirs(excluded_dir_names)
        return [
            (path, blob_sha) for path, blob_sha in self._all_files(sha)
            if path.endswith(suffix) and not (excluded_dir_names & set(path.split("/")[:-1]))
        ]

    def list_files_glob(
        self, sha: str, patterns: tuple[str, ...], excluded_dir_names: set[str]
    ) -> list[tuple[str, str]]:
        """Every blob matching any of `patterns` (basename fnmatch; a pattern with a `/` matches the
        relative path -- see registry.glob_matches), excluding `excluded_dir_names` -- the glob-aware
        counterpart of `list_files`, over the same cached one-time tree traversal."""
        from auryn.core.registry import glob_matches

        excluded_dir_names = effective_excluded_dirs(excluded_dir_names)
        return [
            (path, blob_sha) for path, blob_sha in self._all_files(sha)
            if glob_matches(path, patterns) and not (excluded_dir_names & set(path.split("/")[:-1]))
        ]

    def read_blob(self, blob_sha: str) -> bytes:
        return self._reader().read(blob_sha)

    def __getstate__(self) -> dict:  # a worker process gets the paths, not this process's readers
        return {k: v for k, v in self.__dict__.items() if k != "_readers"}

    def _reader(self) -> _CatFileReader:
        """This thread's cat-file reader, kept for object reads. A new subprocess per read adds
        ~16 ms each (19.7 s of a 28 s Prometheus sync); one reader per thread, because its
        persistent `git cat-file --batch` pipe isn't safe to share."""
        local = self.__dict__.setdefault("_readers", threading.local())
        reader = getattr(local, "reader", None)
        if reader is None or reader._proc.poll() is not None:
            if reader is not None:
                reader.close()
            reader = local.reader = _CatFileReader(self._path)
        return reader

    def diff_changed_files(self, old_sha: str, new_sha: str, suffix: str) -> dict:
        """What changed between two commits, restricted to `suffix` files, as
        {modified, added, deleted, renamed:[(old,new)]} of repo-relative paths -- the
        changed set an incremental resync starts from (ADR 0002). Rename-aware (`-M`); a
        rename that crosses the suffix boundary degrades to add/delete of the matching side.
        Raises git.GitCommandError if `old_sha` isn't reachable (e.g. a shallow clone or a
        gc'd/force-pushed commit) -- the caller treats that as "fall back to a full resync".
        Deliberately NOT filtered by the source's dir/suffix filter: the incremental
        orchestrator intersects these paths with the live file listing (which is filtered),
        so an excluded or already-gone path simply drops out there."""
        repo = git.Repo(str(self._path))
        for sha in (old_sha, new_sha):  # `old_sha` is read back from the graph: never an option
            refuse_option_like(sha)
        out = repo.git.diff("-M", "--name-status", "-z", old_sha, new_sha)
        return parse_name_status(out, suffix)

    def materialize(self, sha: str, dest_dir: Path) -> None:
        """Extract the full working tree at `sha` into `dest_dir` -- for tools that
        need real files on disk rather than blob streams (e.g. the Roslyn extractor,
        which builds a Compilation over the source tree). Uses `git archive` so no
        working tree or checkout is created in the bare cache itself; the tar is
        streamed through a temp file rather than held in memory, since a materialized
        1M+ LOC repo is large."""
        import tarfile
        import tempfile

        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        repo = git.Repo(str(self._path))
        with tempfile.TemporaryFile() as archive:
            repo.archive(archive, treeish=sha)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                # Leave out a non-UTF-8 name (see is_storable_path), as the listing does: a deep pass
                # would only trip on it, and macOS/Windows can't even create it.
                members, unstorable = [], []
                for m in tar:
                    (members if is_storable_path(m.name) else unstorable).append(m)
                log_skipped_unstorable(sorted(m.name for m in unstorable))
                tar.extractall(dest, members=members, filter="data")

    def checkout_into(self, sha: str, dest_dir: Path) -> Path:
        """Bring the PERSISTENT directory `dest_dir` to the tree at `sha` and return it -- for a deep pass whose
        build state should outlive one sync (Lean's `.lake/`), where `working_tree`'s fresh temp copy would
        rebuild from cold every time. Only the files that differ from the last checkout into `dest_dir` are
        rewritten (an unchanged file keeps its mtime, so an incremental build stays incremental), files gone
        from the tree are deleted, and anything untracked -- the build output -- is left alone. The index that
        tracks it sits beside the directory (`<dest_dir>.index`), and the bare cache's HEAD is not touched.
        The caller serialises concurrent use of one `dest_dir`."""
        refuse_option_like(sha)
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        env = {**clean_git_env(), "GIT_INDEX_FILE": str(dest.parent / f"{dest.name}.index")}
        git_dir = git.Repo(str(self._path)).git_dir  # the bare cache itself, or a local repository's .git
        # The whole tree, whatever sparse checkout the user's own repository is set to (its config is
        # shared here). An index a sparse checkout once wrote marks the files it skipped: the marks
        # are cleared, so read-tree writes those files too, and the index is kept -- it knows which
        # files the last checkout wrote, so the ones the new tree drops are deleted.
        git_cmd = ["git", "-c", "core.sparseCheckout=false", f"--git-dir={git_dir}", f"--work-tree={dest}"]
        index = Path(env["GIT_INDEX_FILE"])
        if index.exists():
            flags = subprocess.run(git_cmd + ["ls-files", "-t", "-z"], env=env, capture_output=True, check=False)
            if flags.returncode != 0:  # unreadable: nothing in it to keep
                index.unlink()
            skipped = [e[2:] for e in flags.stdout.split(b"\0") if e.startswith(b"S ")]
            if skipped:
                subprocess.run(git_cmd + ["update-index", "--no-skip-worktree", "-z", "--stdin"], env=env,
                               input=b"\0".join(skipped) + b"\0", capture_output=True, check=False)
        cmd = git_cmd + ["read-tree", "--reset", "-u", sha]
        run = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if run.returncode != 0:
            raise git.GitCommandError(cmd, run.returncode, run.stderr, run.stdout)
        return dest

    @contextmanager
    def working_tree(self, sha: str) -> Iterator[Path]:
        """Materialize the tree at `sha` into a fresh temp directory, yield its path,
        and clean it up on exit -- the uniform "give me a real directory to analyze"
        method the Roslyn engine drives. LocalDirectorySource mirrors this method by
        yielding its own directory directly (no copy), so a source-consuming caller
        (e.g. csharp/git_sync._roslyn_sync_at) works over either source unchanged."""
        import tempfile

        with tempfile.TemporaryDirectory() as workdir:
            self.materialize(sha, Path(workdir))
            yield Path(workdir)
