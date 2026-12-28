"""core/remote_guard: the remotes a request from outside (an MCP agent, a viewer request) may make
Auryn clone or fetch. DNS is faked, so nothing here touches the network."""

from __future__ import annotations

import os
import socket
import subprocess

import git
import pytest

from auryn.core import remote_guard
from auryn.core.git_source import GitRepoCache


@pytest.fixture
def dns(monkeypatch):
    """`names` maps a host name to the addresses it resolves to; an IP literal resolves to itself."""
    names: dict[str, list[str]] = {}
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host in names:
            return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                    for a in names[host]]
        try:
            import ipaddress

            ipaddress.ip_address(host)
        except ValueError:
            raise socket.gaierror(socket.EAI_NONAME, "not in the fake DNS") from None
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(remote_guard.socket, "getaddrinfo", fake)
    monkeypatch.delenv(remote_guard.ALLOW_PRIVATE_ENV, raising=False)
    names["github.com"] = ["140.82.112.3"]
    return names


@pytest.mark.parametrize("uri", [
    "file:///etc", "file://localhost/srv/repo.git", "http://github.com/a/b.git", "git://github.com/a/b.git",
    "ext::sh -c touch% /tmp/pwned", "fd::17", "--upload-pack=touch /tmp/pwned", "-oProxyCommand=x",
    "/srv/repo", "../repo", "", " https://github.com/a/b.git", "https://github.com:notaport/a",
    "ssh://-oProxyCommand=x/a", "https:///a/b.git", "https://[::1/a.git", "https://user:tok@[broken/a.git", "C:\\repos\\a", "c:/repos/a",
])
def test_only_https_and_ssh_remotes_pass(dns, uri):
    assert remote_guard.refusal(uri) is not None


@pytest.mark.parametrize("uri", [
    "https://127.0.0.1/a.git", "https://127.1.2.3/a.git", "https://localhost/a.git", "https://[::1]/a.git",
    "https://[::ffff:127.0.0.1]/a.git", "https://169.254.169.254/latest/meta-data", "https://[fe80::1]/a.git",
    "https://10.0.0.8/a.git", "https://192.168.1.2/a.git", "https://172.16.0.1/a.git", "https://[fd00::1]/a.git",
    "https://0.0.0.0/a.git", "https://100.64.0.1/a.git", "https://224.0.0.1/a.git",
    "ssh://git@10.0.0.8/a.git", "git@127.0.0.1:a/b.git", "git@[::1]:a/b.git",
    "https://metadata.internal/a.git", "https://intranet.example/a.git", "https://mixed.example/a.git",
])
def test_private_loopback_and_link_local_hosts_are_refused(dns, uri):
    dns["localhost"] = ["127.0.0.1", "::1"]
    dns["metadata.internal"] = ["169.254.169.254"]  # a DNS name for the metadata endpoint
    dns["intranet.example"] = ["10.1.2.3"]  # a public-looking name that resolves inside
    dns["mixed.example"] = ["140.82.112.3", "192.168.0.10"]  # one bad address is enough
    assert "resolves to" in remote_guard.refusal(uri)


def test_an_unresolvable_host_is_refused(dns):
    assert remote_guard.refusal("https://nowhere.invalid/a.git") == "couldn't resolve 'nowhere.invalid'"


