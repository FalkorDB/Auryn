"""Repository provenance ingestion: local Git history plus public GitHub metadata.

This graph layer has its own labels and stable repository-scoped IDs, so ordinary
code delta syncs never delete provenance nodes. GitHub reads use the authenticated local `gh` CLI
when available, otherwise the public REST API, and are gated by a public visibility check.
"""

from __future__ import annotations

import functools
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import git
from auryn.core.graph_client import GraphWriter, write_chunked
from auryn.core.graph_model import GraphEdge, GraphNode, NodeSchema
from redis.exceptions import ResponseError

logger = logging.getLogger(__name__)

NODE_SCHEMAS = [
    NodeSchema("GitRepository", indexed_properties=("canonical_url",)),
    NodeSchema("GitCheckout", indexed_properties=("source_path",)),
    NodeSchema("GitCommit", indexed_properties=("sha", "authored_at")),
    NodeSchema("GitUser", indexed_properties=("identity",)),
    NodeSchema("GitTag", indexed_properties=("name",)),
    NodeSchema("GitBranch", indexed_properties=("name",)),
    NodeSchema("GitIssue", indexed_properties=("number", "state")),
    NodeSchema("GitPullRequest", indexed_properties=("number", "state")),
    NodeSchema("GitRelease", indexed_properties=("tag_name",)),
    NodeSchema("GitHubApp", indexed_properties=("app_id", "slug")),
    NodeSchema("GitCheckSuite", indexed_properties=("suite_id", "head_sha", "status", "conclusion")),
    NodeSchema("GitCheckRun", indexed_properties=("run_id", "name", "status", "conclusion")),
]
GIT_INFO_LABELS = tuple(schema.label for schema in NODE_SCHEMAS)


def purge_git_info(writer: GraphWriter) -> int:
    """Remove the Git-information subgraph from this graph, preserving code and other data. Iterates
    every provenance label unconditionally (no GitRepository-present shortcut) so a purge that died
    mid-loop after deleting GitRepository still cleans the remaining labels on retry."""
    removed = 0
    for label in GIT_INFO_LABELS:
        try:
            rows = writer.ro_query(f"MATCH (n:{label}) RETURN count(n)").result_set
            n = int(rows[0][0]) if rows else 0
            removed += n
            if n:  # nothing to delete is the common case (git-info off): no write at all
                writer.query(f"MATCH (n:{label}) DETACH DELETE n")
        except Exception:
            logger.exception("Failed removing :%s Git information nodes", label)
            raise
    return removed


def _repo_id_for_source(writer: GraphWriter, source_path: str) -> str | None:
    rows = writer.ro_query(
        "MATCH (r:GitRepository {source_path: $path}) RETURN r.id", {"path": source_path}
    ).result_set
    return str(rows[0][0]) if rows else None


def _delete_repo_subgraph(writer: GraphWriter, repo_id: str) -> None:
    prefix = repo_id + "/"
    upper = prefix + chr(0xFFFF)
    for label in GIT_INFO_LABELS:
        if label == "GitRepository":
            continue
        writer.query(
            f"MATCH (n:{label}) WHERE n.id >= $lo AND n.id < $hi DETACH DELETE n",
            {"lo": prefix, "hi": upper},
        )
    writer.query("MATCH (n:GitRepository {id: $id}) DETACH DELETE n", {"id": repo_id})


def _checkout_id(source_path: str) -> str:
    digest = hashlib.sha256(source_path.encode("utf-8")).hexdigest()
    return f"git-checkout://{digest}"


def _unlink_checkout(writer: GraphWriter, source_path: str) -> None:
    checkout_id = _checkout_id(source_path)
    try:
        rows = writer.ro_query(
            "MATCH (:GitCheckout {id: $id})-[:USES_REPOSITORY]->(r:GitRepository) RETURN r.id",
            {"id": checkout_id},
        ).result_set
    except ResponseError as exc:
        if "Invalid graph operation on empty key" in str(exc):
            return
        raise
    for (old_repo_id,) in rows:
        writer.query(
            "MATCH (c:GitCheckout {id: $checkout})-[e:USES_REPOSITORY]->(r:GitRepository {id: $repo}) DELETE e",
            {"checkout": checkout_id, "repo": old_repo_id},
        )
        remaining = writer.ro_query(
            "MATCH (:GitCheckout)-[:USES_REPOSITORY]->(r:GitRepository {id: $id}) RETURN count(r)",
            {"id": old_repo_id},
        ).result_set
        if not remaining or not remaining[0][0]:
            _delete_repo_subgraph(writer, str(old_repo_id))
    writer.query("MATCH (c:GitCheckout {id: $id}) DETACH DELETE c", {"id": checkout_id})


def remove_git_info_for_source(writer: GraphWriter, source: str | Path) -> None:
    """Remove provenance associated with a checkout that is no longer a Git repository."""
    candidate = Path(source).expanduser()
    source_path = str(candidate.resolve()) if candidate.exists() else str(source)
    _unlink_checkout(writer, source_path)


def _github_owner_repo(remote: str) -> tuple[str, str] | None:
    """`(owner, repo)` iff `remote` is a GitHub remote whose HOST is exactly github.com. A substring
    match (the old approach) accepted `https://notgithub.com/acme/demo.git` and
    `/srv/x/github.com/acme/demo`, which would then verify visibility against the real `acme/demo` and
    ingest an unrelated local repo under its identity -- so parse the remote and require the host."""
    remote = remote.strip()
    # SCP-like syntax ([user@]host:path) has no scheme; everything else is a URL urlparse understands.
    scp = re.match(r"^(?:[^@/]+@)?([^/:]+):(?!/)(.+)$", remote)
    if scp and "://" not in remote:
        host, path = scp.group(1), scp.group(2)
    else:
        parsed = urllib.parse.urlparse(remote)
        host, path = (parsed.hostname or ""), parsed.path
    if host.lower() not in ("github.com", "www.github.com"):
        return None
    m = re.match(r"/?([^/]+)/([^/]+?)(?:\.git)?/?$", path)
    if not m or not m.group(1) or not m.group(2):
        return None
    return m.group(1), m.group(2)


def _canonical_repo(repo: git.Repo, source_uri: str) -> tuple[str, tuple[str, str] | None]:
    remote = source_uri
    try:
        remotes = list(repo.remotes)
        if remotes:
            origin = next((r for r in remotes if r.name == "origin"), remotes[0])
            remote = origin.url
    except (AttributeError, IndexError):
        logger.debug("Could not read remotes for %r; falling back to source_uri %r as the remote",
                     getattr(repo, "working_tree_dir", "?"), source_uri)
    remote = remote.strip()
    github = _github_owner_repo(remote)
    if github:
        canonical = f"https://github.com/{github[0]}/{github[1]}"
    else:
        canonical = remote.rstrip("/") or str(Path(source_uri).resolve())
    return canonical, github


def _node(label: str, node_id: str, **props) -> GraphNode:
    return GraphNode(label, {"id": node_id}, {"id": node_id, **props})


def _edge(rel: str, a_label: str, a_id: str, b_label: str, b_id: str, **props) -> GraphEdge:
    return GraphEdge(rel, a_label, {"id": a_id}, b_label, {"id": b_id}, props)


