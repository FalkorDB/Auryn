"""Which agent surface the MCP server and the session hooks present: a switch (AURYN_SURFACE) so
one install and one graph can serve every arm of an ablation benchmark. Not a user setting.

- "combined" (default): compact text answers with call-site lines and the runtime flag, `ask`.
- "prototype": compact text answers and `ask`, without call-site lines, the runtime flag or the
  static-graph note -- the proto/compact-answers iteration-2 design.
- "evidence": PR #791's design -- JSON answers carrying file, call lines and sites, no `ask`; the
  session hooks point at locate / who_calls instead.

Readers call current() each time (cheap), so a test or a hook sees the environment it runs in.
"""

from __future__ import annotations

import os

ENV = "AURYN_SURFACE"
SURFACES = ("combined", "prototype", "evidence")


def current() -> str:
    """The surface named by $AURYN_SURFACE; anything unknown or unset is "combined"."""
    value = (os.environ.get(ENV) or "combined").strip().lower()
    return value if value in SURFACES else "combined"


def validate() -> None:
    """Raise when $AURYN_SURFACE names no surface -- for the server, so a typo can't silently run
    the wrong arm of a benchmark. The hooks never call this: they must never fail."""
    value = os.environ.get(ENV)
    if value is not None and value.strip().lower() not in SURFACES:
        raise ValueError(f"{ENV}={value!r} is not a surface; use one of {list(SURFACES)}")


def has_ask() -> bool:
    return current() != "evidence"


def call_sites() -> bool:
    return current() == "combined"


def runtime_flag() -> bool:
    return current() == "combined"


def default_format() -> str:
    return "json" if current() == "evidence" else "text"
