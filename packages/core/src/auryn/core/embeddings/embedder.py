"""Pluggable text embedders for semantic code search.

The default is a **local** model run through fastembed's ONNX runtime -- no PyTorch. fastembed
is auto-installed on demand (opt-out, exactly like the live-DB drivers via
`core.plugins.ensure_importable`), so a base install stays lean and only pays for it the first
time embeddings are actually built.

The chosen model fixes the vector **dimension**, and a FalkorDB vector index is fixed-dimension.
So the model id + dim are treated as **graph-wide** facts (config), never per-node: switching the
embedder means dropping the index and re-embedding the whole graph. That keeps per-node storage
to just the vector -- no `embed_model`/`embed_dim`/`embed_hash` bookkeeping. The presence or
absence of the `embedding` property is itself the "needs embedding?" state.

Default: `jinaai/jina-embeddings-v2-base-code` -- code-trained, 768-dim, 8192-token context (long
enough to embed whole function/class bodies without truncation), Apache-2.0, and the only
code-specific model in fastembed's ONNX roster. A user can instead point Auryn at their own
embedding API (the ``[embeddings]`` url/model in config.toml, written by `auryn embedder set`):
`get_embedder` then returns an `HttpEmbedder` (see http.py).
"""

from __future__ import annotations

import logging
import os
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_MODEL = "jinaai/jina-embeddings-v2-base-code"
DEFAULT_LOCAL_DIM = 768


def _optout_third_party_telemetry() -> None:
    """Turn OFF the telemetry that onnxruntime (via fastembed) and the Hugging Face hub enable by
    DEFAULT in their official builds. onnxruntime's shipped Privacy.md says telemetry is ON and is
    disabled by setting ``ORT_DISABLE_TELEMETRY`` before onnxruntime initializes; the HF hub reads
    ``HF_HUB_DISABLE_TELEMETRY`` on import. Auryn's semantic search is meant to be local-only, so we
    opt the user out automatically -- no configuration, prompt or action required (issue #864).

    ``setdefault`` is the whole mechanism: it never overrides a value the user set themselves, so
    anyone who deliberately wants telemetry on (``ORT_DISABLE_TELEMETRY=0``) is still honored -- but
    they have to opt *in*; the default involves them in nothing. Idempotent, so it is safe to call
    both at import (below) and at each fastembed import site."""
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


def _disable_onnxruntime_telemetry_events() -> None:
    """Belt to the env var's suspenders, for Windows. ``ORT_DISABLE_TELEMETRY`` disables onnxruntime's
    1DS SDK path (Linux/macOS) but NOT its legacy Windows TraceLogging/ETW backend -- only the C API
    ``DisableTelemetryEvents`` (exposed in Python as ``onnxruntime.disable_telemetry_events``) does. So
    on Windows the env var alone leaves telemetry on; call this too, after onnxruntime is importable
    and before the first inference session is created.

    Best-effort and cross-platform (harmless where the env var already did the job): a wheel without
    the API, or any failure, is ignored -- the env default still covers the 1DS path. onnxruntime may
    still emit one minimal initialization event before this can run. See issue #864."""
    try:
        import onnxruntime

        disable = getattr(onnxruntime, "disable_telemetry_events", None)
        if callable(disable):
            disable()
    except Exception:  # noqa: BLE001 -- a telemetry opt-out must never break embedding
        logger.debug("onnxruntime telemetry-disable API unavailable or failed", exc_info=True)


# Run at import: this module is the sole gateway to fastembed/onnxruntime (the only `import
# fastembed` in the codebase is lazy, inside the functions below), and any path that embeds imports
# this module first -- so this lands before onnxruntime is ever initialized.
_optout_third_party_telemetry()


def embeddings_enabled(explicit: bool | None = None) -> bool:
    """Whether the ingest pipeline builds embeddings after a sync. **On by default.** Embeddings are
    built by a detached background daemon, off the ingest critical path (see embeddings.daemon), so
    they no longer slow a sync down -- there's no reason to make it an opt-in choice, and no install
    prompt for it. Resolved in precedence order:

    1. `explicit` -- an in-code override (wins over everything).
    2. `AURYN_EMBED` env var, when set to a non-empty value -- a low-level escape hatch
       (1/true/yes/on -> on; anything else, e.g. 0 -> off). Set `AURYN_EMBED=0` to turn the
       post-ingest embed off offline, in CI, or on a minimal install that can't fetch the model.
    3. default: on.
    """
    if explicit is not None:
        return explicit
    raw = os.environ.get("AURYN_EMBED")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return True