def _commit_file_changes(commit: git.Commit) -> list[dict]:
    """Return file-level changes against the first parent (or the empty tree for a root commit)."""
    try:
        if commit.parents:
            parent = commit.parents[0]
            diffs = parent.diff(commit, find_renames=False)
        else:
            diffs = commit.diff(git.NULL_TREE)
    except git.GitCommandError as exc:
        # Shallow clones may not contain a commit's parent, so Git cannot construct its diff.
        logger.warning("Cannot collect changed files for commit %s: %s", commit.hexsha, exc)
        return []
    changes: list[dict] = []
    for diff in diffs:
        change_type = diff.change_type or ("A" if diff.new_file else "D" if diff.deleted_file else "M")
        path = (diff.b_path or diff.a_path or "")
        changes.append({
            "path": path,
            "change_type": change_type,
        })
    return changes


def _clean_git_env() -> dict:
    """The environment with Git's location overrides removed, so a `git` subprocess honors `-C <dir>`
    instead of an inherited GIT_DIR/GIT_WORK_TREE (set inside a git hook, one of this feature's triggers).
    Shared with `GitRepoCache.checkout_into`."""
    from auryn.core.git_source import clean_git_env

    return clean_git_env()


@dataclass(frozen=True)
class _CommitRecord:
    hexsha: str
    parents: tuple[str, ...]
    authored_at: str
    committed_at: str
    author_name: str
    author_email: str
    committer_name: str
    committer_email: str
    summary: str
    message: str


def _git_dir_for_repo(repo: git.Repo) -> str:
    return repo.working_tree_dir or repo.git_dir


