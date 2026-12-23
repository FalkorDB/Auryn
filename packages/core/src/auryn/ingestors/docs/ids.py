"""Canonical id scheme for the documentation graph (ADR 0009), the same shape as the other ingestors
(`<lang>://<project>/...`) so one graph holds code and docs with interchangeable ids.

- A document is `docs://<project>/doc/<path>`.
- A section is keyed off its document plus its de-duplicated anchor --
  `docs://<project>/doc/<path>#<anchor>` -- so the id reads like the GitHub URL of the heading
  and stays stable while the text around it moves. A heading whose anchor is empty (all
  punctuation) is keyed `_` (de-duplicated like any other anchor).

A project's name may hold a `/` (`app/library` next to `app` in one graph), so a project's documents are the
ids that start with `docs://<project>/doc/`, not with `docs://<project>/`. KNOWN LIMITATION: a project named
`<other>/doc` can't share a graph with `<other>`: both own the ids under `docs://<other>/doc/`, as a project
named `<other>/module` and `<other>` do for Python code (core.graph_client._owned_ids). A name that holds
`/doc/` (`acme/doc/tools`) is read as `acme`, so that project's documents don't link to its code.
"""

from __future__ import annotations

__all__ = ["ID_PREFIX", "project_id", "file_id", "section_id"]

ID_PREFIX = "docs://"


def project_id(project_name: str) -> str:
    return f"{ID_PREFIX}{project_name}"


def file_id(proj_id: str, rel_path: str) -> str:
    # Only an exact leading `./` is stripped -- NOT every leading dot/slash (`.lstrip('./')` would turn
    # `.github/README.md` into `github/README.md`).
    rel = rel_path.replace(chr(92), "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return f"{proj_id}/doc/{rel}"


def section_id(file_id_: str, key: str) -> str:
    """A section's id: its document's id and `key`, the section's de-duplicated anchor (or `_`-based key
    for an empty one)."""
    return f"{file_id_}#{key}"
