"""The Auryn machine config (``~/.auryn/config.toml``): which FalkorDB backend to
use, plus an install manifest recording what ``install`` touched so ``uninstall`` can reverse
it precisely.

Two backends, one runtime contract -- both resolve to "connect to a FalkorDB at host:port":

- ``local``  -- a bundled falkordb-lite server Auryn starts on demand (no Docker). The
  host/port aren't stored here; they're discovered at runtime (a random port), see
  ``server_manager``.
- ``remote`` -- an existing FalkorDB the user points at (host/port/creds stored here).

Absent config defaults to ``local`` so the CLI and the lazy server work on a fresh machine
before ``install`` has ever run. Reading uses stdlib ``tomllib``; writing uses ``tomli_w``
(imported lazily in :func:`save_config`, so the read path -- e.g. the daemon -- never pulls it).
"""

from __future__ import annotations

import contextlib
import locale
import re
import tomllib
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qsl, urlsplit

from auryn.core.home import config_path

try:
    import fcntl
except ImportError:  # native Windows -- config RMW stays unserialized there (as it was before)
    fcntl = None


@contextlib.contextmanager
def _config_lock():
    """Serialize read-modify-write updates to config.toml so two concurrent updaters -- e.g. a schema
    migration bumping the version while a commit hook's register_repo runs -- can't clobber each
    other's change (load A, load B, save A, save B loses B). fcntl-based; best-effort on Windows."""
    if fcntl is None:
        yield
        return
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@dataclass(frozen=True)
class Backend:
    """The resolved backend. For ``local`` only ``mode`` is meaningful (host/port are runtime
    discovered); for ``remote`` the connection fields point at the user's server."""

    mode: str = "local"  # "local" (bundled falkordb-lite) | "remote"
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: str | None = None
    ssl: bool = False


@dataclass(frozen=True)
class EmbedEndpoint:
    """The user's own embedding API (the ``[embeddings]`` url/model keys), used instead of the
    built-in local model. Any server that answers the common ``POST {url}/embeddings`` request
    (``{"model", "input"}`` -> ``data[].embedding``) fits: OpenAI, Ollama, vLLM, LM Studio, Hugging
    Face TEI, or a LiteLLM proxy in front of anything else. The key is never stored here: only the
    NAME of the environment variable that holds it."""

    url: str
    model: str
    dim: int | None = None  # filled in by `auryn embedder set` from a test call
    api_key_env: str | None = None
    query_prefix: str = ""  # some models expect a marker on questions (e.g. "search_query: ")
    document_prefix: str = ""  # ... and on the code they embed (e.g. "search_document: ")


# Query parameter names that carry a credential: never saved to config.toml. Matched on whole
# words of the name (api-key, access_token, X-Amz-Signature), so `author` or `design` pass.
_SECRET_QUERY_WORDS = frozenset({"key", "apikey", "token", "secret", "password", "passwd", "pwd", "auth",
                                 "authorization", "sig", "signature", "credential", "credentials"})


# All-lowercase compounds (accesstoken, clientsecret) carry no word break; match their endings.
_COMPOUND_SECRET_ENDINGS = ("apikey", "token", "secret", "password", "passwd", "signature", "credential", "credentials")


def _is_secret_query_key(name: str) -> bool:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)  # accessToken -> access Token
    words = re.split(r"[^a-z0-9]+", spaced.lower())
    joined = re.sub(r"[^a-z0-9]", "", name.lower())  # apikey, accesstoken, clientsecret
    return any(w in _SECRET_QUERY_WORDS for w in words) or any(joined.endswith(w) for w in _COMPOUND_SECRET_ENDINGS)


def endpoint_url_problem(url: str) -> str | None:
    """Why `url` can't be an embedding API's URL, or None when it can: an ``http(s)://`` URL with a
    host (and, if given, a valid port)."""
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 -- raises ValueError on a bad port
    except ValueError as exc:
        return f"not a valid URL ({exc})"
    if parts.scheme.lower() not in ("http", "https"):
        return "it must start with http:// or https://"
    if not parts.hostname:
        return "it names no host"
    if "@" in parts.netloc:  # urllib can't send it anyway, and it would put a secret in config.toml
        return "it holds a user:password@ part -- pass the key with --api-key-env instead"
    if parts.fragment:  # never sent, and a pasted `#access_token=...` would be saved in config.toml
        return "it has a #fragment, which is never sent -- remove it"
    secret = next((k for k, _ in parse_qsl(parts.query, keep_blank_values=True)
                   if _is_secret_query_key(k)), None)
    if secret:  # it would be saved verbatim in config.toml
        return f"its query holds {secret}=, which looks like a credential -- pass the key with --api-key-env instead"
    return None