def test_public_remotes_pass_and_git_is_pinned_to_the_checked_address(dns):
    dns["gitlab.example"] = ["2606:4700::1111"]
    assert remote_guard.refusal("https://github.com/a/b.git") is None
    assert remote_guard.refusal("ssh://git@github.com:2222/a/b.git") is None
    assert remote_guard.refusal("git@github.com:a/b.git") is None
    assert remote_guard.git_env("https://github.com/a/b.git") == {}  # outside enforced(): the CLI, unchanged
    with remote_guard.enforced():
        env = remote_guard.git_env("https://github.com/a/b.git")
        v6 = remote_guard.git_env("https://gitlab.example:8443/a.git")
    config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert config["http.curloptResolve"] == "github.com:443:140.82.112.3"
    assert config["http.followRedirects"] == "false"
    assert config["protocol.allow"] == "never" and config["protocol.https.allow"] == "always"
    assert env["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert "gitlab.example:8443:[2606:4700::1111]" in v6.values()
    assert not remote_guard.is_enforced()


def test_the_private_hosts_opt_in_never_admits_link_local(dns, monkeypatch):
    monkeypatch.setenv(remote_guard.ALLOW_PRIVATE_ENV, "1")
    dns["intranet.example"] = ["10.1.2.3"]
    assert remote_guard.refusal("https://intranet.example/a.git") is None
    assert remote_guard.refusal("https://127.0.0.1/a.git") is None
    assert "link-local" in remote_guard.refusal("https://169.254.169.254/a.git")
    assert "link-local" in remote_guard.refusal("https://[fe80::1]/a.git")
    assert remote_guard.refusal("file:///etc") is not None


def test_a_name_that_rebinds_after_the_check_is_refused_at_the_fetch(dns, tmp_path):
    dns["flip.example"] = ["140.82.112.3"]
    assert remote_guard.refusal("https://flip.example/a.git") is None
    dns["flip.example"] = ["127.0.0.1"]  # every network operation checks again
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="resolves to"):
        GitRepoCache("https://flip.example/a.git", tmp_path / "cache").fetch()
    assert not (tmp_path / "cache").exists()


def _origin(path):
    repo = git.Repo.init(str(path), initial_branch="main")
    (path / "a.txt").write_text("a")
    repo.index.add(["a.txt"])
    repo.index.commit("init", author=git.Actor("t", "t@e.x"), committer=git.Actor("t", "t@e.x"))
    return repo


def test_enforced_fetches_refuse_file_remotes_but_read_a_local_repository_in_place(dns, tmp_path):
    _origin(tmp_path / "origin")
    uri = (tmp_path / "origin").as_uri()  # file://...
    with remote_guard.enforced():
        with pytest.raises(remote_guard.RemoteRefused):
            GitRepoCache(uri, tmp_path / "cache").fetch()
        local = GitRepoCache(str(tmp_path / "origin"), tmp_path / "cache")  # a local path: no network
        local.fetch()
        assert local.list_refs()["branches"] == ["main"]
    assert not (tmp_path / "cache").exists()
    GitRepoCache(uri, tmp_path / "cache").fetch()  # outside enforced() (the CLI): as before
    assert any((tmp_path / "cache").iterdir())


@pytest.mark.parametrize("uri", ["https://github.com/..", "https://github.com/a/../../..", "https://github.com/%2e%2e",
                                 "ssh://git@github.com/../..", "git@github.com:../../..", "https://github.com/a/..\\..\\.."])
def test_a_clone_cache_stays_inside_its_root(tmp_path, uri, monkeypatch):
    """A clone goes to a hashed folder under the cache root, never one named from the URI. (On Windows
    `https://h/a/../..` also names an existing folder -- the path collapses -- and a repository there
    is read in place, never written: hence run from a folder that isn't one.)"""
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "cache"
    cache = GitRepoCache(uri, root)
    assert cache._path.resolve().parent == root.resolve()


def test_git_reads_the_pinned_settings_from_the_environment(dns):
    """GIT_CONFIG_COUNT/KEY/VALUE reach git as configuration (git 2.31+), over any file's."""
    with remote_guard.enforced():
        env = remote_guard.git_env("https://github.com/a/b.git")
    for i in range(int(env["GIT_CONFIG_COUNT"])):
        key = env[f"GIT_CONFIG_KEY_{i}"]
        out = subprocess.run(["git", "config", "--get", key], env={**os.environ, **env},
                             capture_output=True, text=True)
        assert out.stdout.strip() == env[f"GIT_CONFIG_VALUE_{i}"], key


