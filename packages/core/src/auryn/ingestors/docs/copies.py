"""The documents that are a translation or an old-version copy of another document in the same repo,
left out of the documentation tier by default.

A site that ships its pages in several languages, or keeps the docs of past releases next to the
current ones, holds the same section many times; a search over them returns the same reason again and
again in place of other sections. Only a copy is left out, never the page it copies:

- **A language or version folder** (`zh-CN/`, `it_IT/`, `v0.21/`, `1.2/`, `version-1.2/`) is a copy folder
  when most of its pages also exist in the main docs -- the same path with that folder changed to English
  (`en/`) or left out (also leaving out a `translations/` or `i18n/` folder above it, and Docusaurus's
  `versioned_docs/<version>/` for `docs/`). Then the whole folder is left out. A folder whose pages exist
  nowhere else (the only docs a project has, or `api/v1/` and `api/v2/` describing two live APIs) stays.
- **A language file** (`README.zh-CN.md` or `index.fr.md` next to `README.md` / `index.md`) is a copy.

English is never left out. ``AURYN_DOC_COPIES=keep`` keeps every document."""

from __future__ import annotations

import os
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable

# Setting it to `keep` keeps every document, copies included.
KEEP_COPIES_ENV = "AURYN_DOC_COPIES"

_LANGUAGES = frozenset((
    "af ar az bg bn ca cs cy da de el eo es et eu fa fi fr ga gl gu he hi hr hu hy id it ja ka kk km kn ko "
    "ky lo lt lv mk ml mn mr ms mt nb ne nl nn pa pl ps pt ro ru si sk sl sq sr sv sw ta te tg th tk tl tr "
    "uk ur uz vi zh"
).split())
"""ISO 639-1 codes a docs site translates into (English, the source, is not one of them)."""

_LOCALE = re.compile(r"^(?P<lang>[A-Za-z]{2})(?P<region>[-_](?:[A-Za-z]{2}|[A-Za-z]{4}))?$")
_VERSION = re.compile(r"^(?:v\d+(?:\.\d+){0,2}|(?:version-|release-)?\d+\.\d+(?:\.\d+)?(?:\.x)?)$", re.I)
_TRANSLATION_ROOTS = frozenset({"translations", "i18n", "locales", "locale", "l10n", "lang", "languages"})
_INDEX_PAGES = frozenset({"readme", "index", "_index"})
"""Every folder has one, so a match on it says nothing about the folder being a copy."""

_LANGUAGE_FILE = re.compile(r"^(?P<stem>.+?)(?P<sep>[._-])(?P<loc>[A-Za-z]{2}(?:[-_][A-Za-z]{2,4})?)(?P<ext>\.[A-Za-z]+)$")


def keep_copies() -> bool:
    """Whether the user asked to keep translated and old-version documents (``AURYN_DOC_COPIES=keep``)."""
    return os.environ.get(KEEP_COPIES_ENV, "").strip().lower() == "keep"


def copies(paths: Iterable[str]) -> dict[str, str]:
    """The documents among `paths` that copy another one of them, each with the reason (for the log)."""
    paths = list(paths)
    have = set(paths)
    # Each page under an English folder (`en/`, `en-US/`, `en_GB/`) also under the name `en/`, so a
    # translation finds its twin in whichever English locale the site uses.
    have_english = {"/".join(parts[:i] + ["en"] + parts[i + 1:])
                    for parts in (path.split("/") for path in paths)
                    for i, name in enumerate(parts[:-1]) if _english(name)}
    folders: dict[tuple[str, str], list[tuple[str, list[str]]]] = defaultdict(list)
    for path in paths:
        parts = path.split("/")
        for i, name in enumerate(parts[:-1]):
            if _translation(name):
                twins = [parts[:i] + ["en"] + parts[i + 1:], parts[:i] + parts[i + 1:]]
                if i and parts[i - 1].lower() in _TRANSLATION_ROOTS:
                    twins.append(parts[:i - 1] + parts[i + 1:])
                folders[("/".join(parts[:i + 1]), "translation")].append((path, ["/".join(t) for t in twins]))
            elif _VERSION.match(name):
                twins = [parts[:i] + parts[i + 1:]]
                if i and parts[i - 1] == "versioned_docs":
                    twins.append(parts[:i - 1] + ["docs"] + parts[i + 1:])
                folders[("/".join(parts[:i + 1]), "old version")].append((path, ["/".join(t) for t in twins]))
    out: dict[str, str] = {}
    for (folder, kind), pages in folders.items():
        telling = [twins for path, twins in pages
                   if posixpath.splitext(posixpath.basename(path))[0].lower() not in _INDEX_PAGES]
        found = sum(1 for twins in telling if any(t in have or t in have_english for t in twins))
        if found >= 2 and 2 * found > len(telling):  # most of its pages, not half
            for path, _twins in pages:
                out.setdefault(path, f"{kind} folder {folder}/ ({found} of {len(telling)} pages also in the main docs)")
    for path in paths:
        folder, name = posixpath.split(path)
        m = _LANGUAGE_FILE.match(name)
        if not m or not _translation(m.group("loc")):
            continue
        # `-`/`_` also join plain words (`config-az.rst`, `portmap-lo.md`): only a README or a region code then
        if m.group("sep") != "." and m.group("stem").lower() != "readme" and not _LOCALE.match(m.group("loc")).group("region"):
            continue
        original = posixpath.join(folder, m.group("stem") + m.group("ext"))
        if original in have:
            out.setdefault(path, f"translation of {original}")
    return out


def _translation(name: str) -> bool:
    """Whether `name` is a language code other than English (`zh`, `zh-CN`, `pt_BR`, `zh-hant`)."""
    m = _LOCALE.match(name)
    return bool(m) and m.group("lang").lower() in _LANGUAGES


def _english(name: str) -> bool:
    """Whether `name` is an English locale (`en`, `en-US`, `en_GB`)."""
    m = _LOCALE.match(name)
    return bool(m) and m.group("lang").lower() == "en"
