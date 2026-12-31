"""Unit tests for GitRepoCache -- a real local git repo built with GitPython in
tmp_path, no network needed. Covers ref resolution (branch/tag/sha/default),
tree listing, blob reading, and excluded-directory filtering."""

from __future__ import annotations

import os
import subprocess

import git
import pytest
from auryn.core.git_source import GitRepoCache, clean_git_env


@pytest.fixture
def origin_repo(tmp_path):
    """A small real git repo: two commits on main (including a nested file and a
    file under an excluded "obj" directory), plus a divergent "feature" branch
    and a tag -- enough to exercise every resolution path GitRepoCache supports."""
    origin_path = tmp_path / "origin"
    repo = git.Repo.init(str(origin_path), initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "Test")

    (origin_path / "a.cs").write_text("class A {}")
    repo.index.add(["a.cs"])
    repo.index.commit("first commit")

    (origin_path / "sub").mkdir()
    (origin_path / "sub" / "b.cs").write_text("class B {}")
    (origin_path / "obj").mkdir()
    (origin_path / "obj" / "Generated.cs").write_text("class ShouldBeExcluded {}")
    repo.index.add(["sub/b.cs", "obj/Generated.cs"])
    repo.index.commit("second commit")
    repo.create_tag("v1.0")

    repo.git.checkout("-b", "feature")
    (origin_path / "c.cs").write_text("class C {}")
    repo.index.add(["c.cs"])
    repo.index.commit("feature commit")
    repo.git.checkout("main")

    return origin_path


@pytest.fixture
def cache(origin_repo, tmp_path):
    c = GitRepoCache(str(origin_repo), tmp_path / "cache")
    c.fetch()
    return c


def test_default_ref_resolves_to_the_remotes_current_default_branch(cache):
    assert cache.default_ref() == "main"