def configured_model() -> str | None:
    """An embedding-model override from the environment (AURYN_EMBED_MODEL), or None for the
    default local model. Kept here so the CLI and the auto-embed hook agree on the source."""
    return os.environ.get("AURYN_EMBED_MODEL", "").strip() or None


def configured_endpoint():
    """The user's own embedding API from ~/.auryn/config.toml (`auryn embedder set`), or None.
    An unreadable config means None -- a broken file must never break an ingest or a search."""
    try:
        from auryn.core.app_config import load_config

        return load_config().embed_endpoint
    except Exception:  # noqa: BLE001
        logger.debug("could not read the embedding endpoint from config", exc_info=True)
        return None


EMBED_MODES = ("inline", "background", "off")

DEFAULT_EMBED_MODE = "background"
"""How the post-ingest embed pass runs when auto-embed is on. **background** by default: the
heavy ONNX compute is handed to a detached, single-flight daemon so the graph is returned (and is
queryable) the moment it's built, instead of the ingest call blocking on every vector. ``inline``
restores the old synchronous behaviour (used by the serverless/quickstart and explicit-``--host``
paths, whose ad-hoc connection a separate daemon couldn't reach); ``off`` skips embedding."""


def embed_mode(explicit: str | None = None) -> str:
    """Resolve how auto-embed runs, in the same precedence shape as `embeddings_enabled`:
    an in-code `explicit` override, then `AURYN_EMBED_MODE`, then the durable `[embeddings] mode`
    install setting, then `DEFAULT_EMBED_MODE`. An unrecognised value falls back to the default
    rather than raising -- a stray env/config typo must never break an ingest."""
    for candidate in (explicit, os.environ.get("AURYN_EMBED_MODE")):
        if candidate and candidate.strip().lower() in EMBED_MODES:
            return candidate.strip().lower()
        if candidate and candidate.strip():
            # A set-but-invalid value: ignore it (fall through to the next source), but don't crash.
            continue
    try:
        from auryn.core.app_config import load_config

        configured = (load_config().embed_mode or "").strip().lower()
        if configured in EMBED_MODES:
            return configured
    except Exception:
        pass
    return DEFAULT_EMBED_MODE

# Embedding dimension for the models we support out of the box, so callers can size the vector
# index without importing (and downloading) the model just to ask. fastembed reports the true dim
# via list_supported_models(); `known_dim` falls back to that for anything not listed here.
_KNOWN_DIMS: dict[str, int] = {
    "jinaai/jina-embeddings-v2-base-code": 768,
    "jinaai/jina-embeddings-v2-small-en": 512,
    "BAAI/bge-small-en-v1.5": 384,
    "BAAI/bge-base-en-v1.5": 768,
    "sentence-transformers/all-MiniLM-L6-v2": 384,
    "nomic-ai/nomic-embed-text-v1.5": 768,
}


@runtime_checkable
class Embedder(Protocol):
    """Turns text into fixed-dimension vectors. `model_id` + `dim` identify the vector space;
    changing either invalidates every stored vector (see module docstring)."""

    model_id: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of documents. Returns one vector (list of floats) per input, in order."""

    def embed_query(self, text: str) -> list[float]:
        """Embed a single search query. Separate entry point so an asymmetric model can encode
        queries differently from documents; symmetric models just reuse `embed`."""


def _known_static_dim(model_id: str) -> int | None:
    """The static table's size for `model_id`, matched case-insensitively as fastembed matches it."""
    if model_id in _KNOWN_DIMS:
        return _KNOWN_DIMS[model_id]
    lowered = model_id.lower()
    return next((d for m, d in _KNOWN_DIMS.items() if m.lower() == lowered), None)