def _list_refs(repo_dir: str) -> list[tuple[str, str]]:
    """Return `(refname, target_commit_sha)` for all refs via git plumbing (SHA-1 and SHA-256).

    `target_commit_sha` is empty when a ref or annotated tag does not resolve to a commit.
    """
    proc = subprocess.run(
        ["git", "-C", repo_dir, "for-each-ref",
         "--format=%(refname)%00%(objecttype)%00%(objectname)%00%(*objecttype)%00%(*objectname)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=_clean_git_env(),
    )
    refs: list[tuple[str, str]] = []
    for raw in proc.stdout.decode("utf-8", "replace").split("\n"):
        if not raw:
            continue
        parts = raw.split("\0")
        if len(parts) != 5:
            continue
        refname, objtype, objname, peeled_type, peeled_name = parts
        if objtype == "tag" and peeled_type == "commit":
            target = peeled_name
        elif objtype == "tag" and peeled_type == "tag":
            peeled = subprocess.run(
                ["git", "-C", repo_dir, "rev-parse", "--verify", "--quiet", f"{objname}^{{commit}}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_clean_git_env(),
            )
            target = peeled.stdout.decode("utf-8", "replace").strip() if peeled.returncode == 0 else ""
        elif objtype == "commit":
            target = objname
        else:
            target = ""
        refs.append((refname, target))
    return refs


def _is_ancestor(repo_dir: str, ancestor: str, descendant: str) -> bool:
    from auryn.core.git_source import refuse_option_like

    refuse_option_like(ancestor)
    refuse_option_like(descendant)
    return subprocess.run(
        ["git", "-C", repo_dir, "merge-base", "--is-ancestor", ancestor, descendant],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_clean_git_env(),
    ).returncode == 0


def _iso_date(value: str) -> str:
    """`%aI`/`%cI` as GitPython's `isoformat()` wrote it: git writes UTC as `Z`, Python as `+00:00`.
    One form, so commits synced before and after this reader compare and sort alike."""
    value = value.strip()
    return value[:-1] + "+00:00" if value.endswith("Z") else value


def _first_summary_line(message: str) -> str:
    for line in message.split("\n"):
        if line.strip():
            return line.rstrip("\r")
    return ""


def _load_shallow_commits(repo_dir: str) -> set[str]:
    proc = subprocess.run(
        ["git", "-C", repo_dir, "rev-parse", "--git-path", "shallow"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_clean_git_env(),
    )
    if proc.returncode != 0:
        return set()
    shallow_path = proc.stdout.decode("utf-8", "replace").strip()
    if not shallow_path:
        return set()
    if not os.path.isabs(shallow_path):
        shallow_path = os.path.join(repo_dir, shallow_path)
    try:
        with open(shallow_path, encoding="utf-8") as fh:
            return {line.strip() for line in fh if line.strip()}
    except OSError:
        return set()


def _raw_commit_parents(repo_dir: str, sha: str) -> tuple[str, ...]:
    proc = subprocess.run(
        ["git", "-C", repo_dir, "cat-file", "commit", sha],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_clean_git_env(),
    )
    if proc.returncode != 0:
        return ()
    parents: list[str] = []
    for raw_line in proc.stdout.split(b"\n"):
        if not raw_line:
            break
        if raw_line.startswith(b"parent "):
            parents.append(raw_line[7:].decode("ascii", "replace").strip())
    return tuple(parents)


def _iter_commits(repo_dir: str, revspec: str) -> list[_CommitRecord]:
    """Read commits for `revspec` via NUL-delimited `git log -z` (supports SHA-1 and SHA-256)."""
    from auryn.core.git_source import refuse_option_like

    if revspec != "--all":
        refuse_option_like(revspec)
    proc = subprocess.run(
        ["git", "-C", repo_dir, "log", "--no-show-signature", "--encoding=UTF-8", "-z",
         "--format=%H%x00%P%x00%aI%x00%cI%x00%an%x00%ae%x00%cn%x00%ce%x00%B",
         revspec],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=_clean_git_env(),
    )
    shallow_shas = _load_shallow_commits(repo_dir)
    tokens = proc.stdout.decode("utf-8", "replace").split("\0")
    records: list[_CommitRecord] = []
    # Each commit emits exactly 9 NUL-separated fields, terminated by one trailing empty token.
    for i in range(0, len(tokens) - 8, 9):
        sha, parents, authored_at, committed_at, a_name, a_email, c_name, c_email, raw_msg = tokens[i:i + 9]
        hexsha = sha.strip()
        parsed_parents = tuple(p for p in parents.split() if p)
        if not parsed_parents and hexsha in shallow_shas:
            parsed_parents = _raw_commit_parents(repo_dir, hexsha)
        message = raw_msg.strip()
        records.append(_CommitRecord(
            hexsha=hexsha,
            parents=parsed_parents,
            authored_at=_iso_date(authored_at),
            committed_at=_iso_date(committed_at),
            author_name=a_name,
            author_email=a_email,
            committer_name=c_name,
            committer_email=c_email,
            summary=_first_summary_line(raw_msg),
            message=message,
        ))
    return records


def _batch_commit_file_changes(repo: git.Repo, commits: list[_CommitRecord]) -> dict[str, list[dict]]:
    """Read per-commit A/M/D statuses with a small number of `git log` processes.

    Starting a `git diff-tree` process for every commit dominated the first FalkorDB benchmark.
    `git log --name-status -z` reports the same first-parent status data for a batch in one
    process, without reading patches or line counts. The record separator keeps arbitrary file
    names (including newlines) unambiguous.
    """
    changes_by_sha: dict[str, list[dict]] = {commit.hexsha: [] for commit in commits}
    chunk_size = 128  # keep argv small even for large initial histories
    for start in range(0, len(commits), chunk_size):
        batch = commits[start:start + chunk_size]
        output = subprocess.run(
            ["git", "-C", repo.working_tree_dir or repo.git_dir, "log", "--no-show-signature",
             "--no-walk=unsorted",
             "--root", "--diff-merges=first-parent", "--no-renames",
             "--format=%x1e%H%x00%P", "--name-status", "-z",
             *(commit.hexsha for commit in batch)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=_clean_git_env(),
        ).stdout
        for record in output.split(b"\x1e"):
            if not record:
                continue
            header, separator, file_data = record.partition(b"\n")
            if not separator:
                continue
            sha = header.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
            if not sha:
                continue
            fields = file_data.split(b"\x00")
            changes: list[dict] = []
            for index in range(0, len(fields) - 1, 2):
                status = fields[index].decode("ascii", "ignore")
                raw_path = fields[index + 1]
                if not raw_path:
                    continue
                change_type = status if status in {"A", "D"} else "M"
                changes.append({"path": raw_path.decode("utf-8", "surrogateescape"),
                                "change_type": change_type})
            changes_by_sha[sha] = changes
    return changes_by_sha


_CODE_FILE_NODES = (
    ("File", "HAS_FILE", "n.path"),
    ("Module", "HAS_PACKAGE|HAS_SUBPACKAGE|HAS_MODULE*1..", "coalesce(n.file_path, n.path)"),
)
"""The code nodes that stand for a source file, as (label, containment from its Project, repo-relative
path). Most ingestors emit a `File` with `path`; Python models a source file as a `Module` with
`file_path` under its packages, TypeScript as a `Module` with `path`. A Go/Java/Julia `Module` carries
neither, so it never matches a changed path."""


def _code_file_index(writer: GraphWriter, source_uri: str, canonical: str) -> dict[str, list[tuple[str, str]]]:
    """The code nodes each repo-relative path links to, as (label, id), loaded once and scoped by
    Project provenance where available."""
    def load(scoped: bool) -> dict[str, list[tuple[str, str]]]:
        paths: dict[str, list[tuple[str, str]]] = {}
        for label, containment, path in _CODE_FILE_NODES:
            match = (f"MATCH (p:Project)-[:{containment}]->(n:{label}) WHERE p.repo_uri IN $origins AND"
                     if scoped else f"MATCH (n:{label}) WHERE")
            rows = writer.ro_query(f"{match} {path} IS NOT NULL RETURN DISTINCT {path}, n.id",
                                   {"origins": [source_uri, canonical]}).result_set
            for file_path, node_id in rows:
                if file_path and node_id:
                    paths.setdefault(str(file_path), []).append((label, str(node_id)))
        return paths

    paths = load(scoped=True)
    if not paths:
        # The scoped query found no matching Project for this repo. Falling back to every code file
        # node by path risks cross-linking to another repo's same-named files, so only do it when the
        # graph has NO repo-scoped projects at all (code not ingested, or a bare test graph -- at most
        # this one repo).
        # A single project that is NOT this repo must NOT be matched: if any repo project exists but
        # none matched, this repo isn't identifiable here, so skip CHANGED edges rather than guess
        # (commits still carry their changed_files property).
        distinct = writer.ro_query(
            "MATCH (p:Project) WHERE p.repo_uri IS NOT NULL RETURN count(DISTINCT p.repo_uri)"
        ).result_set
        repo_count = int(distinct[0][0]) if distinct and distinct[0] else 0
        if repo_count != 0:
            logger.debug("No Project matched %r/%r (%d repo project(s) present); skipping CHANGED edges",
                         source_uri, canonical, repo_count)
            return {}
        paths = load(scoped=False)
    return paths


@functools.lru_cache(maxsize=1)
def _github_token() -> str | None:
    """The local GitHub CLI's token, fetched ONCE and reused for every REST/GraphQL call this process --
    so we never spawn `gh` per request, and we get the authenticated 5000/hr rate limit (vs the anonymous
    60/hr). None when `gh` is absent or not logged in; calls then fall back to the anonymous public API."""
    if not shutil.which("gh"):
        return None
    try:
        result = subprocess.run(["gh", "auth", "token"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, timeout=10, check=False)
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _auth_headers() -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Auryn-codegraph",
               "X-GitHub-Api-Version": "2022-11-28"}
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# Transport-level failures GitHub returns under load on large fetches (e.g. check runs for thousands
# of commits): a dropped connection (RemoteDisconnected), a reset, or a read timeout. These surface
# NOT as an HTTPError (which carries a status code) but as a bare transport exception, so the status
# retry in `_graphql` never caught them. TimeoutError covers socket.timeout (its alias since 3.10).
_TRANSPORT_ERRORS = (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionError, TimeoutError)


def _urlopen_retrying(request: urllib.request.Request, timeout: int, retries: int = 3):
    """`urlopen` + read with retry on *transient* failures only -- HTTP 429/5xx and transport-level
    drops (connection reset / RemoteDisconnected / timeout). Returns (body_bytes, headers). An HTTPError
    on a non-retriable status, or exhausted retries, re-raises so the caller's own error handling runs."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(), response.headers
        except urllib.error.HTTPError as exc:  # has a status code; HTTPError IS-A URLError, so catch first
            last_exc = exc
            if exc.code not in _RETRY_STATUS or attempt == retries - 1:
                raise
        except (urllib.error.URLError, *_TRANSPORT_ERRORS) as exc:  # transport drop (wrapped or bare)
            last_exc = exc
            if attempt == retries - 1:
                if isinstance(exc, urllib.error.URLError):
                    raise
                # Normalize a bare transport drop (RemoteDisconnected / ConnectionError / timeout) to
                # URLError: every caller already catches URLError, so an exhausted transport failure
                # degrades that one fetch instead of propagating raw and aborting the whole sync.
                raise urllib.error.URLError(exc) from exc
        time.sleep(1.5 * (attempt + 1))
    if last_exc is not None:  # reached only if retries < 1; otherwise the loop returns or raises
        raise last_exc
    raise RuntimeError("_urlopen_retrying made no attempt (retries < 1)")


def _api_pages(path: str) -> list[dict]:
    """Read a GitHub REST endpoint, following `Link` pagination. Returns the items; a single-object
    response (e.g. the repo-metadata endpoint) is returned as a one-element list. Uses the recycled gh
    token when available (authenticated rate limit), otherwise the anonymous public API. Each page is
    fetched with transient-failure retry (5xx / connection drops)."""
    url = path if path.startswith("https://api.github.com/") else "https://api.github.com/" + path.lstrip("/")
    rows: list[dict] = []
    while url:
        request = urllib.request.Request(url, headers=_auth_headers())
        body, response_headers = _urlopen_retrying(request, timeout=30)
        payload = json.loads(body)
        if isinstance(payload, list):
            rows.extend(item for item in payload if isinstance(item, dict))
        elif isinstance(payload, dict):
            rows.append(payload)
        link = response_headers.get("Link", "")
        next_url = None
        for part in link.split(","):
            if 'rel="next"' in part:
                candidate = part[part.find("<") + 1:part.find(">")]
                parsed = urllib.parse.urlparse(candidate)
                if parsed.scheme != "https" or parsed.netloc != "api.github.com":
                    raise ValueError("GitHub API pagination returned an unexpected URL")
                next_url = candidate
                break
        url = next_url
    return rows


def _graphql(query: str, variables: dict) -> dict:
    """POST a GraphQL query to the GitHub API with the recycled token (GraphQL is not available
    anonymously). Returns the `data` object; raises on a missing token or a GraphQL error."""
    token = _github_token()
    if not token:
        raise PermissionError("GitHub GraphQL requires an authenticated gh token")
    body = json.dumps({"query": query, "variables": variables}).encode()
    headers = {**_auth_headers(), "Content-Type": "application/json"}
    request = urllib.request.Request("https://api.github.com/graphql", data=body, headers=headers, method="POST")
    # Retries transient HTTP 5xx AND transport drops (GraphQL check-suite fetches for many commits are
    # where GitHub most often resets the connection under load).
    response_body, _ = _urlopen_retrying(request, timeout=60)
    payload = json.loads(response_body)
    if payload.get("errors"):
        raise ValueError(f"GitHub GraphQL error: {payload['errors'][:1]}")
    return payload.get("data") or {}


def _verify_public_github(owner: str, name: str) -> str | None:
    prefix = f"https://api.github.com/repos/{owner}/{name}"
    meta = _api_pages(prefix)
    if not meta or meta[0].get("private") is not False or meta[0].get("visibility") not in (None, "public"):
        raise PermissionError("GitHub repository is private or its public visibility could not be verified")
    default_branch = meta[0].get("default_branch")
    return default_branch if isinstance(default_branch, str) and default_branch else None


_ISSUE_REF = re.compile(r"(?:(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+))?#(?P<number>\d+)")
# GitHub closes only the issue immediately after a closing keyword -- "Fixes #4 and #5" closes #4,
# not #5 (each target needs its own keyword). So capture just the one ref per keyword (not a list),
# and allow the optional colon form ("Fixes: #4").
_CLOSING_BLOCK = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b:?\s+((?:[\w.-]+/[\w.-]+)?#\d+)",
    re.IGNORECASE,
)


def _same_repo_issue_refs(text: str, owner: str, name: str) -> set[int]:
    """Find issue refs that unambiguously target this repo; ignore cross-repo references."""
    found: set[int] = set()
    for match in _ISSUE_REF.finditer(text or ""):
        ref_owner, ref_repo = match.group("owner"), match.group("repo")
        if ref_owner and (ref_owner.casefold(), ref_repo.casefold()) != (owner.casefold(), name.casefold()):
            continue
        found.add(int(match.group("number")))
    return found


def _same_repo_closing_refs(text: str, owner: str, name: str) -> set[int]:
    """Find same-repo issue references covered by GitHub's closing-keyword syntax."""
    return {
        number
        for block in _CLOSING_BLOCK.finditer(text or "")
        for number in _same_repo_issue_refs(block.group(1), owner, name)
    }


def _replace_github_issue_edges(writer: GraphWriter, repo_id: str) -> None:
    """Drop refreshed issue/PR author and cross-reference edges before re-emitting them.

    This removes legacy CREATED_BY author edges and prevents stale PR/issue links when a PR body
    or author changes between daily refreshes.
    """
    prefix = repo_id + "/"
    for label in ("GitIssue", "GitPullRequest"):
        for rel_type in ("CREATED_BY", "OPENED_BY"):
            writer.query(
                f"MATCH (n:{label})-[e:{rel_type}]->(:GitUser) "
                "WHERE n.id STARTS WITH $prefix DELETE e",
                {"prefix": prefix},
            )
    for label in ("REFERENCES_ISSUE", "CLOSES_ISSUE"):
        writer.query(
            f"MATCH (p:GitPullRequest)-[e:{label}]->(:GitIssue) "
            "WHERE p.id STARTS WITH $prefix DELETE e",
            {"prefix": prefix},
        )


def _github_metadata(owner: str, name: str, repo_id: str,
                     default_branch: str | None = None) -> tuple[list[GraphNode], list[GraphEdge]]:
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    api_root = f"repos/{owner}/{name}"

    def add_github_user(actor: dict | None, target_label: str, target_id: str,
                        rel_type: str = "OPENED_BY") -> str:
        login = (actor or {}).get("login") or ""
        if not login:
            return ""
        identity = f"github:{login}"
        user_id = f"{repo_id}/user/{urllib.parse.quote(identity, safe='')}"
        nodes.append(_node("GitUser", user_id, identity=identity, name=login, source="github"))
        edges.append(_edge(rel_type, target_label, target_id, "GitUser", user_id))
        return login

    # The four list endpoints are independent -> fetch them concurrently (each deep-paginates), then build.
    _meta_paths = {
        "issues": f"{api_root}/issues?state=all&sort=created&direction=desc&per_page=100",
        "pulls": f"{api_root}/pulls?state=all&sort=created&direction=desc&per_page=100",
        "releases": f"{api_root}/releases?per_page=100",
        "tags": f"{api_root}/tags?per_page=100",
    }
    with ThreadPoolExecutor(max_workers=4) as _pool:
        _fetched = dict(zip(_meta_paths, _pool.map(_api_pages, _meta_paths.values())))

    for issue in _fetched["issues"]:
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        is_pr = "pull_request" in issue
        label = "GitPullRequest" if is_pr else "GitIssue"
        kind = "pull" if is_pr else "issue"
        obj_id = f"{repo_id}/{kind}/{number}"
        nodes.append(_node(label, obj_id, number=number, title=issue.get("title", ""),
                           body=issue.get("body") or "", state=issue.get("state", ""),
                           url=issue.get("html_url", ""), created_at=issue.get("created_at", ""),
                           updated_at=issue.get("updated_at", ""), closed_at=issue.get("closed_at") or "",
                           labels=[x.get("name", "") for x in issue.get("labels", []) if isinstance(x, dict)],
                           author=(issue.get("user") or {}).get("login", "")))
        edges.append(_edge("HAS_PULL_REQUEST" if is_pr else "HAS_ISSUE", "GitRepository", repo_id, label, obj_id))
        add_github_user(issue.get("user"), label, obj_id)

    issue_numbers = {
        int(node.properties["number"]) for node in nodes if node.label == "GitIssue"
    }

    for pr in _fetched["pulls"]:
        number = pr.get("number")
        if not isinstance(number, int):
            continue
        pr_id = f"{repo_id}/pull/{number}"
        head_sha = (pr.get("head") or {}).get("sha") or ""
        base_sha = (pr.get("base") or {}).get("sha") or ""
        merge_sha = pr.get("merge_commit_sha") or ""
        # The pulls LIST endpoint omits the `merged` boolean (only the single-PR GET has it) but does
        # return `merged_at`, so derive merged from either. Without this, `merged` is always False --
        # CLOSES_ISSUE never fires and MERGED_AS would key off merge_commit_sha, which GitHub also sets
        # to a throwaway test-merge SHA for an OPEN mergeable PR (mislabeling open PRs as merged).
        is_merged = bool(pr.get("merged") or pr.get("merged_at"))
        nodes.append(_node("GitPullRequest", pr_id, number=number, title=pr.get("title", ""),
                           body=pr.get("body") or "", state=pr.get("state", ""),
                           url=pr.get("html_url", ""), created_at=pr.get("created_at", ""),
                           updated_at=pr.get("updated_at", ""), closed_at=pr.get("closed_at") or "",
                           merged=is_merged, merged_at=pr.get("merged_at") or "",
                           draft=bool(pr.get("draft")), head_sha=head_sha, base_sha=base_sha,
                           merge_commit_sha=merge_sha))
        add_github_user(pr.get("user"), "GitPullRequest", pr_id)
        body = pr.get("body") or ""
        referenced = _same_repo_issue_refs(f"{pr.get('title') or ''}\n{body}", owner, name) & issue_numbers
        base_ref = ((pr.get("base") or {}).get("ref") or "")
        closing = (_same_repo_closing_refs(body, owner, name) & issue_numbers
                   if is_merged and default_branch and base_ref == default_branch else set())
        for issue_number in sorted(referenced):
            issue_id = f"{repo_id}/issue/{issue_number}"
            edges.append(_edge("REFERENCES_ISSUE", "GitPullRequest", pr_id, "GitIssue", issue_id))
        for issue_number in sorted(closing):
            issue_id = f"{repo_id}/issue/{issue_number}"
            edges.append(_edge("CLOSES_ISSUE", "GitPullRequest", pr_id, "GitIssue", issue_id))
        for sha in (head_sha, base_sha, merge_sha):
            if sha:
                commit_id = f"{repo_id}/commit/{sha}"
                nodes.append(_node("GitCommit", commit_id, sha=sha, source="github"))
        if is_merged and merge_sha:
            edges.append(_edge("MERGED_AS", "GitPullRequest", pr_id, "GitCommit",
                               f"{repo_id}/commit/{merge_sha}"))

    for release in _fetched["releases"]:
        tag = release.get("tag_name") or ""
        if not tag:
            continue
        if release.get("draft"):
            # Drafts are unpublished and only visible with a push-authorized token -- collecting them
            # would leak unpublished content, violating the public-only policy. Prereleases are public.
            continue
        obj_id = f"{repo_id}/release/{release.get('id', tag)}"
        nodes.append(_node("GitRelease", obj_id, tag_name=tag, name=release.get("name") or tag,
                           body=release.get("body") or "", draft=bool(release.get("draft")),
                           prerelease=bool(release.get("prerelease")),
                           published_at=release.get("published_at") or "", url=release.get("html_url", "")))
        edges.append(_edge("HAS_RELEASE", "GitRepository", repo_id, "GitRelease", obj_id))
        add_github_user(release.get("author"), "GitRelease", obj_id, rel_type="CREATED_BY")

    for tag in _fetched["tags"]:
        name = tag.get("name")
        sha = (tag.get("commit") or {}).get("sha")
        if not name:
            continue
        tag_id = f"{repo_id}/tag/{urllib.parse.quote(name, safe='')}"
        nodes.append(_node("GitTag", tag_id, name=name, target_sha=sha or "", source="github"))
        edges.append(_edge("HAS_TAG", "GitRepository", repo_id, "GitTag", tag_id))
        if sha:
            # Emit a placeholder commit for the tag target (as the PR SHAs do above), so TAGS_COMMIT
            # isn't silently dropped by merge_edges when the target isn't present locally.
            nodes.append(_node("GitCommit", f"{repo_id}/commit/{sha}", sha=sha, source="github"))
            edges.append(_edge("TAGS_COMMIT", "GitTag", tag_id, "GitCommit", f"{repo_id}/commit/{sha}"))
    return nodes, edges


_HEX_SHA = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")

# A commit's check suites + their runs + the publishing app. `first:` caps a pathological commit
# (>20 suites, or a CI matrix >100 runs in one suite); normal commits have one suite and a handful of runs.
_CHECK_FRAGMENT = """
fragment CS on Commit {
  oid
  checkSuites(first: 10) { nodes {
    databaseId status conclusion createdAt updatedAt
    app { databaseId slug name url }
    checkRuns(first: 50) { nodes { databaseId name status conclusion detailsUrl startedAt completedAt } }
  } }
}"""


def _github_checks(owner: str, name: str, repo_id: str, shas) -> tuple[list[GraphNode], list[GraphEdge]]:
    """Collect check suites/runs for the given commit SHAs. The caller passes EVERY ingested commit, so
    CI data covers the whole history. With a recycled gh token this batches ~20 commits per GraphQL query
    and runs the batches in parallel (one round-trip per ~20 commits, instead of one REST call per commit);
    without a token it falls back to the anonymous per-SHA REST Checks endpoint (serial, rate-limited).
    Check runs are provider-neutral: GitHub Actions and third-party GitHub Apps share the shape."""
    sha_list = sorted({str(s) for s in shas if s and _HEX_SHA.match(str(s))})
    if not sha_list:
        return [], []
    if _github_token():
        return _github_checks_graphql(owner, name, repo_id, sha_list)
    return _github_checks_rest(owner, name, repo_id, sha_list)


def _github_checks_graphql(owner: str, name: str, repo_id: str, sha_list: list[str], *,
                           chunk: int = 10, workers: int = 8) -> tuple[list[GraphNode], list[GraphEdge]]:
    chunks = [sha_list[i:i + chunk] for i in range(0, len(sha_list), chunk)]

    def fetch(chunk_shas: list[str]) -> dict:
        fields = "\n".join(f'    c{i}: object(oid: "{sha}") {{ ...CS }}' for i, sha in enumerate(chunk_shas))
        query = f"query($o:String!,$n:String!){{ repository(owner:$o,name:$n){{\n{fields}\n}} }}\n{_CHECK_FRAGMENT}"
        return _graphql(query, {"o": owner, "n": name})

    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    seen_suites: set[str] = set()
    seen_runs: set[str] = set()
    seen_apps: set[str] = set()
    with ThreadPoolExecutor(max_workers=min(workers, len(chunks))) as pool:
        results = list(pool.map(fetch, chunks))
    for data in results:
        for commit in ((data or {}).get("repository") or {}).values():
            if not isinstance(commit, dict):
                continue  # a null alias (the oid is not a commit in the public remote)
            sha = commit.get("oid") or ""
            commit_node = f"{repo_id}/commit/{sha}"
            for suite in ((commit.get("checkSuites") or {}).get("nodes") or []):
                suite_db = suite.get("databaseId")
                if suite_db is None:
                    continue
                suite_key = str(suite_db)
                suite_node = f"{repo_id}/check-suite/{suite_key}"
                app = suite.get("app") or {}
                app_db = app.get("databaseId")
                app_node = f"{repo_id}/app/{app_db}" if app_db is not None else ""
                if suite_key not in seen_suites:
                    seen_suites.add(suite_key)
                    nodes.append(_node("GitCheckSuite", suite_node, suite_id=suite_key, head_sha=sha,
                                       status=suite.get("status") or "", conclusion=suite.get("conclusion") or "",
                                       created_at=suite.get("createdAt") or "", updated_at=suite.get("updatedAt") or ""))
                    edges.append(_edge("HAS_CHECK_SUITE", "GitCommit", commit_node, "GitCheckSuite", suite_node))
                if app_db is not None and str(app_db) not in seen_apps:
                    seen_apps.add(str(app_db))
                    nodes.append(_node("GitHubApp", app_node, app_id=str(app_db), slug=app.get("slug") or "",
                                       name=app.get("name") or "", url=app.get("url") or ""))
                for run in ((suite.get("checkRuns") or {}).get("nodes") or []):
                    run_db = run.get("databaseId")
                    if run_db is None or str(run_db) in seen_runs:
                        continue
                    seen_runs.add(str(run_db))
                    run_node = f"{repo_id}/check-run/{run_db}"
                    nodes.append(_node("GitCheckRun", run_node, run_id=str(run_db), name=run.get("name") or "",
                                       status=run.get("status") or "", conclusion=run.get("conclusion") or "",
                                       head_sha=sha, details_url=run.get("detailsUrl") or "",
                                       started_at=run.get("startedAt") or "", completed_at=run.get("completedAt") or ""))
                    edges.append(_edge("HAS_CHECK_RUN", "GitCheckSuite", suite_node, "GitCheckRun", run_node))
                    if app_node:
                        edges.append(_edge("PROVIDED_BY", "GitCheckRun", run_node, "GitHubApp", app_node))
    return nodes, edges


def _github_checks_rest(owner: str, name: str, repo_id: str, sha_list: list[str]) -> tuple[list[GraphNode], list[GraphEdge]]:
    """Anonymous fallback: one REST Checks call per SHA, kept serial (the anonymous API is rate-limited)."""
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    seen_runs: set[str] = set()
    seen_suites: set[str] = set()
    seen_apps: set[str] = set()
    for sha in sha_list:
        try:
            response = _api_pages(f"repos/{owner}/{name}/commits/{sha}/check-runs?per_page=100")
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 422):
                # The local checkout can contain refs not present in the public remote. Such a
                # ref has no public Checks API result; continue collecting the other SHAs and
                # preserve the issues/PRs/releases already fetched for this repository.
                logger.info("No public check data for commit %s (GitHub HTTP %s)", sha, exc.code)
                continue
            raise
        for page in response:
            for run in page.get("check_runs", []) if isinstance(page, dict) else []:
                run_id = run.get("id")
                if run_id is None:
                    continue
                run_key = str(run_id)
                run_node_id = f"{repo_id}/check-run/{run_key}"
                suite = run.get("check_suite") or {}
                suite_id = suite.get("id")
                suite_node_id = f"{repo_id}/check-suite/{suite_id}" if suite_id is not None else ""
                run_sha = run.get("head_sha") or sha
                if suite_id is not None and str(suite_id) not in seen_suites:
                    seen_suites.add(str(suite_id))
                    nodes.append(_node("GitCheckSuite", suite_node_id, suite_id=str(suite_id),
                                       head_sha=run_sha, status=suite.get("status", ""),
                                       conclusion=suite.get("conclusion") or "",
                                       before=suite.get("before") or "", after=suite.get("after") or "",
                                       created_at=suite.get("created_at") or "",
                                       updated_at=suite.get("updated_at") or ""))
                    edges.append(_edge("HAS_CHECK_SUITE", "GitCommit", f"{repo_id}/commit/{run_sha}",
                                       "GitCheckSuite", suite_node_id))
                if run_key not in seen_runs:
                    seen_runs.add(run_key)
                    app = run.get("app") or {}
                    app_id = app.get("id")
                    app_node_id = f"{repo_id}/app/{app_id}" if app_id is not None else ""
                    nodes.append(_node("GitCheckRun", run_node_id, run_id=run_key,
                                       name=run.get("name", ""), status=run.get("status", ""),
                                       conclusion=run.get("conclusion") or "", head_sha=run_sha,
                                       details_url=run.get("details_url") or run.get("html_url", ""),
                                       started_at=run.get("started_at") or "",
                                       completed_at=run.get("completed_at") or ""))
                    if suite_node_id:
                        edges.append(_edge("HAS_CHECK_RUN", "GitCheckSuite", suite_node_id,
                                           "GitCheckRun", run_node_id))
                    if app_id is not None:
                        if str(app_id) not in seen_apps:
                            seen_apps.add(str(app_id))
                            nodes.append(_node("GitHubApp", app_node_id, app_id=str(app_id),
                                               slug=app.get("slug", ""), name=app.get("name", ""),
                                               url=app.get("html_url", "")))
                        edges.append(_edge("PROVIDED_BY", "GitCheckRun", run_node_id,
                                           "GitHubApp", app_node_id))
    return nodes, edges


_AUTHOR_FRAGMENT = "fragment AU on Commit { oid author { user { login } } committer { user { login } } }"


def _github_commit_logins(owner: str, name: str, shas) -> dict[str, dict]:
    """Map each commit SHA to its GitHub author/committer login, when the commit's email is linked to a
    GitHub account. This lets commit authorship UNIFY onto the SAME GitUser node that opens PRs/issues/
    releases (keyed `github:<login>`), instead of a second node keyed by git email -- no duplicate identity
    per person. Batched GraphQL in parallel, like the checks. Best-effort: returns {} without a token or on
    error, so commit ingestion still works offline (it then keys GitUsers by git email as before)."""
    sha_list = sorted({str(s) for s in shas if s and _HEX_SHA.match(str(s))})
    if not sha_list or not _github_token():
        return {}
    chunks = [sha_list[i:i + 50] for i in range(0, len(sha_list), 50)]

    def fetch(chunk_shas: list[str]) -> dict:
        fields = "\n".join(f'    c{i}: object(oid: "{sha}") {{ ...AU }}' for i, sha in enumerate(chunk_shas))
        query = f"query($o:String!,$n:String!){{ repository(owner:$o,name:$n){{\n{fields}\n}} }}\n{_AUTHOR_FRAGMENT}"
        try:
            return _graphql(query, {"o": owner, "n": name})
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError, PermissionError):
            return {}

    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(chunks))) as pool:
        results = list(pool.map(fetch, chunks))
    for data in results:
        for commit in ((data or {}).get("repository") or {}).values():
            if not isinstance(commit, dict) or not commit.get("oid"):
                continue
            entry = {}
            author_login = ((commit.get("author") or {}).get("user") or {}).get("login")
            committer_login = ((commit.get("committer") or {}).get("user") or {}).get("login")
            if author_login:
                entry["author"] = author_login
            if committer_login:
                entry["committer"] = committer_login
            if entry:
                out[commit["oid"]] = entry
    return out


