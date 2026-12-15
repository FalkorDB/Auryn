"""An embedder that calls the user's own embedding API instead of the built-in local model.

It speaks the common ``POST {url}/embeddings`` request -- ``{"model": ..., "input": [texts]}`` in,
``{"data": [{"index": i, "embedding": [...]}, ...]}`` out -- which OpenAI, Ollama, vLLM, LM Studio,
Hugging Face TEI and a LiteLLM proxy (in front of anything else) all answer. Auryn ships no code for
any one provider: the user brings the URL, the model and, if the API needs one, the name of the
environment variable that holds the key (see ``app_config.EmbedEndpoint``).

stdlib ``urllib`` only, so this adds no dependency. Failures are raised as `EmbeddingAPIError` with a
``kind`` the callers act on: retry later (``rate``, ``server``, ``unreachable``), stop and tell the
user (``auth``, ``no_key``, ``quota``, ``bad_response``, ``dim``), or cut the text (``too_long``,
handled here).
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from auryn.core.app_config import EmbedEndpoint

logger = logging.getLogger(__name__)

RETRYABLE_KINDS = frozenset({"rate", "server", "unreachable"})
"""Failures that can pass on their own: the daemon tries the graph again later."""

_TOO_LONG = re.compile(
    r"too long|context length|maximum context|too many tokens|token limit|input length|"
    r"exceeds|max_tokens|maximum.{0,20}tokens",
    re.IGNORECASE,
)
_QUOTA = re.compile(r"quota|billing|credit|insufficient", re.IGNORECASE)
_MIN_CHARS = 256  # below this, cutting a "too long" text again won't help: give up on it

_MAX_RETRY_AFTER = 60.0  # a longer Retry-After stops the run instead of sleeping through it

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


class EmbeddingAPIError(RuntimeError):
    """The embedding API failed. ``kind`` says how: auth | no_key | quota | rate | too_long | server
    | unreachable | bad_response | dim. The message is written for the user, e.g.
    ``key rejected (401) by api.openai.com: Incorrect API key provided``."""

    def __init__(self, kind: str, message: str, *, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE_KINDS


def is_local_url(url: str) -> bool:
    """True when the API runs on this machine, so the code it embeds never leaves it."""
    host = (urlsplit(url).hostname or "").lower()
    if host in _LOCAL_HOSTS or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback  # all of 127.0.0.0/8, and ::1 however it is written
    except ValueError:
        return False


def endpoint_host(url: str) -> str:
    """``host[:port]`` of the API, the part a user recognizes (``localhost:11434``, ``api.openai.com``).
    Never the ``user:password@`` part of a URL, so it is safe to print and to record in a graph."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:  # a bad port, an unbalanced IPv6 bracket
        return url.split("@")[-1]
    if not host:
        return url.split("@")[-1]
    if ":" in host:  # IPv6
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def redact_url(url: str) -> str:
    """`url` safe to print or log: no ``user:password@`` part, and no query values (a query can
    carry a key, ``?api-key=...``) -- only their names, ``?api-key=***``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.split("@")[-1].split("?")[0]
    netloc = parts.netloc.rsplit("@", 1)[-1]
    query = "&".join(f"{pair.split('=', 1)[0]}=***" if "=" in pair else pair
                     for pair in parts.query.split("&")) if parts.query else ""
    return parts._replace(netloc=netloc, query=query, fragment="").geturl()


def endpoint_model_id(endpoint: EmbedEndpoint) -> str:
    """The identity a graph records for vectors made by this API: everything that decides which
    vector a piece of code gets. That is the model, where it runs (host and path: one proxy can serve
    different models at ``/team-a/v1`` and ``/team-b/v1``, and the same model name served elsewhere
    -- another version, another quantization -- is not promised to give the same vectors) and the
    document prefix. A base URL and the same URL ending in ``/embeddings`` are one identity. The query
    prefix is left out: it changes the query vector only, never a stored one. No credentials: a URL's
    ``user:password@`` is dropped, and the prefix is recorded as a short hash."""
    path = urlsplit(embeddings_url(endpoint.url)).path
    path = path[: -len("/embeddings")].rstrip("/") if path.endswith("/embeddings") else path.rstrip("/")
    identity = f"{endpoint.model}@{endpoint_host(endpoint.url)}{path}"
    if endpoint.document_prefix:
        digest = hashlib.sha256(endpoint.document_prefix.encode("utf-8")).hexdigest()[:8]
        identity += f"#doc-prefix={digest}"
    return identity


def embeddings_url(url: str) -> str:
    """The request URL: the configured base plus ``/embeddings`` on its PATH, unless the user already
    gave the full path. A query string (``?api-version=...``) is kept, after the path."""
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    if not path.endswith("/embeddings"):
        path += "/embeddings"
    return parts._replace(path=path, fragment="").geturl()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect. A request carries the API key in its ``Authorization`` header, and
    urllib copies that header onto a redirected request whatever its host -- a redirect could hand
    the key to another server. An embeddings API answers where it is configured; a redirect means
    the URL is wrong, and the error says where to point it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise EmbeddingAPIError(
            "bad_response",
            f"{endpoint_host(req.full_url)} redirected the request ({code}) to {endpoint_host(newurl)}; "
            f"Auryn doesn't follow redirects (they would carry the API key) -- set the URL it redirects to",
            status=code,
        )


_OPENER = urllib.request.build_opener(_NoRedirect)
# A local endpoint never goes through a proxy: a proxy from the environment would carry code that
# `embedder set` told the user stays on this machine.
_LOCAL_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


class HttpEmbedder:
    """`Embedder` over the user's embedding API. Construction does no I/O; the first `embed` call
    makes the first request. ``dim`` comes from the config (filled in by `auryn embedder set`), or
    from the first answer when the config has none."""

    def __init__(
        self,
        endpoint: EmbedEndpoint,
        *,
        timeout: float = 60.0,
        max_batch: int = 64,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint
        self.model_id = endpoint_model_id(endpoint)
        self.dim = endpoint.dim or 0
        self.host = endpoint_host(endpoint.url)
        self._url = embeddings_url(endpoint.url)
        self._timeout = timeout
        self._max_batch = max(1, max_batch)
        self._max_retries = max(0, max_retries)
        self._sleep = sleep
        self.query_timeout = min(timeout, 15.0)  # a search waits on embed_query; callers may lower it

    # -- Embedder protocol -----------------------------------------------------------------------
    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        prefix = self.endpoint.document_prefix
        items = [prefix + t for t in texts]
        out: list[list[float]] = []
        for i in range(0, len(items), self._max_batch):
            out.extend(self._embed_items(items[i : i + self._max_batch]))
        return out

    def embed_query(self, text: str) -> list[float]:
        # A search waits on this call: one attempt, a short timeout, no backoff sleeps.
        return self._post([self.endpoint.query_prefix + text], timeout=self.query_timeout)[0]

    # -- internals -------------------------------------------------------------------------------
    def _embed_items(self, items: list[str]) -> list[list[float]]:
        """Embed one batch. A "too long" answer splits the batch to find the long text, then cuts
        that text in half until the API accepts it (the start of a function says the most about it)."""
        try:
            return self._request(items)
        except EmbeddingAPIError as exc:
            if exc.kind != "too_long":
                raise
            if len(items) > 1:
                mid = len(items) // 2
                return self._embed_items(items[:mid]) + self._embed_items(items[mid:])
            text = items[0]
            if len(text) <= _MIN_CHARS:
                raise
            logger.info("Embedding API said a %d-character text is too long; retrying with half", len(text))
            return self._embed_items([text[: len(text) // 2]])

    def _request(self, items: list[str]) -> list[list[float]]:
        """One batch, retrying the failures that pass on their own (rate limit, server error, network)."""
        delay = 1.0
        for attempt in range(self._max_retries + 1):
            try:
                return self._post(items)
            except EmbeddingAPIError as exc:
                if not exc.retryable or attempt == self._max_retries:
                    raise
                if exc.retry_after is not None and exc.retry_after > _MAX_RETRY_AFTER:
                    raise  # never retry before the API's time; the daemon tries the graph again later
                wait = exc.retry_after if exc.retry_after is not None else delay
                logger.warning("Embedding API: %s; retrying in %.0f s (%d/%d)", exc, wait, attempt + 1, self._max_retries)
                self._sleep(wait)
                delay = min(delay * 2, 30.0)
        raise AssertionError("unreachable")  # pragma: no cover

    def _api_key(self) -> str | None:
        name = self.endpoint.api_key_env
        if not name:
            return None
        key = os.environ.get(name, "").strip()
        if not key:
            raise EmbeddingAPIError(
                "no_key",
                f"the API key variable {name} is not set in this process "
                f"(set it where Auryn runs, or change it with `auryn embedder set`)",
            )
        return key

    def _post(self, inputs: list[str], *, timeout: float | None = None) -> list[list[float]]:
        body = json.dumps({"model": self.endpoint.model, "input": inputs}).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "auryn"}
        key = self._api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"

        try:
            request = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
        except ValueError as exc:  # not a URL urllib can send to (a hand-edited config)
            raise EmbeddingAPIError("bad_response", f"the API URL {self.host!r} is not usable: {exc}") from None
        try:
            opener = _LOCAL_OPENER if is_local_url(self._url) else _OPENER
            with opener.open(request, timeout=timeout or self._timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc, key=key) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise EmbeddingAPIError("unreachable", f"can't reach {self.host}: {reason}") from None
        return self._parse(raw, len(inputs))

    def _http_error(self, exc: urllib.error.HTTPError, *, key: str | None = None) -> EmbeddingAPIError:
        status = exc.code
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 -- the body is only for the message
            text = ""
        if key:  # a provider may echo the key it rejected ("Incorrect API key provided: sk-..."): never pass it on
            text = text.replace(key, "***")
        detail = _error_detail(text)
        where = f"({status}) by {self.host}" + (f": {detail}" if detail else "")
        if status in (401, 403):
            return EmbeddingAPIError("auth", f"key rejected {where}", status=status)
        if status == 402 or (status == 429 and _QUOTA.search(text)):
            return EmbeddingAPIError("quota", f"quota or billing limit reached {where}", status=status)
        if status == 429:
            return EmbeddingAPIError("rate", f"rate limited {where}", status=status,
                                     retry_after=_retry_after(exc.headers.get("Retry-After") if exc.headers else None))
        if status == 413 or (status in (400, 422) and _TOO_LONG.search(text)):
            return EmbeddingAPIError("too_long", f"text too long for the model {where}", status=status)
        if status >= 500:
            return EmbeddingAPIError("server", f"server error {where}", status=status)
        if status == 404:
            return EmbeddingAPIError(
                "bad_response", f"nothing found at {redact_url(self._url)} {where} -- check the URL and the model name",
                status=status)
        return EmbeddingAPIError("bad_response", f"request rejected {where}", status=status)

    def _parse(self, raw: bytes, expected: int) -> list[list[float]]:
        not_api = EmbeddingAPIError(
            "bad_response", f"{redact_url(self._url)} doesn't answer like an embeddings API (expected data[].embedding)")
        try:
            payload = json.loads(raw)
            data = payload["data"]
        except (ValueError, KeyError, TypeError):
            raise not_api from None
        if not isinstance(data, list) or len(data) != expected:
            raise not_api
        if not all(isinstance(d, dict) for d in data):
            raise not_api
        indices = [d.get("index") for d in data]
        if all(i is None for i in indices):
            rows = data  # no indices: the answer is in input order
        elif all(isinstance(i, int) and not isinstance(i, bool) for i in indices) and sorted(indices) == list(
                range(expected)):
            rows = sorted(data, key=lambda d: d["index"])
        else:
            raise not_api  # duplicate, missing or out-of-range indices: no way to pair vectors with inputs
        try:
            vectors = [[float(x) for x in row["embedding"]] for row in rows]
        except (KeyError, TypeError, ValueError):
            vectors = None
        if not vectors or not all(vectors):
            raise not_api
        size = len(vectors[0])
        if any(len(v) != size for v in vectors):
            raise not_api
        if not self.dim:
            self.dim = size
        elif size != self.dim:
            raise EmbeddingAPIError(
                "dim",
                f"{self.host} returned {size}-dimension vectors for {self.endpoint.model}, but this "
                f"setup expects {self.dim} -- run `auryn embedder set` again if the model changed",
            )
        return vectors


def _error_detail(text: str) -> str:
    """The provider's own error message, short: OpenAI-style ``{"error": {"message": ...}}``,
    ``{"error": "..."}`` (Ollama), ``{"detail": ...}`` / ``{"message": ...}``, else the raw text."""
    text = text.strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict) and err.get("message"):
            text = str(err["message"])
        elif isinstance(err, str):
            text = err
        elif payload.get("detail") or payload.get("message"):
            text = str(payload.get("detail") or payload.get("message"))
    text = " ".join(text.split())
    return text[:200] + ("…" if len(text) > 200 else "")


def _retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header: delay-seconds or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None  # unparseable: fall back to our own backoff
    if when is None:
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))
