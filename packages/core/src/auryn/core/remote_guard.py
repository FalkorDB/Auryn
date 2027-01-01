"""Which git remotes a request from outside may make Auryn reach: the policy for clones and fetches
asked for by an MCP agent or a viewer request, rather than typed by the user at the command line.

Inside :func:`enforced`, every network operation of a :class:`~auryn.core.git_source.GitRepoCache`
(clone, fetch, ls-remote) first checks its remote:

* only `https://` and `ssh://` (or scp-style `user@host:path`) remotes -- never `file://`, `http://`,
  `git://`, `ext::` or a value git would read as an option;
* the host's every address must be a public one: loopback, private, link-local (a cloud metadata
  endpoint), shared, reserved and multicast addresses are refused. `AURYN_GIT_ALLOW_PRIVATE_HOSTS=1`
  lifts the refusal for private and loopback addresses (a company's own git server), never for
  link-local ones;
* a `url.<base>.insteadOf` rule in git's config can't swap the remote: the rewritten URL is checked too,
  and when git can't say what it rewrites the URL to, the remote is refused;
* a host name that isn't ASCII is checked and pinned in its IDNA (`xn--`) form, the name curl looks up;
* git then connects to the address that was checked (`http.curloptResolve` for HTTPS, `HostName` for
  SSH with the host's key still checked under its name), so a name that resolves differently a moment
  later can't move it; through no proxy, which would resolve the name itself; following no redirect
  (`http.followRedirects=false`); and speaking no other protocol, a submodule's or a redirect's
  included (`GIT_ALLOW_PROTOCOL`). The HTTPS pin is `http.curloptResolve` (git 2.37+) passed as
  environment configuration (git 2.31+): an older git would ignore it, so an `https://` remote is
  refused there (an SSH remote's pin is in its ssh command, which every git honours).

A per-URL `http.<url>.curloptResolve` in the user's own git config is the user's choice and is left as is.

Outside :func:`enforced` (the CLI) nothing changes: the user's own command reaches what it names.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import socket
import subprocess
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

ALLOW_PRIVATE_ENV = "AURYN_GIT_ALLOW_PRIVATE_HOSTS"

_ENFORCED: ContextVar[bool] = ContextVar("auryn_remote_guard", default=False)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
# scp-style `[user@]host:path` (git reads it as ssh when the part before the first colon has no slash)
_SCP = re.compile(r"^(?:(?P<user>[^@/:\s]+)@)?(?P<host>\[[^\]/]+\]|[^:/\s\[\]]+):(?!//)")
_TRANSPORT = re.compile(r"^[A-Za-z0-9+.-]+::")
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_DEFAULT_PORT = {"https": 443, "ssh": 22}


class RemoteRefused(ValueError):
    """A remote this policy won't reach. Its message says why, and names nothing but the host."""


@contextmanager
def enforced() -> Iterator[None]:
    """Check every git remote reached in this context (this thread, or task) against the policy."""
    token = _ENFORCED.set(True)
    try:
        yield
    finally:
        _ENFORCED.reset(token)


def is_enforced() -> bool:
    return _ENFORCED.get()