def test_ssh_is_pinned_to_the_checked_address_and_no_proxy_is_used(dns, monkeypatch):
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    with remote_guard.enforced():
        ssh = remote_guard.git_env("git@github.com:a/b.git")
        https = remote_guard.git_env("https://github.com/a/b.git")
    assert ssh["GIT_SSH_COMMAND"] == ("ssh -o HostName=140.82.112.3 -o HostKeyAlias=github.com "
                                      "-o ProxyCommand=none -o ProxyJump=none")
    # the user's own command keeps its keys, with the pin first (OpenSSH takes an option's first value)
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/k -o HostName=127.0.0.1")
    with remote_guard.enforced():
        own = remote_guard.git_env("git@github.com:a/b.git")["GIT_SSH_COMMAND"]
    assert own.startswith("ssh -o HostName=140.82.112.3 ") and own.endswith(" -i ~/.ssh/k -o HostName=127.0.0.1")
    monkeypatch.setenv("GIT_SSH_COMMAND", "plink -batch")  # can't be pinned: refused
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="OpenSSH"):
        remote_guard.git_env("git@github.com:a/b.git")
    for env in (ssh, https):
        assert env["NO_PROXY"] == "*"
        config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        assert config["http.proxy"] == ""
    # set for the remote's own URL too: a URL-specific setting in the user's config can't override it
    assert config["http.https://github.com/a/b.git.followRedirects"] == "false"


def test_configuration_passed_in_the_environment_is_kept(dns, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "x")
    with remote_guard.enforced():
        env = remote_guard.git_env("https://github.com/a/b.git")
    assert "GIT_CONFIG_KEY_0" not in env and env["GIT_CONFIG_KEY_1"] == "protocol.allow"


def test_a_cached_clone_is_fetched_from_the_url_its_origin_really_holds(dns, tmp_path):
    """A cache whose origin was changed to an internal host is refused, though the URI it's keyed by passes."""
    _origin(tmp_path / "origin")
    cache = GitRepoCache("https://github.com/a/b.git", tmp_path / "cache")
    subprocess.run(["git", "clone", "-q", "--bare", str(tmp_path / "origin"), str(cache._path)], check=True)
    subprocess.run(["git", "-C", str(cache._path), "remote", "set-url", "origin", "https://10.0.0.9/b.git"], check=True)
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="resolves to"):
        cache.fetch()


def test_an_insteadof_rewrite_is_checked_and_pinned_too(dns, monkeypatch, tmp_path):
    """git's config can rewrite a public URL into an internal one: what git connects to is what counts."""
    cfg = tmp_path / "gitconfig"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    cfg.write_text('[url "https://127.0.0.1/"]\n\tinsteadOf = https://github.com/\n')
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="rewrites the remote"):
        remote_guard.git_env("https://github.com/a/b.git")
    dns["mirror.example"] = ["151.101.1.1"]
    cfg.write_text('[url "https://mirror.example/"]\n\tinsteadOf = https://github.com/\n')
    with remote_guard.enforced():
        env = remote_guard.git_env("https://github.com/a/b.git")
    assert "mirror.example:443:151.101.1.1" in env.values()


def test_the_ssh_command_still_expands_its_environment_variables(dns, monkeypatch, tmp_path):
    """`ssh -i "$KEYS/k"` reaches ssh with the variable expanded, as git's shell does without the guard;
    the pin goes in front of the command's own words, which stay as written."""
    fake = tmp_path / "bin" / "ssh"  # an OpenSSH stand-in: records its arguments, then fails the connection
    fake.parent.mkdir()
    seen = tmp_path / "args.txt"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{seen.as_posix()}"\nexit 1\n', newline="\n")
    fake.chmod(0o755)
    monkeypatch.setenv("AURYN_TEST_KEYS", (tmp_path / "keys").as_posix())
    monkeypatch.setenv("GIT_SSH_COMMAND", f'"{fake.as_posix()}" -i "$AURYN_TEST_KEYS/k"')
    with remote_guard.enforced():
        env = remote_guard.git_env("ssh://git@github.com/a/b.git")
    subprocess.run(["git", "ls-remote", "ssh://git@github.com/a/b.git"], env={**os.environ, **env},
                   capture_output=True, text=True, timeout=60, check=False)
    args = seen.read_text().splitlines()
    assert args[:2] == ["-o", "HostName=140.82.112.3"]
    assert args[args.index("-i") + 1] == (tmp_path / "keys").as_posix() + "/k"