@dataclass(frozen=True)
class AgentRegistration:
    """One agent ``install`` registered the MCP server with -- enough for ``uninstall`` to
    reverse it exactly (which agent, which scope, and where its copy of the skill went)."""

    name: str  # e.g. "claude-code"
    scope: str = "user"
    server_name: str = "auryn"  # the name under which the MCP server was registered
    skill_path: str | None = None  # directory the skill was copied to, if any
    config_path: str | None = None  # the agent's config file our entry, or Codex's hooks, went into


VALID_TRIGGERS = ("manual", "commit", "save")


@dataclass(frozen=True)
class RepoRegistration:
    """One ingested repo, keyed by its local working directory (ADR 0003). Only what can't be
    re-derived is stored: `local_dir` (authoritative -- a URI clone lands in the user's CWD),
    and `graph_name`/`project_name`/`trigger` ONLY when they deviate from the derived / install
    default (None otherwise). The remote, languages, shas, and counts come from git / the graph
    on demand. Its job is the trigger machinery (watch-list, hook target, forget)."""

    local_dir: str
    graph_name: str | None = None
    project_name: str | None = None
    trigger: str | None = None  # None -> the install-wide [resync].trigger
    disabled_hooks: tuple[str, ...] = ()  # post hooks turned off for this repo (additive to install-wide)
    # What the last ingest indexed, so a later re-ingest can cover the same files: its
    # `--include-dir/--exclude-dir/--include-ext/--exclude-ext` lists (only the non-empty ones) and
    # whether dependency source was ingested. None = not recorded (registered before Auryn kept them).
    filters: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    include_deps: bool | None = None

    def ingest_filters(self) -> dict[str, tuple[str, ...]] | None:
        """The recorded filters as `ingest_directory` keywords (every key present), or None if unrecorded."""
        if self.filters is None:
            return None
        recorded = dict(self.filters)
        return {k: tuple(recorded.get(k, ())) for k in FILTER_KEYS}


# The ingest file filters a registration records (the `ingest_directory` keyword names).
FILTER_KEYS = ("include_dirs", "exclude_dirs", "include_suffixes", "exclude_suffixes")