def test_resolve_ref_none_resolves_to_default_branch_tip(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    assert cache.resolve_ref(None) == origin.commit("main").hexsha


def test_resolve_ref_accepts_a_branch_name(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    assert cache.resolve_ref("feature") == origin.commit("feature").hexsha


def test_resolve_ref_accepts_a_tag(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    assert cache.resolve_ref("v1.0") == origin.commit("v1.0").hexsha


def test_resolve_ref_accepts_a_raw_sha(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    sha = origin.commit("main").hexsha
    assert cache.resolve_ref(sha) == sha


def test_resolve_ref_raises_value_error_not_gitpythons_own_exception_for_an_unknown_ref(cache):
    with pytest.raises(ValueError, match="not-a-real-ref"):
        cache.resolve_ref("not-a-real-ref")


def test_fetch_picks_up_new_commits_pushed_to_the_default_branch(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    (origin_repo / "a.cs").write_text("class A { /* changed */ }")
    origin.index.add(["a.cs"])
    origin.index.commit("third commit")

    cache.fetch()

    assert cache.resolve_ref(None) == origin.commit("main").hexsha


def test_default_ref_reflects_a_remote_default_branch_change_not_the_stale_local_head(cache, origin_repo):
    # The bare clone's own HEAD only reflects the default branch as of clone time
    # -- default_ref() must re-resolve live against the remote, not trust it.
    origin = git.Repo(str(origin_repo))
    origin.git.symbolic_ref("HEAD", "refs/heads/feature")
    try:
        assert cache.default_ref() == "feature"
    finally:
        origin.git.symbolic_ref("HEAD", "refs/heads/main")


def test_list_refs_returns_every_branch_and_tag_and_the_default(cache):
    refs = cache.list_refs()

    assert set(refs["branches"]) == {"main", "feature"}
    assert refs["tags"] == ["v1.0"]
    assert refs["default_branch"] == "main"


def test_list_refs_picks_up_a_branch_pushed_after_the_last_fetch(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    origin.git.checkout("-b", "brand-new-branch")
    origin.git.checkout("main")

    refs = cache.list_refs()

    assert "brand-new-branch" in refs["branches"]


def test_list_files_filters_by_suffix_and_excludes_configured_directories(cache):
    sha = cache.resolve_ref("main")
    files = dict(cache.list_files(sha, ".cs", {"obj"}))

    assert set(files) == {"a.cs", "sub/b.cs"}


def test_list_files_at_an_earlier_commit_reflects_that_commits_own_tree(cache, origin_repo):
    origin = git.Repo(str(origin_repo))
    first_commit_sha = list(origin.iter_commits("main"))[-1].hexsha

    files = dict(cache.list_files(first_commit_sha, ".cs", {"obj"}))
    assert set(files) == {"a.cs"}


def test_read_blob_returns_the_exact_content(cache):
    sha = cache.resolve_ref("main")
    files = dict(cache.list_files(sha, ".cs", {"obj"}))
    content = cache.read_blob(files["sub/b.cs"])
    assert content == b"class B {}"


def test_diff_changed_files_never_runs_a_sha_as_an_option(cache, origin_repo, tmp_path):
    """`old_sha` is the commit read back from the graph: a value there that starts with `-` must
    fail as a bad revision (-> the caller's full-resync fallback), not run as a git option. A real
    sha still diffs."""
    victim = tmp_path / "victim.txt"
    with pytest.raises(git.GitCommandError):
        cache.diff_changed_files(f"--output={victim}", cache.resolve_ref("main"), ".cs")
    assert not victim.exists()

    first_commit_sha = list(git.Repo(str(origin_repo)).iter_commits("main"))[-1].hexsha
    changes = cache.diff_changed_files(first_commit_sha, cache.resolve_ref("main"), ".cs")
    assert (sorted(changes["added"]), changes["modified"]) == (["obj/Generated.cs", "sub/b.cs"], [])


def test_two_repositories_ingested_as_dot_get_their_own_clone(tmp_path, monkeypatch):
    """`ingest repo .` from two repositories: "." names a different one in each folder, so the
    clone cache is keyed by the real path (a shared key fetched the first repo's commits for the
    second, whose own were then "missing")."""
    shas = {}
    for name in ("a", "b"):
        repo = git.Repo.init(tmp_path / name)
        (tmp_path / name / "f.txt").write_text(name)
        repo.index.add(["f.txt"])
        shas[name] = repo.index.commit(name).hexsha
    for name in ("a", "b"):
        monkeypatch.chdir(tmp_path / name)
        cache = GitRepoCache(".", tmp_path / "cache")
        cache.fetch()
        assert cache.resolve_ref(shas[name]) == shas[name]


def test_blob_reads_reuse_one_repo_and_the_cache_still_pickles(cache, origin_repo):
    import pickle

    sha = cache.resolve_ref(None)
    blob = next(b for _p, b in cache.list_files(sha, ".cs", set()))
    first = cache._reader()
    assert cache.read_blob(blob) == cache.read_blob(blob)
    assert cache._reader() is first  # one cat-file process, not one per read
    clone = pickle.loads(pickle.dumps(cache))
    assert clone.read_blob(blob) == cache.read_blob(blob)


def _init_sha256_repo(repo_dir):
    base_env = clean_git_env()
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--object-format=sha256", "-b", "main"],
        cwd=repo_dir,
        env=base_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, env=base_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, env=base_env, check=True, capture_output=True)
    env1 = {**base_env, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    (repo_dir / "main.rs").write_bytes(b"fn main() {}\n")
    subprocess.run(["git", "add", "main.rs"], cwd=repo_dir, env=base_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "first"], cwd=repo_dir, env=env1, check=True, capture_output=True)
    first_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=base_env, text=True).strip()
    subprocess.run(["git", "tag", "v1.0"], cwd=repo_dir, env=base_env, check=True, capture_output=True)

    env2 = {**base_env, "GIT_AUTHOR_DATE": "2026-01-02T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-02T00:00:00Z"}
    (repo_dir / "sub").mkdir()
    (repo_dir / "sub" / "lib.rs").write_bytes(b"pub fn f() {}\n")
    (repo_dir / "big.rs").write_bytes(b"fn big() {}\n" * 10000)
    (repo_dir / "gen.rs").write_bytes(b"// Code generated by tool. DO NOT EDIT.\nfn g() {}\n")
    subprocess.run(["git", "add", "sub/lib.rs", "big.rs", "gen.rs"], cwd=repo_dir, env=base_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "second"], cwd=repo_dir, env=env2, check=True, capture_output=True)
    second_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=base_env, text=True).strip()
    subprocess.run(["git", "tag", "-a", "v2.0", "-m", "release v2.0"], cwd=repo_dir, env=env2, check=True, capture_output=True)
    # Branch and tag sharing a name must keep their plain short names.
    subprocess.run(["git", "tag", "same", first_sha], cwd=repo_dir, env=env1, check=True, capture_output=True)
    subprocess.run(["git", "branch", "same", first_sha], cwd=repo_dir, env=base_env, check=True, capture_output=True)
    subprocess.run(["git", "branch", "u\u2028sep", first_sha], cwd=repo_dir, env=base_env, check=True, capture_output=True)
    return first_sha, second_sha


def test_sha256_repository_resolve_list_diff_and_read(tmp_path, monkeypatch):
    # SHA-256 pack .keep filenames exceed Windows MAX_PATH inside pytest's tmp_path.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.longpaths")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    origin = tmp_path / "sha256_origin"
    first_sha, second_sha = _init_sha256_repo(origin)
    assert len(second_sha) == 64

    victim = tmp_path / "should-not-exist"
    cache = GitRepoCache(str(origin), tmp_path / "cache")
    assert cache.resolve_ref("HEAD") == second_sha
    assert cache.resolve_ref(None) == second_sha
    assert cache.resolve_ref(second_sha) == second_sha
    assert cache.resolve_ref(second_sha[:12]) == second_sha
    assert cache.resolve_ref("v1.0") == first_sha
    assert cache.resolve_ref("v2.0") == second_sha
    with pytest.raises(ValueError, match="no-such-ref"):
        cache.resolve_ref("no-such-ref")
    with pytest.raises(ValueError, match="--output"):
        cache.resolve_ref(f"--output={victim}")
    assert not victim.exists()

    refs = cache.list_refs()
    assert refs["branches"][0] == "main"
    assert len(refs["branches"]) == 3
    assert set(refs["branches"]) == {"main", "same", "u\u2028sep"}
    assert refs["tags"] == ["v2.0", "same", "v1.0"] or refs["tags"] == ["v2.0", "v1.0", "same"]
    assert refs["default_branch"] == "main"

    files = dict(cache.list_files(second_sha, ".rs", set()))
    assert set(files) == {"main.rs", "sub/lib.rs", "big.rs"}
    assert cache.read_blob(files["main.rs"]) == b"fn main() {}\n"
    assert cache.read_blob(files["sub/lib.rs"]) == b"pub fn f() {}\n"
    assert len(cache.read_blob(files["big.rs"])) == 120000
    with pytest.raises(KeyError):
        cache.read_blob("0" * 64)
    with pytest.raises(ValueError, match="Invalid git object id"):
        cache.read_blob("not-a-hex-oid")

    # Restart cleanly if the persistent cat-file subprocess dies.
    old_reader = cache._reader()
    old_reader._proc.kill()
    old_reader._proc.wait()
    assert cache.read_blob(files["main.rs"]) == b"fn main() {}\n"
    assert cache._reader() is not old_reader

    changes = cache.diff_changed_files(first_sha, second_sha, ".rs")
    assert sorted(changes["added"]) == ["big.rs", "gen.rs", "sub/lib.rs"]
    assert changes["modified"] == []

    # Verify a non-local bare clone of a SHA-256 repo also works via fetch/list_files/read_blob.
    bare_cache = GitRepoCache(f"file://{origin}", tmp_path / "bare_cache")
    bare_cache.fetch()
    assert bare_cache.resolve_ref("main") == second_sha
    bare_files = dict(bare_cache.list_files(second_sha, ".rs", set()))
    assert bare_cache.read_blob(bare_files["sub/lib.rs"]) == b"pub fn f() {}\n"


def test_resolve_ref_preserves_git_error_on_non_unknown_failure(cache, monkeypatch):
    def fake_corrupt(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 128, stdout="", stderr="fatal: loose object deadbeef is corrupt\n")

    monkeypatch.setattr("auryn.core.git_source.subprocess.run", fake_corrupt)
    with pytest.raises(RuntimeError, match="loose object deadbeef is corrupt"):
        cache.resolve_ref("main")

    def fake_non_commit(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0],
            1,
            stdout="",
            stderr="error: deadbeef^{commit}: expected commit type, but the object dereferences to tree type\n",
        )

    monkeypatch.setattr("auryn.core.git_source.subprocess.run", fake_non_commit)
    with pytest.raises(ValueError, match="deadbeef"):
        cache.resolve_ref("deadbeef")

    def fake_empty(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="\n", stderr="")

    monkeypatch.setattr("auryn.core.git_source.subprocess.run", fake_empty)
    with pytest.raises(ValueError, match="main"):
        cache.resolve_ref("main")


def _git(repo_dir, *args, env=None):
    return subprocess.run(["git", *args], cwd=repo_dir, env=env or clean_git_env(), check=True,
                          capture_output=True).stdout.decode().strip()


def test_list_refs_sorts_a_tag_of_a_tag_by_its_commit(tmp_path):
    """`%(*committerdate)` peels one level only on older git: a tag of an annotated tag still sorts
    by the commit it leads to (as `repo.commit(name)` did), not last."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    for day, name in ((1, "old"), (2, "new")):
        env = {**clean_git_env(), "GIT_AUTHOR_DATE": f"2026-01-0{day}T00:00:00Z", "GIT_COMMITTER_DATE": f"2026-01-0{day}T00:00:00Z"}
        (repo / "f.txt").write_text(name)
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-qm", name, env=env)
        _git(repo, "tag", "-a", name, "-m", name, env=env)
    _git(repo, "tag", "-a", "outer", "-m", "outer", "new")  # a tag of the annotated tag `new`
    _git(repo, "tag", "-a", "tree", "-m", "tree", "HEAD^{tree}")  # leads to no commit
    cache = GitRepoCache(str(repo), tmp_path / "cache")
    tags = cache.list_refs()["tags"]
    assert tags.index("outer") < tags.index("old") and tags.index("new") < tags.index("old")
    assert tags[-1] == "tree"
    times = cache._commit_times(["refs/tags/tree", "refs/tags/outer", "refs/tags/missing", "refs/tags/new"])
    assert times["refs/tags/outer"] == times["refs/tags/new"] and set(times) == {"refs/tags/outer", "refs/tags/new"}


def test_list_refs_keeps_a_branch_name_that_is_not_utf8(tmp_path):
    """A name git allows but UTF-8 can't decode is listed as its bytes (surrogateescape), so the
    listed name resolves again -- not replaced by U+FFFD."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "x")
    sha = _git(repo, "rev-parse", "HEAD")
    # (packed-refs: a loose ref would be a file name the file system may refuse)
    (repo / ".git" / "packed-refs").write_bytes(b"# pack-refs with: peeled fully-peeled sorted \n"
                                                + sha.encode() + b" refs/heads/br-\xff\n")
    cache = GitRepoCache(str(repo), tmp_path / "cache")
    name = b"br-\xff".decode("utf-8", "surrogateescape")
    assert name in cache.list_refs()["branches"]
    if os.name != "nt":  # (Windows passes arguments as Unicode: no way to name those bytes)
        assert cache.resolve_ref(name) == sha


def test_all_files_converts_truncated_blob_eof_to_runtime_error(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    _, second_sha = _init_sha256_repo(origin)
    cache = GitRepoCache(str(origin), tmp_path / "cache")

    class _TruncatedReader:
        def read(self, obj_sha: str, max_bytes: int | None = None) -> bytes:
            raise EOFError("short read")

    monkeypatch.setattr(cache, "_reader", lambda: _TruncatedReader())
    with pytest.raises(RuntimeError, match="incomplete"):
        cache._all_files(second_sha)