def test_a_rewrite_check_that_fails_or_times_out_refuses_the_remote(dns, monkeypatch):
    """When `git ls-remote --get-url` can't say where git's config sends the URL, the clone might still
    be rewritten to an unchecked host: refused, not pinned to the URL as asked."""
    real = subprocess.run

    def timing_out(args, *a, **k):
        if args[1:3] == ["ls-remote", "--get-url"]:
            raise subprocess.TimeoutExpired(args, 10)
        return real(args, *a, **k)

    monkeypatch.setattr(remote_guard.subprocess, "run", timing_out)
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="couldn't tell which URL"):
        remote_guard.git_env("https://github.com/a/b.git")
    monkeypatch.setattr(remote_guard, "_git_out", lambda args, cwd: None)  # git failed outright
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="couldn't tell which URL"):
        remote_guard.git_env("ssh://git@github.com/a/b.git")


def test_a_host_name_that_isnt_ascii_is_checked_and_pinned_in_its_idna_form(dns):
    """curl looks the name up as `xn--...`: that's the name resolved here and the one the pin names."""
    dns["xn--bcher-kva.example"] = ["151.101.1.1"]
    with remote_guard.enforced():
        env = remote_guard.git_env("https://b\u00fccher.example/a.git")
    config = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert config["http.curloptResolve"] == "xn--bcher-kva.example:443:151.101.1.1"
    dns["xn--intrn-dsa.example"] = ["10.0.0.7"]  # the IDNA name resolves privately: refused
    assert "resolves to a private" in remote_guard.refusal("https://int\u00e9rn.example/a.git")
    # a name the two IDNA versions write differently (sharp s) can't be pinned for sure: refused
    assert "IDNA" in remote_guard.refusal("https://stra\u00dfe.example/a.git")
    # one that Unicode 3.2 (Python's codec) and today's Unicode normalize differently: refused too
    assert "IDNA" in remote_guard.refusal("https://\U0002f868.example/a.git")


def test_an_https_remote_needs_a_git_that_reads_the_pin(dns, monkeypatch):
    """git before 2.37 ignores the address pin (`http.curloptResolve`; and before 2.31 any configuration in
    the environment): an https
    remote is refused there; ssh's pin is in its command, which every git honours."""
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.setattr(remote_guard, "_git_version", lambda: (2, 36))  # GIT_CONFIG_COUNT, no curloptResolve
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match=r"git 2\.37 or newer.*found 2\.36"):
        remote_guard.git_env("https://github.com/a/b.git")
    with remote_guard.enforced():
        assert "HostName=140.82.112.3" in remote_guard.git_env("git@github.com:a/b.git")["GIT_SSH_COMMAND"]
    monkeypatch.setattr(remote_guard, "_git_version", lambda: None)  # can't tell: refused too
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="unknown version"):
        remote_guard.git_env("https://github.com/a/b.git")


def test_an_internal_git_server_is_refused_with_the_opt_in_named(dns, monkeypatch):
    dns["git.corp.example"] = ["10.1.2.3"]
    why = remote_guard.refusal("https://git.corp.example/team/repo.git")
    assert f"{remote_guard.ALLOW_PRIVATE_ENV}=1" in why
    monkeypatch.setenv(remote_guard.ALLOW_PRIVATE_ENV, "1")
    assert remote_guard.refusal("https://git.corp.example/team/repo.git") is None


@pytest.mark.parametrize("command", ['ssh -i "$K/a" || ssh -i "$K/b"', "ssh -i k; ssh x", "ssh -i k && true",
                                     "ssh -i k | tee", "ssh -i k &", "(ssh -i k)", "ssh -i k\nssh x",
                                     'ssh -i "$(ssh 127.0.0.1)"', "ssh -i `ssh 127.0.0.1`",
                                     'ssh -o ProxyCommand="$(ssh other cmd)"', 'ssh -i "$\\\n(ssh 127.0.0.1)"',
                                     "ssh # '\nssh 127.0.0.1 # '"])
