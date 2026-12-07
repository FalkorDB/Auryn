"""Canonical ids for the Lean graph, rooted at `lean://<project_name>`.

Lean names are case-sensitive (`structure Value` beside `def value`), so unlike most ingestors nothing is
lowercased. A declaration is keyed by its full name; a private one by its module too, since two files may each
declare a private `helper` (Lean itself mangles it as `_private.<Module>.0.helper`)."""

from __future__ import annotations


def project_id(project_name: str) -> str:
    return f"lean://{project_name}"


def file_id(proj_id: str, rel_path: str) -> str:
    return f"{proj_id}/file/{rel_path.replace(chr(92), '/').lstrip('./')}"


def module_id(proj_id: str, module: str) -> str:
    return f"{proj_id}/module/{module}"


def decl_id(proj_id: str, name: str, module: str, private: bool) -> str:
    return f"{proj_id}/decl/{module}/private/{name}" if private else f"{proj_id}/decl/{name}"


def namespace_id(proj_id: str, namespace: str) -> str:
    return f"{proj_id}/ns/{namespace}"