def _commit_user(logins: dict, hexsha: str, role: str, git_email: str | None,
                 git_name: str | None) -> tuple[str, str, str]:
    """Resolve a commit's author/committer to a GitUser (identity, display, source). Prefer the GitHub
    login (unifies with PR/issue/release authors); otherwise fall back to the git email/name."""
    login = (logins.get(hexsha) or {}).get(role)
    if login:
        return f"github:{login}", login, "github"
    return (git_email or git_name or ""), (git_name or git_email or ""), "git"


def sync_git_info(
    writer: GraphWriter,
    repo_path: str | Path,
    *,
    source_uri: str | None = None,
    force_remote: bool = False,
) -> dict:
    """Idempotently ingest all locally reachable commits/tags and public GitHub issues,
    pull requests, releases, and tags. Remote API failures leave local Git data intact."""
    repo = git.Repo(str(repo_path))
    canonical, github = _canonical_repo(repo, source_uri or str(repo_path))
    source_candidate = Path(source_uri).expanduser() if source_uri else Path(repo_path)
    if source_candidate.exists():
        source_path = str(source_candidate.resolve())
    elif repo.working_tree_dir:
        source_path = str(Path(repo.working_tree_dir).resolve())
    else:
        source_path = str(source_uri or repo_path)
    if not github:
        _unlink_checkout(writer, source_path)
        logger.info("Git information skipped for %s: no verifiable public GitHub remote", canonical)
        return {"repository": canonical, "skipped": "public GitHub remote not identified"}
    prospective_repo_id = f"github://{github[0]}/{github[1]}"
    writer.setup_schema(NODE_SCHEMAS)
    checkout_id = _checkout_id(source_path)
    linked_before_check = writer.ro_query(
        "MATCH (:GitCheckout {id: $id})-[:USES_REPOSITORY]->(r:GitRepository) RETURN r.id",
        {"id": checkout_id},
    ).result_set
    try:
        default_branch = _verify_public_github(*github)
    except PermissionError as exc:
        _unlink_checkout(writer, source_path)
        logger.warning("Git information skipped for %s: public visibility check failed (%s)", canonical, exc)
        return {"repository": canonical, "skipped": "public visibility check failed"}
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        # A 404/451 means the repo is gone or has turned private (for anonymous access) -- that's a
        # failed visibility check, so unlink the now-leaked provenance, exactly like PermissionError.
        # Everything else (5xx, timeouts, connection drops) is a transient outage: keep data already
        # collected from this same public repo -- but if the origin changed, unlink the stale repo.
        gone_private = isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 451)
        if gone_private or any(old_id != prospective_repo_id for (old_id,) in linked_before_check):
            _unlink_checkout(writer, source_path)
        logger.warning("Git information skipped for %s: public visibility check failed (%s)", canonical, exc)
        return {"repository": canonical, "skipped": "public visibility check failed"}

    repo_id = prospective_repo_id
    linked = writer.ro_query(
        "MATCH (:GitCheckout {id: $id})-[:USES_REPOSITORY]->(r:GitRepository) RETURN r.id",
        {"id": checkout_id},
    ).result_set
    if any(old_id != repo_id for (old_id,) in linked):
        _unlink_checkout(writer, source_path)
    legacy_repo_id = _repo_id_for_source(writer, source_path)
    if legacy_repo_id and legacy_repo_id != repo_id:
        linked_elsewhere = writer.ro_query(
            "MATCH (:GitCheckout)-[:USES_REPOSITORY]->(r:GitRepository {id: $id}) RETURN count(r)",
            {"id": legacy_repo_id},
        ).result_set
        if not linked_elsewhere or not linked_elsewhere[0][0]:
            _delete_repo_subgraph(writer, legacy_repo_id)

    repo_node = _node("GitRepository", repo_id, name=canonical.rstrip("/").rsplit("/", 1)[-1],
                      canonical_url=canonical, provider="github", source_path=source_path)
    writer.merge_node(repo_node)
    checkout_node = _node("GitCheckout", checkout_id, source_path=source_path)
    writer.merge_node(checkout_node)
    writer.merge_edge(_edge("USES_REPOSITORY", "GitCheckout", checkout_id, "GitRepository", repo_id))

    state_rows = writer.ro_query(
        "MATCH (r:GitRepository {id: $id}) RETURN r.branch_tips, r.github_synced_at", {"id": repo_id}
    ).result_set
    previous_tips = json.loads(state_rows[0][0]) if state_rows and state_rows[0][0] else {}
    previous_remote_sync = state_rows[0][1] if state_rows else None
    # Track ALL refs (local branches + remote-tracking + tags), keyed by ref path, not just local
    # branches -- so the incremental cursor covers the same scope as the initial `--all` walk.
    # Otherwise fetched remote-tracking or tag-only commits that didn't move a local branch head are
    # never collected on a later sync. (Keys changed from branch name to ref path; the first sync
    # after this ships re-walks each ref once, which is idempotent.)
    repo_dir = _git_dir_for_repo(repo)
    all_refs = _list_refs(repo_dir)
    current_tips: dict[str, str] = {refname: sha for refname, sha in all_refs if sha}

    def commits_to_add():
        seen: set[str] = set()
        if not previous_tips:
            for commit in _iter_commits(repo_dir, "--all"):
                if commit.hexsha not in seen:
                    seen.add(commit.hexsha)
                    yield commit
            return
        for branch_name, tip in current_tips.items():
            old_tip = previous_tips.get(branch_name)
            if old_tip == tip:
                continue
            try:
                revspec = f"{old_tip}..{tip}" if old_tip and _is_ancestor(repo_dir, old_tip, tip) else tip
                walk = _iter_commits(repo_dir, revspec)
            except (subprocess.CalledProcessError, git.GitCommandError):
                walk = _iter_commits(repo_dir, tip)
            for commit in walk:
                if commit.hexsha not in seen:
                    seen.add(commit.hexsha)
                    yield commit

    # Commit histories can be very large. Stream nodes first, then edges (edge MERGE needs
    # both endpoints to exist); this bounds working memory independently of history length.
    commit_count = 0
    node_batch: list[GraphNode] = []
    user_ids_seen: set[str] = set()
    file_targets = _code_file_index(writer, source_uri or source_path, canonical)
    commits = list(commits_to_add())
    file_changes_by_sha = _batch_commit_file_changes(repo, commits)
    commit_logins = _github_commit_logins(github[0], github[1], [c.hexsha for c in commits])

    for commit in commits:
        cid = f"{repo_id}/commit/{commit.hexsha}"
        changes = file_changes_by_sha.get(commit.hexsha, [])
        node_batch.append(_node("GitCommit", cid, sha=commit.hexsha, message=commit.message,
                                authored_at=commit.authored_at,
                                committed_at=commit.committed_at,
                                summary=commit.summary, parents=list(commit.parents),
                                changed_files=json.dumps(changes, separators=(",", ":"))))
        for role, git_email, git_name in (("author", commit.author_email, commit.author_name),
                                          ("committer", commit.committer_email, commit.committer_name)):
            identity, display, source = _commit_user(commit_logins, commit.hexsha, role, git_email, git_name)
            if not identity:
                continue
            user_id = f"{repo_id}/user/{urllib.parse.quote(identity, safe='')}"
            if user_id not in user_ids_seen:
                user_ids_seen.add(user_id)
                node_batch.append(_node("GitUser", user_id, identity=identity, name=display, source=source))
        commit_count += 1
        if len(node_batch) >= 2000:
            writer.merge_nodes(node_batch)
            node_batch.clear()
    if node_batch:
        writer.merge_nodes(node_batch)

    edge_batch: list[GraphEdge] = []
    for commit in commits:
        cid = f"{repo_id}/commit/{commit.hexsha}"
        edge_batch.append(_edge("HAS_COMMIT", "GitRepository", repo_id, "GitCommit", cid))
        for rel, role, git_email, git_name in (
            ("AUTHORED", "author", commit.author_email, commit.author_name),
            ("COMMITTED", "committer", commit.committer_email, commit.committer_name),
        ):
            identity, _display, _source = _commit_user(commit_logins, commit.hexsha, role, git_email, git_name)
            if not identity:
                continue
            user_id = f"{repo_id}/user/{urllib.parse.quote(identity, safe='')}"
            edge_batch.append(_edge(rel, "GitCommit", cid, "GitUser", user_id))
        for parent_sha in commit.parents:
            edge_batch.append(_edge("PARENT_COMMIT", "GitCommit", cid, "GitCommit",
                                    f"{repo_id}/commit/{parent_sha}"))
        for change in file_changes_by_sha[commit.hexsha]:
            properties = {
                "change_type": change["change_type"],
            }
            path = change["path"]
            edge_batch.extend(_edge("CHANGED", "GitCommit", cid, label, target_id, **properties)
                              for label, target_id in file_targets.get(path, ()))
        if len(edge_batch) >= 2000:
            writer.merge_edges(edge_batch)
            edge_batch.clear()

    local_tags = [(refname.removeprefix("refs/tags/"), sha)
                  for refname, sha in all_refs if refname.startswith("refs/tags/")]
    local_heads = [(refname.removeprefix("refs/heads/"), sha)
                   for refname, sha in all_refs if refname.startswith("refs/heads/") and sha]
    ref_nodes, ref_edges = [], []
    # A ref can move (A->B); merge_edges only ADDS B's edge, leaving the stale edge to A behind, which
    # accumulates on every resync of a moved ref. Delete the current refs' prior target edges before
    # re-adding, so each ends with exactly one target. Local tags: delete just these tags' TAGS_COMMIT
    # (leaves github-only tags' edges intact when a local tag counterpart is re-added here anyway).
    local_tag_ids = [f"{repo_id}/tag/{urllib.parse.quote(name, safe='')}" for name, _ in local_tags]
    # Serial 2000-id slices: a repo's tag list is repo-sized, and a list-membership test costs ~ list
    # size per row on newer FalkorDB engines (#975).
    write_chunked(writer, "MATCH (t:GitTag)-[e:TAGS_COMMIT]->() WHERE t.id IN $ids DELETE e",
                  {"ids": local_tag_ids}, "ids")
    # Branches are fully re-enumerated from local_heads below, so drop all of this repo's branch target
    # edges up front and re-add the current set.
    writer.query(
        "MATCH (:GitRepository {id: $repo})-[:HAS_BRANCH]->(:GitBranch)-[e:POINTS_TO_COMMIT]->() DELETE e",
        {"repo": repo_id},
    )
    for tag_name, target in local_tags:
        if not target:
            continue  # a tag pointing at a tree/blob (not a commit) -- no TAGS_COMMIT edge, don't abort
        tag_id = f"{repo_id}/tag/{urllib.parse.quote(tag_name, safe='')}"
        ref_nodes.append(_node("GitTag", tag_id, name=tag_name, target_sha=target, source="git"))
        ref_edges.extend((
            _edge("HAS_TAG", "GitRepository", repo_id, "GitTag", tag_id),
            _edge("TAGS_COMMIT", "GitTag", tag_id, "GitCommit", f"{repo_id}/commit/{target}"),
        ))
    for branch_name, target in local_heads:
        branch_id = f"{repo_id}/branch/{urllib.parse.quote(branch_name, safe='')}"
        ref_nodes.append(_node("GitBranch", branch_id, name=branch_name, target_sha=target))
        ref_edges.extend((
            _edge("HAS_BRANCH", "GitRepository", repo_id, "GitBranch", branch_id),
            _edge("POINTS_TO_COMMIT", "GitBranch", branch_id, "GitCommit", f"{repo_id}/commit/{target}"),
        ))
    if ref_nodes:
        writer.merge_nodes(ref_nodes)
    edge_batch.extend(ref_edges)
    if edge_batch:
        writer.merge_edges(edge_batch)

    remote_stats = {"issues": 0, "pull_requests": 0, "releases": 0, "github_tags": 0,
                    "check_suites": 0, "check_runs": 0}
    remote_due = force_remote or not previous_remote_sync
    if previous_remote_sync and not force_remote:
        try:
            remote_due = datetime.now(UTC) - datetime.fromisoformat(previous_remote_sync) >= timedelta(days=1)
        except ValueError:
            remote_due = True
    remote_synced_at = previous_remote_sync
    if remote_due:
        _remote_errs = (urllib.error.URLError, TimeoutError, PermissionError, ValueError, json.JSONDecodeError)
        try:
            remote_nodes, remote_edges = _github_metadata(*github, repo_id, default_branch)
            # Persist metadata FIRST so a later Checks failure can't discard it (batched writes).
            _replace_github_issue_edges(writer, repo_id)
            writer.merge_nodes(remote_nodes)
            writer.merge_edges(remote_edges)
            remote_stats.update({
                "issues": sum(n.label == "GitIssue" for n in remote_nodes),
                "pull_requests": sum(n.label == "GitPullRequest" for n in remote_nodes),
                "releases": sum(n.label == "GitRelease" for n in remote_nodes),
                "github_tags": sum(n.label == "GitTag" and n.properties.get("source") == "github" for n in remote_nodes),
            })
            remote_synced_at = datetime.now(UTC).isoformat()
        except _remote_errs as exc:
            logger.warning("GitHub metadata was skipped for %s: %s", canonical, exc)
            remote_nodes = []
        else:
            # Checks fetch+write runs SEPARATELY: on a big repo the anonymous 60/hr budget can exhaust
            # mid-way, and that must NOT roll back the metadata already written above.
            try:
                check_shas = {commit.hexsha for commit in commits}   # CI for EVERY ingested commit
                check_shas.update(current_tips.values())
                check_shas.update(
                    str(node.properties.get("head_sha")) for node in remote_nodes
                    if node.label == "GitPullRequest" and node.properties.get("head_sha")
                )
                check_nodes, check_edges = _github_checks(*github, repo_id, check_shas)
                writer.merge_nodes(check_nodes)
                writer.merge_edges(check_edges)
                remote_stats["check_suites"] = sum(n.label == "GitCheckSuite" for n in check_nodes)
                remote_stats["check_runs"] = sum(n.label == "GitCheckRun" for n in check_nodes)
            except _remote_errs as exc:
                logger.warning("GitHub checks were skipped for %s (metadata kept): %s", canonical, exc)

    writer.merge_node(_node("GitRepository", repo_id, name=canonical.rstrip("/").rsplit("/", 1)[-1],
                            canonical_url=canonical, provider="github", source_path=source_path,
                            branch_tips=json.dumps(current_tips, sort_keys=True),
                            github_synced_at=remote_synced_at or ""))
    return {"repository": canonical, "commits": commit_count, "users": len(user_ids_seen),
            "tags": len(local_tags) + remote_stats["github_tags"], **remote_stats}