def recorded_filters(filters: dict | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """A registration's `filters` value for an ingest run with `filters` (None = no filters)."""
    return tuple((k, tuple(filters[k])) for k in FILTER_KEYS if filters and filters.get(k))


@dataclass(frozen=True)
class Config:
    backend: Backend = field(default_factory=Backend)
    agents: tuple[AgentRegistration, ...] = ()
    resync_trigger: str = "commit"  # install-wide default: manual | commit | save
    repos: tuple[RepoRegistration, ...] = ()
    disabled_hooks: tuple[str, ...] = ()  # post hooks turned off machine-wide (see core/registry.py)
    embed_mode: str = "background"  # inline | background | off -- how the always-on embed runs (see embedder.embed_mode)
    embed_endpoint: EmbedEndpoint | None = None  # the user's own embedding API; None = the built-in model
    git_info_enabled: bool = False  # collect local git history and public GitHub metadata on ingest
    ingest_deps: bool = False  # machine-wide default: also ingest dependency source (vendor, node_modules, ...).
    # Per-ingest `--include-deps`/`--no-include-deps` (AURYN_INGEST_DEPS) overrides this (see dep_policy).
    # Graph-schema generation this machine last ingested under (graph_model.GRAPH_SCHEMA_VERSION).
    # 0 means "never stamped" (pre-#851, or a fresh install). When it trails the running Auryn's
    # version, the graphs holding a changed language are schema-incompatible, and the next ingest/sync
    # warns about them once (see schema_migration).
    schema_version: int = 0
    # (repo folder, tool) pairs: the deep-pass indexers (core/deep_tools.py) the user said no to installing
    # for that repo, so its next ingest doesn't ask again. Not on the repo's registration, which an
    # ingest writes at its end: the question comes before it.
    declined_tools: tuple[tuple[str, str], ...] = ()


def _parse_endpoint(section: object) -> EmbedEndpoint | None:
    """The ``[embeddings]`` endpoint keys, or None when they are absent or unusable. A config the
    user hand-edited into a bad shape must never break an ingest: it falls back to the built-in model."""
    if not isinstance(section, dict):
        return None
    url, model = section.get("url"), section.get("model")
    if not (isinstance(url, str) and url.strip() and isinstance(model, str) and model.strip()):
        return None
    if endpoint_url_problem(url) is not None:
        return None
    dim = section.get("dim")
    key_env = section.get("api_key_env")
    return EmbedEndpoint(
        url=url.strip(),
        model=model.strip(),
        dim=dim if isinstance(dim, int) and not isinstance(dim, bool) and dim > 0 else None,
        api_key_env=key_env.strip() if isinstance(key_env, str) and key_env.strip() else None,
        query_prefix=str(section.get("query_prefix") or ""),
        document_prefix=str(section.get("document_prefix") or ""),
    )


def _parse_backend(section: dict) -> Backend:
    if section.get("mode") == "remote":
        return Backend(
            mode="remote",
            host=section.get("host", "localhost"),
            port=int(section.get("port", 6379)),
            username=section.get("username"),
            password=section.get("password"),
            ssl=bool(section.get("ssl", False)),
        )
    return Backend(mode="local")


def load_config() -> Config:
    """The full config (backend + install manifest). Missing file -> defaults (local, no
    registered agents)."""
    path = config_path()
    if not path.exists():
        return Config()
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:  # saved on Windows by a version that wrote the system's own encoding
        text = raw.decode(locale.getencoding())
    data = tomllib.loads(text)
    backend = _parse_backend(data.get("backend", {}))
    agents = tuple(
        AgentRegistration(
            name=a["name"],
            scope=a.get("scope", "user"),
            server_name=a.get("server_name", "auryn"),
            skill_path=a.get("skill_path"),
            config_path=a.get("config_path"),
        )
        for a in data.get("install", {}).get("agents", [])
    )
    if not all(isinstance(a.name, str) for a in agents):  # it keys the manifest: fail here, not mid-install
        raise ValueError("an [[install.agents]] name is not text")
    trigger = data.get("resync", {}).get("trigger", "commit")
    if trigger not in VALID_TRIGGERS:
        trigger = "commit"
    repos = tuple(
        RepoRegistration(
            local_dir=r["local_dir"],
            graph_name=r.get("graph_name"),
            project_name=r.get("project_name"),
            trigger=r.get("trigger"),
            disabled_hooks=tuple(r.get("disabled_hooks", [])),
            filters=(tuple((k, tuple(str(v) for v in r["filters"].get(k, ()))) for k in FILTER_KEYS
                           if r["filters"].get(k)) if isinstance(r.get("filters"), dict) else None),
            include_deps=r["include_deps"] if isinstance(r.get("include_deps"), bool) else None,
        )
        for r in data.get("repo", [])
        if r.get("local_dir") and isinstance(r["local_dir"], str)  # a folder: `local_dir = 123` names none
    )
    disabled_hooks = tuple(data.get("hooks", {}).get("disabled", []))
    embeddings = data.get("embeddings", {})
    embed_mode = str(embeddings.get("mode", "background") if isinstance(embeddings, dict) else "background").strip().lower()
    embed_endpoint = _parse_endpoint(embeddings)
    if embed_mode not in ("inline", "background", "off"):
        embed_mode = "background"  # a stray value must never break an ingest; fall back to the default
    # Robust against a malformed config: `git_info = false` (a bare value, not a table) would make
    # `.get("enabled")` raise AttributeError and crash every ingest; `enabled = "false"` (a string)
    # is truthy under bool() and would silently opt IN. Require a real TOML boolean `true` in a table.
    gi = data.get("git_info", {})
    git_info_enabled = isinstance(gi, dict) and gi.get("enabled") is True
    ing = data.get("ingest", {})  # require a real TOML boolean `true` in a table, like git_info above
    ingest_deps = isinstance(ing, dict) and ing.get("deps") is True
    declined = data.get("declined_tools", {})
    declined_tools = tuple(
        (folder, tool) for folder, tools in (declined.items() if isinstance(declined, dict) else ())
        if isinstance(tools, list) for tool in tools if isinstance(tool, str)
    )
    try:
        schema_version = int(data.get("schema_version", 0))
    except (TypeError, ValueError, OverflowError):
        schema_version = 0  # a stray value (text, inf, …) must never break an ingest
    return Config(backend=backend, agents=agents, resync_trigger=trigger, repos=repos,
                  disabled_hooks=disabled_hooks, embed_mode=embed_mode, embed_endpoint=embed_endpoint,
                  git_info_enabled=git_info_enabled, ingest_deps=ingest_deps,
                  schema_version=schema_version, declined_tools=declined_tools)


def load_backend() -> Backend:
    """Just the backend -- the hot path every command/daemon uses to get a connection. Missing
    or unknown ``mode`` -> ``local`` (the fresh-machine default)."""
    return load_config().backend


def save_config(config: Config) -> None:
    """Write ``~/.auryn/config.toml`` (creating the home dir), ``chmod 600`` since it may
    hold a remote password. tomli_w is imported here so the read-only path never needs it."""
    import tomli_w

    b = config.backend
    doc: dict = {"backend": {"mode": b.mode}}
    if b.mode == "remote":
        doc["backend"].update(
            {k: v for k, v in {
                "host": b.host,
                "port": b.port,
                "username": b.username,
                "password": b.password,
                "ssl": b.ssl,
            }.items() if v is not None}
        )
    if config.agents:
        doc["install"] = {
            "agents": [
                {k: v for k, v in {
                    "name": a.name,
                    "scope": a.scope,
                    "server_name": a.server_name,
                    "skill_path": a.skill_path,
                    "config_path": a.config_path,
                }.items() if v is not None}
                for a in config.agents
            ]
        }
    if config.resync_trigger != "commit":
        doc["resync"] = {"trigger": config.resync_trigger}
    if config.disabled_hooks:
        doc["hooks"] = {"disabled": list(config.disabled_hooks)}
    embeddings: dict = {}
    if config.embed_mode and config.embed_mode != "background":
        embeddings["mode"] = config.embed_mode  # only persist a non-default mode
    ep = config.embed_endpoint
    if ep is not None:
        embeddings.update({k: v for k, v in {
            "url": ep.url,
            "model": ep.model,
            "dim": ep.dim,
            "api_key_env": ep.api_key_env,
            "query_prefix": ep.query_prefix or None,
            "document_prefix": ep.document_prefix or None,
        }.items() if v is not None})
    if embeddings:
        doc["embeddings"] = embeddings
    if config.git_info_enabled:
        doc["git_info"] = {"enabled": True}
    if config.ingest_deps:
        doc["ingest"] = {"deps": True}  # only persist the non-default (opt-in)
    if config.schema_version:
        doc["schema_version"] = config.schema_version
    if config.declined_tools:
        doc["declined_tools"] = {folder: [t for f, t in config.declined_tools if f == folder]
                                 for folder, _ in config.declined_tools}
    if config.repos:
        doc["repo"] = [
            {k: v for k, v in {
                "local_dir": r.local_dir,
                "graph_name": r.graph_name,
                "project_name": r.project_name,
                "trigger": r.trigger,
                "disabled_hooks": list(r.disabled_hooks) if r.disabled_hooks else None,
                "filters": {k: list(v) for k, v in r.filters} if r.filters is not None else None,
                "include_deps": r.include_deps,
            }.items() if v is not None}
            for r in config.repos
        ]

    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(tomli_w.dumps(doc).encode("utf-8"))  # encoded first: failing must not empty the file
    path.chmod(0o600)


# -- ingest registry helpers (keyed by local_dir) --------------------------------------------


def set_resync_trigger(trigger: str) -> None:
    """Persist the install-wide default resync trigger."""
    from dataclasses import replace

    if trigger not in VALID_TRIGGERS:
        raise ValueError(f"trigger must be one of {VALID_TRIGGERS}, got {trigger!r}")
    save_config(replace(load_config(), resync_trigger=trigger))


def set_schema_version(version: int) -> None:
    """Persist the graph-schema generation this machine has ingested under (see
    graph_model.GRAPH_SCHEMA_VERSION / schema_migration). Locked read-modify-write so it touches only
    that one field without clobbering a concurrently-written registry entry (and vice versa)."""
    with _config_lock():
        save_config(replace(load_config(), schema_version=int(version)))


def set_embed_mode(mode: str) -> None:
    """Persist how auto-embed runs: ``inline`` (synchronous, blocks the ingest), ``background``
    (hand to the detached embed daemon; the default), or ``off``. Durable in ~/.auryn/config.toml;
    AURYN_EMBED_MODE is the per-run override (see embeddings.embedder.embed_mode)."""
    from dataclasses import replace

    if mode not in ("inline", "background", "off"):
        raise ValueError(f"embed mode must be one of ('inline', 'background', 'off'), got {mode!r}")
    save_config(replace(load_config(), embed_mode=mode))


def set_embed_endpoint(endpoint: EmbedEndpoint | None) -> None:
    """Persist the user's own embedding API (None = back to the built-in local model). Every Auryn
    process reads it from here -- the CLI, the MCP server, the embed daemon and the hooks -- so they
    all embed with the same model. Locked read-modify-write, like the registry helpers."""
    with _config_lock():
        save_config(replace(load_config(), embed_endpoint=endpoint))


def set_git_info_enabled(enabled: bool) -> None:
    """Enable or disable local Git and public GitHub metadata collection."""
    save_config(replace(load_config(), git_info_enabled=bool(enabled)))


def set_ingest_deps(enabled: bool) -> None:
    """Persist the machine-wide default for ingesting dependency source (vendor, node_modules, ...).
    A per-ingest `--include-deps`/`--no-include-deps` overrides it for that run (see dep_policy)."""
    save_config(replace(load_config(), ingest_deps=bool(enabled)))


def register_repo(reg: RepoRegistration) -> None:
    """Upsert a repo registration (replacing any existing entry for the same local_dir). Locked
    read-modify-write so a concurrent config update (e.g. a schema migration) isn't clobbered."""
    with _config_lock():
        cfg = load_config()
        kept = tuple(r for r in cfg.repos if r.local_dir != reg.local_dir)
        save_config(replace(cfg, repos=kept + (reg,)))


def unregister_repo(local_dir: str, keep_declined: bool = False) -> RepoRegistration | None:
    """Remove and return a repo registration by local_dir (None if it wasn't registered). The tools declined
    for it go in both cases, as the no comes before the ingest that registers the repo, which can fail;
    `keep_declined` keeps them, for a caller that isn't the user's own `forget`. Locked read-modify-write so
    a concurrent config update isn't clobbered."""
    with _config_lock():
        cfg = load_config()
        match = next((r for r in cfg.repos if r.local_dir == local_dir), None)
        left = replace(cfg, repos=tuple(r for r in cfg.repos if r.local_dir != local_dir),
                       declined_tools=tuple(d for d in cfg.declined_tools if keep_declined or d[0] != local_dir))
        if left != cfg:
            save_config(left)
    return match


def decline_tool(local_dir: str, tool: str) -> None:
    """Remember that the user doesn't want `tool` installed for the repo at `local_dir`."""
    with _config_lock():
        cfg = load_config()
        if (local_dir, tool) not in cfg.declined_tools:
            save_config(replace(cfg, declined_tools=(*cfg.declined_tools, (local_dir, tool))))


def get_repo(local_dir: str) -> RepoRegistration | None:
    return next((r for r in load_config().repos if r.local_dir == local_dir), None)


def registered_project_name(reg: RepoRegistration) -> str:
    """The project a registered repo is ingested as: the stored `project_name`, else the folder's
    own name -- what `ingest_directory` uses when no name was given, the case where none is stored."""
    from pathlib import Path

    return reg.project_name or Path(reg.local_dir).name or "repo"


def effective_trigger(reg: RepoRegistration | None) -> str:
    """A repo's trigger: its per-repo override, else the install-wide default."""
    if reg is not None and reg.trigger is not None:
        return reg.trigger
    return load_config().resync_trigger


# -- hook enable/disable (post hooks; see core/registry.py) -----------------------------------


def effective_disabled_hooks(local_dir: str | None) -> set[str]:
    """Post hooks disabled for a repo: the install-wide set, plus this repo's per-repo set
    (additive). `local_dir=None` (e.g. a URI ingest with no registered dir) -> install-wide only."""
    cfg = load_config()
    disabled = set(cfg.disabled_hooks)
    if local_dir is not None:
        reg = next((r for r in cfg.repos if r.local_dir == local_dir), None)
        if reg is not None:
            disabled |= set(reg.disabled_hooks)
    return disabled


def set_hook_disabled(name: str, disabled: bool, local_dir: str | None = None) -> None:
    """Persist a hook's enabled/disabled state -- install-wide (`local_dir=None`) or for one
    repo. Disabling adds it to the relevant list; enabling removes it. Idempotent; a no-op
    write is skipped. A per-repo call upserts the repo's registration (creating a minimal one
    if it wasn't registered), mirroring the per-repo `trigger` override."""
    cfg = load_config()
    if local_dir is None:
        current = set(cfg.disabled_hooks)
        new = (current | {name}) if disabled else (current - {name})
        if new != current:
            save_config(replace(cfg, disabled_hooks=tuple(sorted(new))))
        return

    reg = next((r for r in cfg.repos if r.local_dir == local_dir), None)
    current = set(reg.disabled_hooks) if reg is not None else set()
    new = (current | {name}) if disabled else (current - {name})
    if reg is not None and new == current:
        return
    updated = replace(reg if reg is not None else RepoRegistration(local_dir=local_dir),
                      disabled_hooks=tuple(sorted(new)))
    kept = tuple(r for r in cfg.repos if r.local_dir != local_dir)
    save_config(replace(cfg, repos=kept + (updated,)))
