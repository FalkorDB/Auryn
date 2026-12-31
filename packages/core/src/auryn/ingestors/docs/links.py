"""Link-target helpers shared by the producer (LINKS_TO between documents) and the `docs` stitch
(LINKS_TO of code files): which targets stay inside the repo, and where a relative one points."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import unquote

# The suffixes of a document (plugin.py registers them; the stitch skips links to them).
DOCUMENT_SUFFIXES = (".md", ".markdown", ".mdx")

# `http:`, `mailto:`, `vscode:` ... -- anything with a scheme, and protocol-relative `//host/...`.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
# At most nine digits: no file has more lines, and `int` refuses a number of thousands of digits.
_LINE_FRAGMENT = re.compile(r"^L(\d{1,9})(?:C\d+)?(?:-L?(\d{1,9})(?:C\d+)?)?$")


def is_external(target: str) -> bool:
    return bool(_SCHEME.match(target)) or target.startswith("//")


def split_target(target: str) -> tuple[str, str]:
    """The path and the fragment of a link target, with any `?query` dropped and %-escapes decoded in both
    (`guide.md#h%C3%A9llo` -> `guide.md`, `héllo`)."""
    path, _, fragment = target.partition("#")
    path = path.split("?", 1)[0]
    return unquote(path), unquote(fragment)


def resolve_path(from_path: str, target_path: str) -> str | None:
    """The repo-relative path a relative link in `from_path` points at, or None when it leaves the
    repo. An empty `target_path` (a bare `#fragment`) is the document itself; a leading `/` is the
    repo root, as on GitHub."""
    if not target_path:
        return from_path
    if target_path.startswith("/"):
        joined = target_path.lstrip("/")
    else:
        joined = posixpath.join(posixpath.dirname(from_path), target_path)
    norm = posixpath.normpath(joined) if joined else "."
    if norm == "." or norm == ".." or norm.startswith("../"):
        return None
    return norm


def line_range(fragment: str) -> tuple[int, int] | None:
    """The line range of a GitHub-style line fragment (`L40`, `L40-L52`, `L40C3-L52C1`), or None."""
    m = _LINE_FRAGMENT.match(fragment)
    if not m:
        return None
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) else lo
    return (lo, hi) if lo <= hi else (hi, lo)
