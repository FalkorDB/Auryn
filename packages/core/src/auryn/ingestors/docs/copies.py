"""The translated documents of a repo, left out of the documentation tier by default.

A site that ships its pages in several languages holds the same section many times; a search over them
returns the same reason again and again, in a language the agent does not search in. A document is a
translation by its path alone:

- **under a language folder**: a folder named with a non-English locale code (`docs/de/`, `zh-CN/`,
  `pt_BR/`, `translations/zh_CN/`);
- **a language file**: a name ending in one (`README.zh-CN.md`, `index.fr.md`, `README_ja.md`).

English is never left out. Since the path alone decides, a document's status changes only when its path
does. ``AURYN_DOC_COPIES=keep`` keeps every document."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable

# Setting it to `keep` keeps every document, translations included.
KEEP_COPIES_ENV = "AURYN_DOC_COPIES"

_LANGUAGES = frozenset((
    "af ar az bg bn ca cs cy da de el eo es et eu fa fi fr ga gl gu he hi hr hu hy id it ja ka kk km kn ko "
    "ky lo lt lv mk ml mn mr ms mt nb ne nl nn pa pl ps pt ro ru si sk sl sq sr sv sw ta te tg th tk tl tr "
    "uk ur uz vi zh"
).split())
"""ISO 639-1 codes a docs site translates into (English, the source, is not one of them)."""

_LOCALE = re.compile(r"^(?P<lang>[A-Za-z]{2})(?P<region>[-_](?:[A-Za-z]{2}|[A-Za-z]{4}))?$")
_LANGUAGE_FILE = re.compile(r"^(?P<stem>.+?)(?P<sep>[._-])(?P<loc>[A-Za-z]{2}(?:[-_][A-Za-z]{2,4})?)(?P<ext>\.[A-Za-z]+)$")


def keep_copies() -> bool:
    """Whether the user asked to keep translated documents (``AURYN_DOC_COPIES=keep``)."""
    return os.environ.get(KEEP_COPIES_ENV, "").strip().lower() == "keep"


def copy_reason(path: str) -> str | None:
    """Why the document at `path` is a translation (for the log), or None when it is not one."""
    parts = path.split("/")
    for name in parts[:-1]:
        if _translation(name):
            return f"language folder {name}/"
    m = _LANGUAGE_FILE.match(parts[-1])
    if not m or not _translation(m.group("loc")):
        return None
    # `-`/`_` also join plain words (`config-az.rst`, `portmap-lo.md`): only a README or a region code then
    if m.group("sep") != "." and m.group("stem").lower() != "readme" and not _LOCALE.match(m.group("loc")).group("region"):
        return None
    return "language file"


def copies(paths: Iterable[str]) -> dict[str, str]:
    """The translated documents among `paths`, each with the reason (for the log)."""
    return {path: why for path in paths if (why := copy_reason(path))}


def _translation(name: str) -> bool:
    """Whether `name` is a language code other than English (`zh`, `zh-CN`, `pt_BR`, `zh-hant`)."""
    m = _LOCALE.match(name)
    return bool(m) and m.group("lang").lower() in _LANGUAGES
