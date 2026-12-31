"""Read-only access to a plain local directory's content, behind the exact same
small surface the git-based ingestion pipeline already consumes from GitRepoCache --
`list_files`, `read_blob`, and `working_tree` -- so a directory can be ingested with
no git involved at all.

The whole per-language pipeline (core/ingest.py -> a GitLanguage.sync -> the
Kendo stage / routing enrichment) only ever calls those three methods on its
"source"; `fetch`/`resolve_ref` live solely in the top-level git `sync()`, which the
ingestion endpoint bypasses. So a directory that implements this surface drops
straight in wherever a GitRepoCache goes (see core/ingest._ingest_from_source,
which is duck-typed over both).

Two deliberate choices keep the delta/caching machinery correct without a commit:
- Files are keyed by a sha256 of their *bytes*, not their path -- mirroring
  GitRepoCache's blob-sha semantics -- so the language parse caches (keyed by "blob
  sha") stay content-correct across renames/edits and a rename is still a cache hit.
- `tree_sha()` (a hash over the whole sorted (path, content_hash) list) stands in for
  a commit sha as the `target_sha`, so the per-project commit-sha short-circuit works
  exactly as for git: re-ingesting an unchanged directory is a no-op, and a changed
  file yields a precise delta.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from auryn.core import generated
from auryn.core.dep_policy import DEPENDENCY_DIR_NAMES, effective_excluded_dirs, ingest_deps_enabled
from auryn.core.source_filter import SourceFilter, is_storable_path, log_skipped_unstorable

logger = logging.getLogger(__name__)

# Never descend into a repo's git internals: for a directory that happens to be a
# working tree, `.git` holds thousands of objects that aren't source and would only
# add cost and noise to the content hash. GitRepoCache never sees these (it reads a
# bare clone's tree), so skipping them keeps the two sources' file sets aligned.
_ALWAYS_SKIPPED_DIRS = {".git"}
# `.auryn` at the repository root is Auryn's own folder: `auryn quickstart` keeps its
# graph file there, and a file every run rewrites must not be part of `tree_sha`, or
# re-ingesting an unchanged directory is never a no-op. Only the root one is Auryn's:
# a nested `sub/.auryn/` is the user's and is listed like any other directory.
_ROOT_SKIPPED_DIRS = {".auryn"}


def _under_root_skipped_dir(rel: str) -> bool:
    """True for a repo-relative POSIX path inside a root-only skipped folder (`.auryn/...`)."""
    head, sep, _ = rel.partition("/")
    return bool(sep) and head in _ROOT_SKIPPED_DIRS


def _inside(path: Path, root: Path, folders: dict[Path, bool]) -> bool:
    """Whether the file at `path` really is under `root`: its folder resolves under it, and so does its
    target if it is a symlink. A path that leaves the directory, through a linked file or a linked folder
    above it, is never read: its bytes are another file's, and the graph would store them as this repo's.
    `folders` holds each folder's answer, so a folder is resolved once, not once per file in it."""
    folder = path.parent
    inside = folders.get(folder)
    if inside is None:
        inside = folders[folder] = _resolves_under(folder, root)
    return inside and (not path.is_symlink() or _resolves_under(path, root))


def _resolves_under(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):  # a loop or an unreadable link: not read either
        return False


def log_skipped_generated(skipped: list[tuple[str, str]]) -> None:
    """One INFO line naming what was dropped as generated/vendored -- never a silent cut."""
    sample = ", ".join(f"{p} [{r}]" for p, r in skipped[:5])
    more = f" (+{len(skipped) - 5} more)" if len(skipped) > 5 else ""
    logger.info("generated/vendored: skipping %d file(s): %s%s", len(skipped), sample, more)


class SnapshotChangedError(RuntimeError):
    """A file in a local directory changed on disk after `_walk()` hashed the snapshot.

    Never a per-file problem to skip: the run's snapshot (`tree_sha`) no longer describes the bytes,
    so the phase must abort before it stamps anything. Read a file you would otherwise skip on error
    through `read_blob_or_skip`, which lets this propagate."""


def read_blob_or_skip(source, blob_sha: str, path: str, *, log: logging.Logger | None = None,
                      what: str = "file", note: str = "skipped") -> bytes | None:
    """`source.read_blob(blob_sha)`, or None (logged) when the read fails -- for the callers that
    tolerate one unreadable file by leaving it out. A `SnapshotChangedError` always propagates: the
    file is readable, it just changed under the run, and skipping it would stamp a snapshot whose
    file was silently dropped (a later sync of the restored tree then matches the stamp and skips)."""
    try:
        return source.read_blob(blob_sha)
    except SnapshotChangedError:
        raise
    except Exception:
        (log or logger).warning("failed to read %s %s (%s)", what, path, note, exc_info=True)
        return None