def known_dim(model_id: str, *, auto_install: bool | None = None) -> int:
    """The embedding dimension for `model_id`. Uses the static table for known models; otherwise
    asks fastembed's model registry (which may trigger the opt-out fastembed install)."""
    known = _known_static_dim(model_id)
    if known is not None:
        return known
    from auryn.core.plugins import ensure_importable

    _optout_third_party_telemetry()  # before fastembed/onnxruntime import (co-located; #864)
    fastembed = ensure_importable("fastembed", "fastembed>=0.4", auto_install=auto_install)
    for spec in fastembed.TextEmbedding.list_supported_models():
        if str(spec.get("model", "")).lower() == model_id.lower():  # fastembed matches names case-insensitively
            return int(spec["dim"])
    raise ValueError(f"Unknown embedding model {model_id!r}: not in the static table or fastembed's registry.")


class FastEmbedEmbedder:
    """Local embedder over fastembed's ONNX runtime (no torch). The model is loaded lazily on the
    first `embed`, so constructing one is cheap and import-safe; the (possibly large) model
    download happens only when embeddings are actually computed."""

    def __init__(
        self,
        model_id: str = DEFAULT_LOCAL_MODEL,
        dim: int | None = None,
        *,
        auto_install: bool | None = None,
    ) -> None:
        self.model_id = model_id
        self._dim = dim if dim is not None else _known_static_dim(model_id)
        self._auto_install = auto_install
        self._model = None

    @property
    def dim(self) -> int:
        """The model's vector size. Known models answer from the static table; any other fastembed
        model is looked up in fastembed's registry on first use (not guessed: a wrong size builds an
        index no vector fits)."""
        if self._dim is None:
            self._dim = known_dim(self.model_id, auto_install=self._auto_install)
        return self._dim

    @dim.setter
    def dim(self, value: int) -> None:
        self._dim = value

    def _ensure_model(self):
        if self._model is None:
            from auryn.core.plugins import ensure_importable

            _optout_third_party_telemetry()  # before fastembed/onnxruntime import (co-located; #864)
            fastembed = ensure_importable("fastembed", "fastembed>=0.4", auto_install=self._auto_install)
            _disable_onnxruntime_telemetry_events()  # Windows TraceLogging path, before the session (#864)
            self._model = fastembed.TextEmbedding(model_name=self.model_id)
        return self._model

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._ensure_model()
        # fastembed returns an iterator of numpy float32 arrays (already L2-normalized for the
        # supported models); coerce to plain lists of Python floats so nothing numpy crosses into
        # the graph-write layer or a pickle boundary.
        return [[float(x) for x in vec] for vec in model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        model = self._ensure_model()
        query_embed = getattr(model, "query_embed", None)
        if query_embed is not None:
            # Some fastembed models expose an asymmetric query encoder; use it when present.
            return [[float(x) for x in v] for v in query_embed([text])][0]
        return self.embed([text])[0]

    def count_tokens(self, text: str) -> int | None:
        """The model tokenizer's exact token count for `text`, or None when the installed fastembed
        has no token-count API. Used to size documents and batches by the real attention length
        instead of a characters proxy (#882). fastembed's `token_count` sums the tokenizer's
        attention mask, matching what `embed` feeds the model."""
        model = self._ensure_model()
        token_count = getattr(model, "token_count", None)
        if not callable(token_count):
            return None
        return int(token_count(text))


def get_embedder(model_id: str | None = None, *, auto_install: bool | None = None) -> Embedder:
    """The embedder to use. Every process resolves it the same way, so indexing, the embed daemon,
    `search_code` and the hooks agree on one model:

    1. `model_id` -- an explicit fastembed model (`auryn embed --model`).
    2. AURYN_EMBED_MODEL -- a fastembed model for this environment.
    3. The user's own embedding API from config.toml (`auryn embedder set`) -> `HttpEmbedder`.
    4. The built-in local model.
    """
    model_id = model_id or configured_model()
    if model_id is None:
        endpoint = configured_endpoint()
        if endpoint is not None:
            from auryn.core.embeddings.http import HttpEmbedder

            return HttpEmbedder(endpoint)
    return FastEmbedEmbedder(model_id or DEFAULT_LOCAL_MODEL, auto_install=auto_install)


def embedder_identity(model_id: str | None = None):
    """A hashable key that changes whenever `get_embedder(model_id)` would return a different
    embedder -- for callers that keep one embedder alive across calls (the MCP server, the embed
    daemon) and must notice `auryn embedder set` without a restart."""
    model_id = model_id or configured_model()
    return ("model", model_id) if model_id is not None else ("endpoint", configured_endpoint())
