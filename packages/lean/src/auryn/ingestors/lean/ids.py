"""Canonical ids for the Lean graph, rooted at `lean://<project_name>`.

Lean names are case-sensitive (`structure Value` beside `def value`), so unlike most ingestors nothing is
lowercased. A declaration is keyed by its full name; a private one by its module too, since two files may each
declare a private `helper` (Lean itself mangles it as `_private.<Module>.0.helper`)."""

from __future__ import annotations


def project_id(project_name: str) -> str:
    return f"lean://{project_name}"


def normalize_path(rel_path: str) -> str:
    """A repo-relative path with `/` separators and no leading `./` (only that literal prefix: a leading dot
    is part of a name like `.tools/`)."""
    p = rel_path.replace(chr(92), "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def file_id(proj_id: str, rel_path: str) -> str:
    return f"{proj_id}/file/{normalize_path(rel_path)}"


def module_id(proj_id: str, module: str) -> str:
    return f"{proj_id}/module/{module}"


def decl_id(proj_id: str, name: str, module: str, private: bool, root: str = "") -> str:
    """A public declaration by its name; a private one by its module too, and by its Lake project (`root`,
    the lakefile's directory) when that isn't the repository root: two projects may each have a `Main` with
    a private `helper`."""
    if not private:
        return f"{proj_id}/decl/{name}"
    return f"{proj_id}/decl/{root}::{module}/private/{name}" if root else f"{proj_id}/decl/{module}/private/{name}"


def root_of_decl_id(decl_id_: str) -> str:
    """The Lake root a private declaration's id carries ("" for a public one, or one at the repository root)."""
    rest = decl_id_.split("/decl/", 1)[-1]
    if "/private/" not in rest:
        return ""
    scope = rest.rpartition("/private/")[0]  # `<root>::<module>` -- the LAST `/private/` precedes the name
    # (a root path may hold a `private` directory); a root (a directory) may itself hold `::`,
    return scope.rpartition("::")[0]  # a module (dotted) never does -- so split at the LAST one


def namespace_id(proj_id: str, namespace: str) -> str:
    return f"{proj_id}/ns/{namespace}"