class LocalDirectorySource:
    """A directory-backed stand-in for GitRepoCache. The `sha` arguments to
    `list_files`/`working_tree` are accepted for signature-compatibility but ignored
    -- a plain directory has no commits, so content is always read from disk as it is
    right now. The directory is walked (and hashed) once, lazily, and the result
    cached for the lifetime of the instance; construct a new one to re-read."""

    def __init__(self, root: str | Path, file_filter: SourceFilter | None = None) -> None:
        self._root = Path(root).resolve()
        self._filter = file_filter or SourceFilter()
        self._entries: list[tuple[str, str]] = []  # (relative_posix_path, content_hash), sorted
        self._by_hash: dict[str, Path] = {}
        self._skipped_generated: list[tuple[str, str]] = []  # (path, reason) dropped as generated
        self._walked = False

    def _walk(self) -> None:
        if self._walked:
            return
        detect_generated = generated.detection_enabled()
        entries: list[tuple[str, str]] = []
        by_hash: dict[str, Path] = {}
        skipped: list[tuple[str, str]] = []
        unstorable: list[str] = []
        outside: list[str] = []
        folders: dict[Path, bool] = {}
        for path in self._iter_candidate_files():
            rel = path.relative_to(self._root).as_posix()
            if not is_storable_path(rel):
                unstorable.append(rel)
                continue
            if not _inside(path, self._root, folders):
                outside.append(rel)
                continue
            data = path.read_bytes()
            # Drop generated/vendored files before hashing, so they're absent from the file set,
            # the content hash (tree_sha), AND every language's listing (core.generated). The
            # bytes are already in hand here, so detection costs no extra read.
            if detect_generated:
                reason = generated.is_generated(rel, data)
                if reason:
                    skipped.append((rel, reason))
                    continue
            content_hash = hashlib.sha256(data).hexdigest()
            entries.append((rel, content_hash))
            by_hash[content_hash] = path
        entries.sort()
        self._entries = entries
        self._by_hash = by_hash
        self._skipped_generated = sorted(skipped)
        self._walked = True
        if skipped:
            log_skipped_generated(self._skipped_generated)
        log_skipped_unstorable(sorted(unstorable))
        if outside:
            logger.warning("skipped %d file(s) that a symlink puts outside %s: %s%s", len(outside), self._root,
                           ", ".join(sorted(outside)[:5]), f" (+{len(outside) - 5} more)" if len(outside) > 5 else "")

    def _iter_candidate_files(self) -> Iterator[Path]:
        """Absolute paths of the files to consider, *before* the generated/vendored filter. The base
        walks the whole tree, pruning only the always-skipped (`.git`, the root `.auryn`) and
        user-excluded dirs -- a plain directory has no ignore semantics, so everything under it is
        fair game.
        `WorkingTreeSource` overrides this to git-visible files only (honoring `.gitignore`)."""
        pruned = _ALWAYS_SKIPPED_DIRS | self._filter.exclude_dirs
        pruned_at_root = pruned | _ROOT_SKIPPED_DIRS
        for dirpath, dirnames, filenames in os.walk(self._root):
            # Prune skipped dirs in place so os.walk never descends into them.
            skip = pruned_at_root if Path(dirpath) == self._root else pruned
            dirnames[:] = [d for d in dirnames if d not in skip]
            for name in filenames:
                path = Path(dirpath) / name
                if path.is_file():  # skip broken symlinks, sockets, fifos
                    yield path

    def list_files(self, sha: str, suffix: str, excluded_dir_names: set[str]) -> list[tuple[str, str]]:
        """Every file under the directory whose path ends with `suffix`, excluding
        anything under a directory named in `excluded_dir_names` -- returns
        (relative_path, content_hash) pairs, matching GitRepoCache.list_files exactly
        (there content_hash is the git blob sha; here it's a sha256 of the bytes)."""
        excluded_dir_names = effective_excluded_dirs(excluded_dir_names)
        self._walk()
        out: list[tuple[str, str]] = []
        for rel, content_hash in self._entries:
            if not rel.endswith(suffix):
                continue
            dir_parts = rel.split("/")[:-1]
            if excluded_dir_names & set(dir_parts):
                continue
            if not self._filter.allows(rel):  # user include/exclude (dirs + suffixes)
                continue
            out.append((rel, content_hash))
        return out

    def list_files_glob(
        self, sha: str, patterns: tuple[str, ...], excluded_dir_names: set[str]
    ) -> list[tuple[str, str]]:
        """Every file matching any of `patterns` (basename fnmatch; a pattern with a `/` matches the
        relative path -- see registry.glob_matches), with the same dir-exclusion and user-filter rules
        as `list_files`. The glob-aware counterpart (basename variants + directory/exact anchors a bare
        suffix can't express) used by detection and the ingestors."""
        from auryn.core.registry import glob_matches

        excluded_dir_names = effective_excluded_dirs(excluded_dir_names)
        self._walk()
        out: list[tuple[str, str]] = []
        for rel, content_hash in self._entries:
            if not glob_matches(rel, patterns):
                continue
            if excluded_dir_names & set(rel.split("/")[:-1]):
                continue
            if not self._filter.allows(rel):
                continue
            out.append((rel, content_hash))
        return out

    def read_blob(self, content_hash: str) -> bytes:
        """The bytes of the file with this content hash. Since the key IS the content
        hash, identical files share a key and any of them serves the same bytes.

        Verifies that the bytes read from disk still match `content_hash`: if the file
        changed between `_walk()` and this read, raising aborts the sync before it
        stamps `tree_sha` on the graph (or stores the new bytes under the old hash)."""
        self._walk()
        path = self._by_hash.get(content_hash)
        if path is None:
            raise KeyError(f"no file with content hash {content_hash!r} under {self._root}")
        try:
            data = path.read_bytes()
        except FileNotFoundError as e:  # deleted after the walk: also a changed snapshot
            rel = path.relative_to(self._root).as_posix()
            raise SnapshotChangedError(f"{rel} was removed during ingestion") from e
        actual = hashlib.sha256(data).hexdigest()
        if actual != content_hash:
            rel = path.relative_to(self._root).as_posix()
            raise SnapshotChangedError(
                f"{rel} changed during ingestion (expected {content_hash[:12]}, got {actual[:12]})"
            )
        return data

    def verify_snapshot(self) -> None:
        """Re-hash every file of the snapshot and raise SnapshotChangedError if one changed or
        vanished since `_walk()`. For passes that read the live tree directly (Jedi inference
        workers, SCIP indexers) rather than through `read_blob`: checked before they stamp."""
        self._walk()
        for rel, content_hash in self._entries:
            try:
                actual = hashlib.sha256((self._root / rel).read_bytes()).hexdigest()
            except FileNotFoundError as e:
                raise SnapshotChangedError(f"{rel} was removed during ingestion") from e
            if actual != content_hash:
                raise SnapshotChangedError(
                    f"{rel} changed during ingestion (expected {content_hash[:12]}, got {actual[:12]})"
                )

    @contextmanager
    def working_tree(self, sha: str) -> Iterator[Path]:
        """The directory itself is the working tree -- yielded directly, no copy (the
        git side materializes a temp checkout here instead). For tools that need real
        files on disk, e.g. the Roslyn extractor."""
        yield self._root

    def tree_sha(self) -> str:
        """A stable content hash over the whole directory -- the pseudo-commit used as
        `target_sha`. Depends only on the set of (relative path, file bytes), so it's
        identical iff the ingestable content is identical, making re-ingest a no-op
        and any file change a precise delta."""
        self._walk()
        h = hashlib.sha256()
        for rel, content_hash in self._entries:  # already sorted -> deterministic
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(content_hash.encode("ascii"))
            h.update(b"\0")
        return h.hexdigest()