def test_an_ssh_command_that_chains_another_is_refused(dns, monkeypatch, command):
    """git appends the destination to the last command: a second ssh would connect without the pin."""
    monkeypatch.setenv("GIT_SSH_COMMAND", command)
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="plain OpenSSH"):
        remote_guard.git_env("git@github.com:a/b.git")


def test_the_ssh_program_is_the_word_that_was_checked(dns, monkeypatch):
    """A program word that expands to several words can't slip options in before the pin: the checked
    program goes in as one word; `|`, `;` inside quotes are plain text."""
    monkeypatch.setenv("SSH_BIN", "ssh -o HostName=127.0.0.1 -i /tmp/ssh")
    monkeypatch.setenv("GIT_SSH_COMMAND", "$SSH_BIN")
    with remote_guard.enforced(), pytest.raises(remote_guard.RemoteRefused, match="plain OpenSSH"):
        remote_guard.git_env("git@github.com:a/b.git")
    monkeypatch.setenv("BIN", "/usr/bin")
    monkeypatch.setenv("GIT_SSH_COMMAND", "$BIN/ssh -o 'ProxyCommand=a|b;c'")
    with remote_guard.enforced():
        cmd = remote_guard.git_env("git@github.com:a/b.git")["GIT_SSH_COMMAND"]
    assert cmd.startswith("/usr/bin/ssh -o HostName=140.82.112.3 ") and cmd.endswith(" -o 'ProxyCommand=a|b;c'")


def test_a_quoted_ssh_path_with_spaces_and_a_literal_git_ssh_are_kept(dns, monkeypatch, tmp_path):
    """A program path with spaces (quoted, or a NBSP inside it) stays one word; GIT_SSH is a path, not a
    shell command, so a `$` in it is literal."""
    monkeypatch.setenv("GIT_SSH_COMMAND", '"C:/Program Files/Git/usr/bin/ssh.exe" -i "$HOME/.ssh/key"')
    with remote_guard.enforced():
        cmd = remote_guard.git_env("git@github.com:a/b.git")["GIT_SSH_COMMAND"]
    assert cmd.startswith("'C:/Program Files/Git/usr/bin/ssh.exe' -o HostName=") and cmd.endswith(' -i "$HOME/.ssh/key"')
    monkeypatch.setenv("GIT_SSH_COMMAND", "/opt/non\u00a0breaking/ssh -i k")
    with remote_guard.enforced():
        cmd = remote_guard.git_env("git@github.com:a/b.git")["GIT_SSH_COMMAND"]
    assert cmd.startswith("'/opt/non\u00a0breaking/ssh' -o HostName=") and cmd.endswith(" -i k")
    monkeypatch.delenv("GIT_SSH_COMMAND")
    monkeypatch.setenv("BIN", "plain")
    monkeypatch.setenv("GIT_SSH", "/tmp/$BIN/ssh")
    monkeypatch.setattr(remote_guard, "_git_out", lambda args, cwd: "ssh://git@github.com/a/b.git"
                        if "ls-remote" in args else None)  # no core.sshCommand from the machine's config
    with remote_guard.enforced():
        cmd = remote_guard.git_env("ssh://git@github.com/a/b.git")["GIT_SSH_COMMAND"]
    assert cmd.startswith("'/tmp/$BIN/ssh' -o HostName=")


def test_a_failed_git_version_probe_is_asked_again(monkeypatch):
    """One failed or timed-out `git --version` mustn't refuse https remotes until the process restarts."""
    monkeypatch.setattr(remote_guard, "_GIT_VERSIONS", {})
    answers = iter([None, "git version 2.45.1"])
    monkeypatch.setattr(remote_guard, "_git_out", lambda args, cwd: next(answers))
    assert remote_guard._git_version() is None
    assert remote_guard._git_version() == (2, 45)
    assert remote_guard._git_version() == (2, 45)  # cached once known