def _allow_private() -> bool:
    return os.environ.get(ALLOW_PRIVATE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


_NOT_A_REMOTE = "not a git remote: only https:// and ssh:// remotes are allowed"


def is_remote(uri: str) -> bool:
    """Whether git reads `uri` as another place's address (allowed here or not) rather than a local path."""
    return bool(_SCHEME.match(uri) or _TRANSPORT.match(uri) or (_SCP.match(uri) and not _DRIVE.match(uri)))


def _split(uri: object) -> tuple[str, str, int] | str:
    """(scheme, host, port) of an allowed remote, or why it isn't one."""
    if not isinstance(uri, str) or not uri or uri != uri.strip() or uri.startswith("-"):
        return _NOT_A_REMOTE
    if _SCHEME.match(uri):
        try:
            parts = urlsplit(uri)
        except ValueError:  # `https://[::1/a.git`
            return "the remote's address doesn't parse"
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORT:
            return f"{scheme}:// remotes are not allowed: only https:// and ssh://"
        try:
            host, port = parts.hostname, parts.port
        except ValueError:  # a port that isn't a number
            return "the remote's port is not a number"
        return scheme, host or "", port or _DEFAULT_PORT[scheme]
    if _TRANSPORT.match(uri) or _DRIVE.match(uri):  # `ext::cmd` is a transport, `C:\\repo` a local path
        return _NOT_A_REMOTE
    if m := _SCP.match(uri):
        return "ssh", m.group("host").strip("[]").lower(), 22
    return _NOT_A_REMOTE


def _address_refusal(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    ip = getattr(ip, "ipv4_mapped", None) or ip  # ::ffff:127.0.0.1 is 127.0.0.1
    if ip.is_link_local:  # 169.254.0.0/16, fe80::/10 -- where cloud metadata answers
        return "a link-local address"
    if ip.is_global and not ip.is_multicast:
        return None
    if (ip.is_private or ip.is_loopback) and not ip.is_unspecified and not ip.is_multicast and _allow_private():
        return None
    return "a private, loopback or reserved address"


def assess(uri: object) -> tuple[str, str, int, str] | str:
    """(scheme, host, port, address) for a remote the policy allows -- its host resolved here, and the
    address git is to connect to -- or, as a string, why the policy refuses it."""
    split = _split(uri)
    if isinstance(split, str):
        return split
    scheme, host, port = split
    if not host or host.startswith("-"):
        return "the remote names no host"
    ascii_host = _ascii_host(host)
    if ascii_host is None:
        return f"{host!r} has no single IDNA form: write it as its xn-- name"
    host = ascii_host
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return f"couldn't resolve {host!r}"
    addresses = []
    for *_, sockaddr in infos:
        ip = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        why = _address_refusal(ip)
        if why:
            hint = "" if why.startswith("a link") else f" (set {ALLOW_PRIVATE_ENV}=1 to allow private git hosts)"
            return f"{host!r} resolves to {why}{hint}"
        addresses.append(ip)
    if not addresses:
        return f"couldn't resolve {host!r}"
    return scheme, host, port, str(addresses[0])


# the characters IDNA 2003 (Python's codec) and IDNA 2008 (libidn2, which curl uses) map differently
_IDNA_DEVIATIONS = frozenset("\u00df\u03c2\u200c\u200d")


def _ascii_host(host: str) -> str | None:
    """`host` as the resolver and curl see it: a name that isn't ASCII in its IDNA (`xn--`) form, so
    what's checked is what curl looks up and what the pin names. None when the two IDNA versions
    would give it different forms (or none)."""
    if host.isascii():
        return host
    if _IDNA_DEVIATIONS.intersection(host):
        return None
    # Python's codec normalizes with Unicode 3.2, curl with today's Unicode: a name the two normalize
    # differently could be looked up under another name than the one checked
    if unicodedata.ucd_3_2_0.normalize("NFKC", host) != unicodedata.normalize("NFKC", host):
        return None
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def refusal(uri: object) -> str | None:
    """Why the policy refuses `uri`, or None when it allows it."""
    verdict = assess(uri)
    return verdict if isinstance(verdict, str) else None


def _git_executable() -> str:
    """The git GitPython runs (`GIT_PYTHON_GIT_EXECUTABLE`, else `git`): the one whose config and
    version count, since it's the one that clones and fetches."""
    import git  # GitPython; imported here, as this module is imported by the one that wraps it

    return git.Git.GIT_PYTHON_GIT_EXECUTABLE or "git"


def _git_out(args: list[str], cwd: str | None) -> str | None:
    try:
        # git writes UTF-8 whatever the locale (Windows' code page would garble a non-ASCII URL)
        run = subprocess.run([_git_executable(), *args], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=10, check=False, cwd=cwd,
                             env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return run.stdout.strip() if run.returncode == 0 else None


def _effective_url(uri: str, repo_dir: str | None) -> str:
    """The URL git really connects to for `uri`, in the configuration the operation runs with (the
    cached repository's own, when there is one): a `url.<base>.insteadOf` rule rewrites it, and
    `git ls-remote --get-url` applies the rules without connecting. When git can't tell (it failed or
    timed out), the remote is refused: the operation itself might still rewrite it."""
    effective = _git_out(["ls-remote", "--get-url", uri], repo_dir)
    if not effective:
        raise RemoteRefused("couldn't tell which URL git's config sends this remote to "
                            "(`git ls-remote --get-url` failed or timed out)")
    return effective


# http.curloptResolve arrived in 2.37 (GIT_CONFIG_COUNT/KEY/VALUE in 2.31): an older git ignores the pin
_PIN_MIN_GIT = (2, 37)


def _git_version() -> tuple[int, int] | None:
    """(major, minor) of the git GitPython runs, or None when it can't be told (asked again next time)."""
    return _known_git_version(_git_executable()) or _read_git_version()


_GIT_VERSIONS: dict[str, tuple[int, int]] = {}


def _known_git_version(executable: str) -> tuple[int, int] | None:
    return _GIT_VERSIONS.get(executable)


def _read_git_version() -> tuple[int, int] | None:
    m = re.search(r"(\d+)\.(\d+)", _git_out(["--version"], None) or "")
    if not m:
        return None  # not cached: a failed or timed-out probe doesn't refuse every later https remote
    version = _GIT_VERSIONS[_git_executable()] = (int(m.group(1)), int(m.group(2)))
    return version


_OPENSSH = re.compile(r"(?:^|[\\/])ssh(?:\.exe)?$", re.IGNORECASE)


def _ssh_command(address: str, host: str, repo_dir: str | None) -> str:
    """The user's ssh command (GIT_SSH_COMMAND, core.sshCommand, GIT_SSH, else `ssh`) -- its keys and
    options kept -- with the pin's options FIRST: OpenSSH takes the first value it reads for an option,
    so nothing in the command or in an ssh config file can point it elsewhere. A command that isn't
    OpenSSH can't be pinned this way: refused."""
    command = os.environ.get("GIT_SSH_COMMAND") or _git_out(["config", "core.sshCommand"], repo_dir)
    if not command:  # GIT_SSH names a program, not a shell command: taken literally, as git does
        program = os.environ.get("GIT_SSH") or "ssh"
        argv, rest, compound = [program], "", False
    else:
        try:
            argv = shlex.split(command)  # git runs it through a POSIX shell, Git for Windows' too
        except ValueError:
            argv = []
        rest, compound = _scan(command)
        word = argv[0] if argv else ""
        program = os.path.expanduser(os.path.expandvars(word))
        if program != word and re.search(r"[\s$`]", program):  # expanded into several words, or not at all
            program = ""
    if not argv or compound or not program or not _OPENSSH.search(program):
        raise RemoteRefused("an ssh remote needs a plain OpenSSH command here: "
                            "the configured ssh command can't be pinned")
    pin = ["-o", f"HostName={address}", "-o", f"HostKeyAlias={host}", "-o", "ProxyCommand=none",
           "-o", "ProxyJump=none"]
    # the program as checked, then the pin, then the command's own arguments as written, so the shell
    # still expands `$HOME`, `~` and the like in them (and nothing they expand to comes before the pin)
    return " ".join(shlex.quote(a) for a in [program, *pin]) + rest


def _scan(command: str) -> tuple[str, bool]:
    """The text after `command`'s first shell word, as written (with its leading space), and whether the
    command holds a shell operator outside quotes (`;`, `&`, `|`, a parenthesis, a newline, a comment) or a command
    substitution (`$(...)`, backticks; inside double quotes too) that could run a second, unpinned ssh."""
    i = len(command) - len(command.lstrip(" \t"))
    end = None
    quote = None
    compound = False
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "\\":
            compound = compound or command[i + 1:i + 2] in ("\n", "\r")  # a line continuation: the shell
            i += 1                                                          # joins it before reading `$(`
        elif c == "`" or command.startswith("$(", i):
            compound = True
        elif quote == '"':
            quote = None if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c in ";&|()\n\r" or (c == "#" and (i == 0 or command[i - 1] in " \t")):  # `#`: a comment
            compound = True                                     # could hide a quote, then a newline
        elif c in " \t" and end is None:  # the shell's word separators (not every Unicode space)
            end = i
        i += 1
    return (command[end:] if end is not None else ""), compound


def git_env(uri: str, repo_dir: str | None = None, remote: str | None = None) -> dict[str, str]:
    """The environment a git network operation on `uri` -- in `repo_dir`, a cached repository, if any,
    through its `remote` (e.g. `origin`) if the operation names one -- runs with: nothing extra outside :func:`enforced`; inside it, the remote checked (RemoteRefused)
    and git pinned to what was checked: the address (HTTPS through curl's resolve list, SSH through
    `HostName`, keeping the host's own key check via `HostKeyAlias`), no proxy (a proxy would resolve
    the name itself), no redirect -- which also turns off dumb HTTP's `http-alternates`, which git
    treats as redirects -- and no other protocol. The settings are set for the remote's own URL too,
    so a URL-specific `http.<url>.*` in the user's config can't override them; configuration already
    passed in the environment (GIT_CONFIG_COUNT) is kept, with these after it."""
    if not is_enforced():
        return {}
    verdict = assess(uri)
    if isinstance(verdict, str):
        raise RemoteRefused(verdict)
    effective = _effective_url(remote or uri, repo_dir)  # a remote: the URL it really holds, rewritten
    if effective != uri:  # an insteadOf rule: what git connects to must pass too, and is what's pinned
        verdict = assess(effective)
        if isinstance(verdict, str):
            raise RemoteRefused(f"git's config rewrites the remote, and {verdict}")
    scheme, host, port, address = verdict
    if scheme == "https" and (_git_version() or (0, 0)) < _PIN_MIN_GIT:
        found = ".".join(map(str, _git_version() or ())) or "an unknown version"
        raise RemoteRefused(f"an https:// remote needs git {'.'.join(map(str, _PIN_MIN_GIT))} or newer here "
                            f"(found {found}): an older git ignores the address pin; use an ssh:// remote "
                            "or upgrade git")
    config = [("protocol.allow", "never"), ("protocol.https.allow", "always"), ("protocol.ssh.allow", "always")]
    for scope in ("http", f"http.{effective}"):
        config += [(f"{scope}.followRedirects", "false"), (f"{scope}.proxy", "")]
    env = {"GIT_ALLOW_PROTOCOL": "https:ssh", "GIT_TERMINAL_PROMPT": "0", "NO_PROXY": "*", "no_proxy": "*"}
    if scheme == "https":
        pinned = f"[{address}]" if ":" in address else address
        config.append(("http.curloptResolve", f"{host}:{port}:{pinned}"))
    else:
        written = _split(effective)  # ssh resolves no name here (HostName is pinned): its key goes by the name as written
        alias = written[1] if isinstance(written, tuple) and written[1] else host
        env["GIT_SSH_COMMAND"] = _ssh_command(address, alias, repo_dir)
        env["GIT_SSH_VARIANT"] = "ssh"
    try:
        inherited = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        inherited = 0
    for i, (key, value) in enumerate(config, start=inherited):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    env["GIT_CONFIG_COUNT"] = str(inherited + len(config))
    return env