class WorkingTreeSource(LocalDirectorySource):
    """A LocalDirectorySource that is *also* a git working tree: identical live-file reads and
    content-hash `tree_sha` (so the short-circuit and full path are unchanged), plus
    git-driven change detection for an incremental resync of the file-save / project-save
    trigger (ADR 0002).

    `changed_since(base_commit)` reports the working tree's divergence from a commit in one
    `git diff` -- both the committed moves since `base_commit` AND the current uncommitted
    edits -- which is exactly the set a save-triggered resync must reconcile. Untracked (new)
    files are added via `ls-files --others`, so a just-created, never-committed file counts."""

    @staticmethod
    def is_git_worktree(root: str | Path) -> bool:
        """True if `root` is inside a git working tree (a `.git` dir, or the `.git` file a
        linked worktree uses)."""
        return (Path(root) / ".git").exists()

    def _repo(self):
        import git

        return git.Repo(str(self._root))

    def _iter_candidate_files(self) -> Iterator[Path]:
        """List git-visible files, plus ignored dependency sources when enabled.

        Unrelated ignored trees are not read or hashed. Fall back to the base walk if git
        cannot enumerate the working tree.
        """
        try:
            repo = self._repo()
            # tracked + untracked-but-not-ignored (the default, gitignore honored)
            rels = [r for r in repo.git.ls_files("--cached", "--others", "--exclude-standard", "-z").split("\0") if r]
            if ingest_deps_enabled():
                # Additionally surface gitignored files, but ONLY under a dependency dir (node_modules,
                # a gitignored vendor/, .venv, ...) -- NOT every ignored build/output tree, so
                # `_entries`/tree_sha stay meaningful. Deps are usually gitignored, so this is what
                # makes --include-deps actually see them.
                rels.extend(self._ignored_dependency_paths(repo))
        except Exception as e:  # git missing / corrupt repo / unusual worktree -> don't lose the ingest
            logger.warning("git ls-files failed (%s); walking the full directory instead", e)
            yield from super()._iter_candidate_files()
            return
        pruned = _ALWAYS_SKIPPED_DIRS | self._filter.exclude_dirs
        for rel in rels:
            if pruned.intersection(rel.split("/")[:-1]) or _under_root_skipped_dir(rel):
                continue
            path = self._root / rel
            if path.is_file():  # a submodule gitlink or a tracked-but-deleted path is not a file
                yield path

    @staticmethod
    def _ignored_dependency_paths(repo) -> Iterator[str]:
        for rel in repo.git.ls_files("--others", "--ignored", "--exclude-standard", "-z").split("\0"):
            if rel and DEPENDENCY_DIR_NAMES.intersection(rel.split("/")[:-1]):
                yield rel

    def head(self) -> str | None:
        """The current HEAD commit sha -- the base a save-triggered resync diffs against -- or None
        while HEAD has no commit (a new repository, an orphan branch). Only that gives None: a
        repository or a branch git can't read is still an error."""
        import git

        repo = self._repo()
        try:
            return repo.git.rev_parse("--verify", "--quiet", "HEAD^{commit}")
        except git.GitCommandError as e:
            if e.status != 1:
                raise
            repo.git.symbolic_ref("HEAD")  # a damaged branch gives exit code 1 too, but it fails here
            try:  # a branch that names an object which is no commit (a tree) is damaged too
                other = repo.git.rev_parse("--verify", "--quiet", "HEAD")
            except git.GitCommandError:
                return None
            raise ValueError(f"HEAD names {other}, which is not a commit") from e

    def changed_since(self, base_commit: str, suffix: str) -> dict:
        """{modified, added, deleted, renamed} of `suffix` files that differ between
        `base_commit` and the working tree right now. Raises git.GitCommandError if
        `base_commit` is unreachable -- the caller treats that as "fall back to full resync"."""
        from auryn.core.git_source import parse_name_status, refuse_option_like

        repo = self._repo()
        refuse_option_like(base_commit)  # read back from the graph: never let it run as an option
        # The root `.auryn/` is never listed (see _iter_candidate_files), so it is never a change
        # either: reporting its files would delete or add symbols the graph never had.
        changes = parse_name_status(repo.git.diff("-M", "--name-status", "-z", base_commit), suffix,
                                    exclude=_under_root_skipped_dir)
        # -z: unquoted names (see parse_name_status), so `café.ts` matches its suffix.
        for rel in repo.git.ls_files("--others", "--exclude-standard", "-z").split("\0"):
            if rel and rel.endswith(suffix) and is_storable_path(rel) and not _under_root_skipped_dir(rel):
                changes["added"].append(rel)
        if ingest_deps_enabled():
            # Git has no baseline for these files. Treat currently eligible ones as dirty so
            # they are refreshed, and so stamp_worktree remembers them for future deletions.
            visible = {rel for rel, _ in self.list_files(base_commit, suffix, set())}
            ignored = set(self._ignored_dependency_paths(repo))
            for rel in sorted(visible):
                if rel in ignored:
                    changes["added"].append(rel)
                elif DEPENDENCY_DIR_NAMES.intersection(rel.split("/")[:-1]) and not (self._root / rel).is_file():
                    # Retain a dependency read from the snapshot if it vanished before stamping.
                    # The next incremental sync will classify the persisted path as deleted.
                    changes["deleted"].append(rel)
        return changes
