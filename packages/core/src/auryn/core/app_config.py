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
import tomllib
from dataclasses import dataclass, field, replace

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
class AgentRegistration:
    """One agent ``install`` registered the MCP server with -- enough for ``uninstall`` to
    reverse it exactly (which agent, which scope, and where its copy of the skill went)."""

    name: str  # e.g. "claude-code"
    scope: str = "user"
    server_name: str = "auryn"  # the name under which the MCP server was registered
    skill_path: str | None = None  # directory the skill was copied to, if any (Claude Code)
    config_path: str | None = None  # the agent config file our entry was merged into (file-based agents)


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
    # What the last ingest indexed, so a rebuild (the schema migration) covers the same files: its
    # `--include-dir/--exclude-dir/--include-ext/--exclude-ext` lists (only the non-empty ones) and
    # whether dependency source was ingested. None = not recorded (registered before Auryn kept
    # them): a rebuild can't tell what was left out, so it is not attempted.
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
    git_info_enabled: bool = False  # collect local git history and public GitHub metadata on ingest
    ingest_deps: bool = False  # machine-wide default: also ingest dependency source (vendor, node_modules, ...).
    # Per-ingest `--include-deps`/`--no-include-deps` (AURYN_INGEST_DEPS) overrides this (see dep_policy).
    # Graph-schema generation this machine last ingested under (graph_model.GRAPH_SCHEMA_VERSION).
    # 0 means "never stamped" (pre-#851, or a fresh install). When it trails the running Auryn's
    # version, local graphs are schema-incompatible and get migrated (see schema_migration). Purely
    # a version marker -- the graph itself is never inspected to decide this.
    schema_version: int = 0
    # Graphs a migration toward `schema_rebuilt_version` has already rebuilt while others were left
    # behind (so the stamp stays): the next attempt skips them instead of rebuilding them again.
    schema_rebuilt_version: int = 0
    schema_rebuilt: tuple[str, ...] = ()
    # The migration's journal: graphs it deleted and hasn't yet rebuilt cleanly -> the languages they
    # held. A graph in it is rebuilt on the next attempt whatever is (or isn't) left of it, and the stamp
    # doesn't advance while it's non-empty.
    schema_rebuilding: dict[str, tuple[str, ...]] = field(default_factory=dict)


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
    data = tomllib.loads(path.read_text())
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
    embed_mode = str(data.get("embeddings", {}).get("mode", "background")).strip().lower()
    if embed_mode not in ("inline", "background", "off"):
        embed_mode = "background"  # a stray value must never break an ingest; fall back to the default
    # Robust against a malformed config: `git_info = false` (a bare value, not a table) would make
    # `.get("enabled")` raise AttributeError and crash every ingest; `enabled = "false"` (a string)
    # is truthy under bool() and would silently opt IN. Require a real TOML boolean `true` in a table.
    gi = data.get("git_info", {})
    git_info_enabled = isinstance(gi, dict) and gi.get("enabled") is True
    ing = data.get("ingest", {})  # require a real TOML boolean `true` in a table, like git_info above
    ingest_deps = isinstance(ing, dict) and ing.get("deps") is True
    try:
        schema_version = int(data.get("schema_version", 0))
    except (TypeError, ValueError, OverflowError):
        schema_version = 0  # a stray value (text, inf, …) must never break an ingest
    journal = data.get("schema_rebuilding", {})
    journal = {str(g): tuple(str(x) for x in langs) for g, langs in journal.items()
               if isinstance(langs, list)} if isinstance(journal, dict) else {}
    rebuilt = data.get("schema_rebuilt", {})
    rebuilt = rebuilt if isinstance(rebuilt, dict) else {}
    rebuilt_version = rebuilt.get("version", 0)
    return Config(backend=backend, agents=agents, resync_trigger=trigger, repos=repos,
                  disabled_hooks=disabled_hooks, embed_mode=embed_mode,
                  git_info_enabled=git_info_enabled, ingest_deps=ingest_deps,
                  schema_version=schema_version,
                  schema_rebuilt_version=rebuilt_version if isinstance(rebuilt_version, int) else 0,
                  schema_rebuilt=tuple(str(g) for g in rebuilt.get("graphs", []) if isinstance(g, str)),
                  schema_rebuilding=journal)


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
    if config.embed_mode and config.embed_mode != "background":
        doc["embeddings"] = {"mode": config.embed_mode}  # only persist a non-default mode
    if config.git_info_enabled:
        doc["git_info"] = {"enabled": True}
    if config.ingest_deps:
        doc["ingest"] = {"deps": True}  # only persist the non-default (opt-in)
    if config.schema_version:
        doc["schema_version"] = config.schema_version
    if config.schema_rebuilt:
        doc["schema_rebuilt"] = {"version": config.schema_rebuilt_version, "graphs": list(config.schema_rebuilt)}
    if config.schema_rebuilding:
        doc["schema_rebuilding"] = {g: list(langs) for g, langs in config.schema_rebuilding.items()}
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
    path.write_text(tomli_w.dumps(doc))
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
        save_config(replace(load_config(), schema_version=int(version), schema_rebuilt_version=0,
                            schema_rebuilt=()))


def begin_graph_rebuild(graph_name: str, languages) -> None:
    """Journal `graph_name` (and the languages it holds) BEFORE the migration deletes it, so a rebuild
    that fails part-way is redone on the next attempt (see Config.schema_rebuilding)."""
    with _config_lock():
        cfg = load_config()
        langs = tuple(sorted(set(cfg.schema_rebuilding.get(graph_name, ())) | set(languages)))
        save_config(replace(cfg, schema_rebuilding={**cfg.schema_rebuilding, graph_name: langs}))


def mark_graph_rebuilt(graph_name: str, version: int) -> None:
    """Record that the migration toward `version` rebuilt `graph_name` cleanly: out of the journal, into
    Config.schema_rebuilt."""
    with _config_lock():
        cfg = load_config()
        done = cfg.schema_rebuilt if cfg.schema_rebuilt_version == version else ()
        journal = {g: v for g, v in cfg.schema_rebuilding.items() if g != graph_name}
        save_config(replace(cfg, schema_rebuilt_version=int(version), schema_rebuilding=journal,
                            schema_rebuilt=done + (() if graph_name in done else (graph_name,))))


def set_embed_mode(mode: str) -> None:
    """Persist how auto-embed runs: ``inline`` (synchronous, blocks the ingest), ``background``
    (hand to the detached embed daemon; the default), or ``off``. Durable in ~/.auryn/config.toml;
    AURYN_EMBED_MODE is the per-run override (see embeddings.embedder.embed_mode)."""
    from dataclasses import replace

    if mode not in ("inline", "background", "off"):
        raise ValueError(f"embed mode must be one of ('inline', 'background', 'off'), got {mode!r}")
    save_config(replace(load_config(), embed_mode=mode))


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


def unregister_repo(local_dir: str) -> RepoRegistration | None:
    """Remove and return a repo registration by local_dir (None if it wasn't registered). Locked
    read-modify-write so a concurrent config update isn't clobbered."""
    with _config_lock():
        cfg = load_config()
        match = next((r for r in cfg.repos if r.local_dir == local_dir), None)
        if match is not None:
            save_config(replace(cfg, repos=tuple(r for r in cfg.repos if r.local_dir != local_dir)))
    return match


def get_repo(local_dir: str) -> RepoRegistration | None:
    return next((r for r in load_config().repos if r.local_dir == local_dir), None)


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
